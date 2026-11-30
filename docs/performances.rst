############
Performances
############

The runtime of a catalog scan grows with the number of event pairs, and
that number grows with the square of the catalog size.  This page gives
measured runtimes for a small catalog and for a large one on a cluster,
explains where the time goes, and shows how to estimate the runtime of
your own catalog.


Small scans
-----------

For a small catalog, the whole scan takes minutes.  On an M2 MacBook
Air, scanning 95,034 pairs downloaded from an FDSN web service took
about 5 minutes with 7 workers, that is 19,000 pairs per minute.  With
the same waveforms in the cache, the scan took 84 s, that is 68,000
pairs per minute.  In that case the runtime is dominated by the
download latency rather than by the computation, which is why
:doc:`requake wfcache prefetch <wfcache>` is the first thing to run
before a large FDSN-based scan.


A large scan on a cluster
-------------------------

The reference run scanned a catalog of 92,947 events on a single node
of the `IPGP S-CAPAD <https://www.ipgp.fr/la-recherche/services-communs/s-capad/>`_
cluster, with 64 CPU cores and 160 GB of memory.
More than 99.9% of the waveform windows were already in the on-disk
cache (see :doc:`wfcache`), so the scan read them from storage instead
of the network.  One trace was compared for each event pair.

.. list-table::
   :header-rows: 1
   :align: center
   :class: wrap-cells

   * - Quantity
     - Value
   * - Catalog events
     - 92,947
   * - Event pairs within ``catalog_search_range``
     - 461,998,043, that is 10.7% of the
       4,319,525,931 possible pairs
   * - Worker processes
     - 64
   * - Processing rate
     - 1,570 pairs/s, that is 5.7 million
       pairs per hour
   * - Wall time
     - 82 hours (3.4 days)
   * - Worker time per pair
     - 20 ms, of which 16 ms for the waveform
       retrieval and 4 ms for the cross-correlation
   * - Total CPU time
     - 2,600 core-hours
   * - Parallel efficiency
     - 49%
   * - Memory for the pair list
     - 5.5 GB in the parent process, about
       12 bytes per pair


Where the time goes
-------------------

Waveform retrieval dominates the cost of a pair: it takes 16 of the
20 ms of worker time, that is 81%.  In a catalog visited in
origin-time order the in-memory waveform cache serves about half of the
lookups, because consecutive pairs share only their first waveform;
the scan now visits the catalog in spatial order, which turns most of
the second waveforms into hits as well (see `Making a scan faster`_).  The
on-disk cache answers more than 99.9% of the remaining lookups, so the
scan is not waiting for the network.

The 64 workers were busy only about half of the time: the scan
processed 1,570 pairs/s, against the 3,200 pairs/s that the workers
would sustain if they spent all their time on the 20 ms of work per
pair.  The rest of the time was spent outside the worker code, in the
parent process that distributed the pairs and wrote the results to
the :doc:`output database <database_schemas>`, one row at a time.

That process is no longer in the path of the scan: it appends the
results to a flat file, which is sequential and costs a few
microseconds per pair, and another process loads that file into the
database while the scan runs (see :doc:`scan_catalog`).  A single row
of the pair table, by contrast, costs a random write of a few pages: at
billions of rows that alone holds a scan to a few thousand pairs per
second, whatever the number of workers.

A faster CPU or more workers therefore help only as long as the
storage keeps up: the number of pairs, and the speed at which the
waveforms can be read, determine the runtime.


Planning a large scan
---------------------

If a fraction :math:`r` of the :math:`N (N - 1) / 2` possible pairs
falls within ``catalog_search_range``, the scan processes

.. math::

   N_\mathrm{pairs} = r \, \frac{N (N - 1)}{2}

pairs; in the reference run :math:`r = 0.107`.  With a warm on-disk
cache, a 64-core node processes about 1,600 pairs/s, so the wall time
in hours is roughly

.. math::

   T \approx \frac{N_\mathrm{pairs}}{5.7 \times 10^6}.

About 270 million pairs fit in a two-day job limit.  A longer scan
needs a longer limit or more than one job, resuming it with
``requake scan catalog --resume`` after the job has been stopped.

The scan prints the processing rate every minute and ends with a
report that gives the total elapsed time and the average rate, so you
can compare your run with these numbers and estimate the time left
from the pairs that are still to be processed.


Making a scan faster
---------------------

The wall time is set by the number of pairs, the cost of one pair, the
number of workers, and how many waveforms the workers find in memory.

*Pairs.*  The pair count grows with the square of the catalog size and,
for a catalog spread over a region, with the square of
``catalog_search_range``: halving the radius divides the pairs by about
four, while a tighter magnitude or depth selection shrinks the catalog
that is squared.  Acting on either is far more effective than any code
change, and is the first thing to do when the estimate above does not
fit in the job limit.

*Cost of a pair.*  Waveform retrieval dominates, and it is a random
read of one window from ``waveform_cache.sqlite``.  On a shared
scratch filesystem that read costs tens of milliseconds; on node-local
storage it costs a fraction of one.  Copy the prefetched cache to a
local path before the job and point
``catalog_waveform_disk_cache_path`` at the copy, as described in
:doc:`wfcache`.  A worker also keeps the filtered traces it has already
computed and the travel times of the events it has seen, so it pays for
them once per event instead of once per pair.

*Cache hits.*  A pair needs two waveforms, and in origin-time order the
second one is almost always a miss: the in-memory cache answers about
half of the lookups whatever its size.  The spatial order above makes
consecutive pairs share their waveforms, so each worker keeps a
neighbourhood of events in its cache.  Size
``catalog_waveform_cache_size_parallel`` to slightly more than the
average number of pairs per event, which the scan prints as
``avg consecutive pairs per first event``: the pairs of an event are
processed together, so a cache that cannot hold a whole neighbourhood
evicts the waveform it is about to reuse, and the hit rate falls back to
about one half.  The scan warns when the setting is too small and tells
you the value to use.  Consecutive pairs share a cache only if they
reach the same worker, so the scan gives each worker a contiguous block
of about 100,000 pairs instead of single pairs; handed out one pair at a
time, every worker would see a random ``1/nprocs`` slice of each
neighbourhood and miss on most of it.

*Workers.*  Each worker holds its own copy of the traces it caches, and
a filtered copy of the traces it cross-correlates, so the worker count,
the cache size per worker and the trace length together set the memory
use: allow twice the cache size per worker.  When the workers are waiting on storage,
as in the reference run above, more workers than cores can help; when
they are computing, it cannot.

*Nodes.*  ``requake scan catalog`` runs on a single node: one parent
process builds the pair list and writes the results to one SQLite
file.  Running the same scan on several nodes is not supported, because
concurrent writers to a SQLite database on a shared filesystem are not
safe.  To use more than one node today, split the problem instead:
scan disjoint groups of events, each into its own output directory,
with a margin of ``catalog_search_range`` around the groups so that the
pairs across their boundaries are found too.  The resulting pair tables
can be combined offline; Requake has no command for this yet.


Family builds
-------------

``requake build families`` is fast™ with the default ``shared``
method, whose time and memory grow with the number of stored pairs
above ``cc_min``.  The ``UPGMA`` method instead needs a distance
matrix over the events linked by those pairs, so its memory use grows
with the square of their number: what counts is how many events have
a pair above ``cc_min``, not the catalog size.  For reference,
``UPGMA`` completed on a catalog of 93,000 events in which about
15,000 were linked by pairs above ``cc_min``, that is a matrix of
about 109 million distances (see :doc:`build_families`).
