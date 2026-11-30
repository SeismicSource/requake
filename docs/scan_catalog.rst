.. _scan_catalog:

############
Catalog Scan
############

The command ``requake scan catalog`` is the core of Requake's
catalog-based repeater search.  It compares every event in an earthquake
:doc:`catalog <read_catalog>` against its neighbours and identifies
pairs with highly similar waveforms — the building blocks of
repeating-earthquake families.

The scan is *single-station*: each event pair is compared using one
seismic trace at a time (``catalog_trace_id``).  If multiple trace IDs
are configured, the station closest to the event pair is selected.

The scan is parallelized across multiple CPU cores to handle large
catalogs efficiently.

This page describes how the scan works, what configuration parameters
control it, and how to get the best performance out of it.


Overview
--------

Given a :doc:`catalog <read_catalog>` of :math:`N` events, the scan
proceeds in three stages:

1. **Spatial grouping** — events are compared only if their epicentres
   lie within a configurable search radius (``catalog_search_range``).
   This reduces the naive :math:`\mathcal{O}(N^2)` pair count to a much
   smaller set of candidates.

2. **Waveform retrieval** — for each candidate pair, the required
   waveform windows are fetched (from FDSN web services, a local archive,
   or the on-disk cache) and cut around the P arrival.

3. **Cross-correlation** — the two waveforms are band-pass filtered
   between ``cc_freq_min`` and ``cc_freq_max`` Hz to isolate the
   frequency band of interest, then cross-correlated in the time domain.
   The maximum correlation coefficient :math:`CC_\mathrm{max}` is
   computed.  The result, together with the optimal lag, trace ID, and
   inter-event distance, is stored for every candidate pair in the
   :doc:`output database <database_schemas>`.

All the parameters mentioned above are described in the
:doc:`configuration file <configuration_file>`.


Spatial grouping
----------------

For each event in the catalog, Requake builds a list of neighbouring
events whose epicentral distance is within ``catalog_search_range``
kilometres.  Only these candidate pairs are passed to the waveform stage.

The spatial search uses a
`k-d tree <https://en.wikipedia.org/wiki/K-d_tree>`_ (implemented via
`scipy.spatial.cKDTree <https://docs.scipy.org/doc/scipy/reference/generated/scipy.spatial.cKDTree.html>`_)
over the 3‑D Cartesian coordinates of the events on the unit sphere,
which makes the neighbour lookup very fast even for large catalogs.

The catalog is then visited along a spatial curve instead of the
origin-time order, so that the pairs sharing a waveform are processed
close in time and the in-memory cache keeps the neighbourhood of the
current event.  This changes the processing order only, not the pairs
that are found; set ``catalog_scan_spatial_order`` to ``false`` to
visit the catalog in the stored order, for instance to compare the two
runs.

If ``catalog_search_range`` is set to zero (or negative), *every*
possible event pair is considered — useful for small catalogs, but
impractical for large ones.


Waveform retrieval
------------------

For each candidate pair, Requake retrieves a short waveform window
around the P‑wave arrival for one or more seismic traces
(``catalog_trace_id``).  The window starts ``cc_pre_P`` seconds before
the theoretical P arrival and lasts ``cc_trace_length`` seconds in
total, so it ends ``cc_trace_length`` minus ``cc_pre_P`` seconds after
P.  With the defaults (5 s and 120 s) the window runs from P − 5 s to
P + 115 s.

The same window is used wherever Requake cuts event waveforms around
P: event pair and family plots, template building, template-based
scans and waveform prefetch.  It is not applied to whole traces read
from ``event_data_path``, which are used as they are.

Waveforms can come from three sources, in order of priority:

1. **On-disk SQLite cache** (``OUTDIR/waveform_cache.sqlite``) —
   if ``catalog_waveform_disk_cache_enabled`` is ``true``, previously
   fetched waveforms are reused.  Use
   :doc:`requake wfcache prefetch <wfcache>` to populate this cache
   before the scan.

2. **In-memory cache** (sized by ``catalog_waveform_cache_size``) —
   waveforms for recently processed events are kept in RAM to avoid
   repeated fetches.

3. **FDSN web services** or **local archives** — if a waveform is not
   found in either cache, it is downloaded from the configured FDSN
   dataselect service or read from a local SDS directory or per-event
   data folder.

If multiple trace IDs are configured (comma-separated), Requake selects
the station closest to the event pair for each comparison.


Cross-correlation and pair selection
-------------------------------------

The cross-correlation step is controlled by the ``Processing parameters``
section of the :doc:`configuration file <configuration_file>`.  The
relevant parameters are:

``cc_pre_P``
  seconds of signal kept before the P arrival

``cc_trace_length``
  total waveform window length in seconds: the signal after P is
  ``cc_trace_length`` minus ``cc_pre_P`` seconds long

``cc_freq_min``, ``cc_freq_max``
  band-pass filter corners in Hz

``cc_max_shift``
  maximum allowed lag in seconds

``cc_allow_negative``
  when ``true``, the largest absolute value of the correlation function
  is returned — be it positive (correlation) or negative
  (anti-correlation)

Each waveform pair undergoes the following processing:

- Both traces are band-pass filtered between ``cc_freq_min`` and
  ``cc_freq_max`` Hz.
- They are cross-correlated in the time domain using
  `obspy.signal.cross_correlation.correlate
  <https://docs.obspy.org/packages/autogen/obspy.signal.cross_correlation.correlate.html>`_,
  allowing a maximum lag of ``cc_max_shift`` seconds to account for
  travel-time differences.
- The maximum normalised cross-correlation coefficient
  :math:`CC_\mathrm{max}` is extracted with
  `obspy.signal.cross_correlation.xcorr_max
  <https://docs.obspy.org/packages/autogen/obspy.signal.cross_correlation.xcorr_max.html>`_.

Every candidate pair is written to the :doc:`output database
<database_schemas>` with its :math:`CC_\mathrm{max}`, optimal lag,
trace ID, and inter-event distance.

When ``cc_allow_negative`` is ``true``, the largest value — positive or
negative — of the cross-correlation function is stored, so both
correlated and anti-correlated pairs are recorded.


Parallel execution
------------------

The scan uses multiple worker processes to process pairs in parallel.
The number of workers is controlled by ``catalog_scan_nprocs``:
set it to ``0`` (the default) for automatic selection — one fewer than
the number of available CPU cores, ``1`` to run serially, or to a
specific number.

Each worker maintains its own in-memory waveform cache (sized by
``catalog_waveform_cache_size_parallel``, or derived automatically)
to minimise inter-process communication.  Because the pairs arrive in
spatial order, each worker cycles through a small set of neighbouring
events: size the cache to hold at least a few times the average number
of pairs per event, so that the neighbourhood stays in memory instead
of being evicted.


Resuming an interrupted scan
----------------------------

If the scan is interrupted (e.g., by a network outage or a user
pressing Ctrl‑C), running ``requake scan catalog`` again will detect
the existing scan with the same parameters and offer to continue it
from where it stopped.  Use ``--resume`` to skip the prompt in
scripts, and ``--force`` to replace the interrupted scan instead of
resuming it.

Every scan is stored separately: use ``--scan-id`` to resume a
specific scan, ``-l``/``--label`` to give it a name, and
``requake list scans`` to see what is stored.  See
:doc:`catalogs_scans_builds`.

The list of event pairs is written next to the database, in
``OUTDIR/scan_<id>_pairs``, and the position reached is saved with it
every 30 s.  The list is stored compactly: the events of a
neighbourhood are close along the spatial curve, so the second index of
a pair is recorded as the distance from the previous one, in one byte
per pair, and a small index next to it holds the start of each group.
Ten billion pairs need about ten gigabytes instead of eighty, and the
scan still reads the list from any pair it needs.

Resuming a large scan therefore does not rebuild the pair list, which
takes tens of minutes on a catalog of several hundred thousand events,
and it starts from the pair it stopped at.  The pairs of the blocks
that were running when the scan stopped are analyzed again; storing a
pair replaces it, so the result is unchanged.  Set
``catalog_scan_keep_pair_list`` to ``True`` to keep the list when the
scan completes, e.g. to reuse it for a scan with the same parameters;
otherwise it is removed, since it still takes several gigabytes.

The results of the pairs are written to a second file in the same
directory, ``results.bin``, and loaded into the database at the end of
the scan, or at the beginning of the next one when a run is
interrupted.  Every few million pairs the scan closes the file and
hands it over to a separate process, which loads it while the scan
keeps working: the database then follows the run instead of growing in
one go at the end, and the results on disk stay bounded.  Set
``catalog_scan_import_in_background`` to ``False`` to keep the load for
the end of the run.  Writing one row per pair into a table of billions of
rows costs more than analyzing the pair, because the single process
that stores the results updates a few random pages of the database for
each of them; the flat file is written sequentially and costs a few
microseconds per pair.

The file is only appended to, and every batch of it carries a checksum:
a batch that a kill left half written is recognized and discarded, and
the pairs it held are analyzed again, because the saved position never
moves past the results that reached the disk.  The position and the
length of the file are stored together every 30 s: if a crash loses the
last rows of the file, the position is moved back to the last pair the
file still holds, so no pair is skipped.  Loading the file is
idempotent, so a load that is interrupted is simply repeated, and the
file is removed only once every row is in the database.


Slurm clusters
--------------

Requake automatically detects when it is running inside a
`Slurm <https://en.wikipedia.org/wiki/Slurm_Workload_Manager>`_ job
(via the ``SLURM_JOB_ID`` environment variable) and adapts its
behaviour:

* **Worker count.**  When ``catalog_scan_nprocs`` is set to ``0``
  (automatic) and Slurm is detected, the number of workers is taken
  from the Slurm allocation (``SLURM_CPUS_PER_TASK``,
  ``SLURM_CPUS_ON_NODE``, or ``SLURM_JOB_CPUS_PER_NODE``, checked in
  that order).  Unlike local runs, the full allocated count is used
  without subtracting one.

* **Progress logging.**  Progress messages include the Slurm job ID,
  process ID, and node list, making it easier to monitor jobs in
  cluster logs.

* **Non-interactive mode.**  If a scan is interrupted on a cluster,
  Requake will not prompt for input (since ``stdin`` is typically not
  available).  Use ``--force`` to replace an existing scan with the
  same parameters or ``--force-continue`` to resume it.

.. note::

   Slurm integration has been developed and tested on the
   `IPGP S-CAPAD <https://www.ipgp.fr/la-recherche/services-communs/s-capad/>`_
   platform, which we gratefully acknowledge.


Performance tips
----------------

* **Prefetch waveforms.**  For large catalogs relying on FDSN sources,
  run :doc:`requake wfcache prefetch <wfcache>` before the scan.  This
  downloads all required waveform windows once and stores them in the
  local SQLite cache, letting the scan read from disk instead of the
  network.

* **Put the waveform cache on fast storage.**  A scan reads the cache
  one window at a time, at random, so a cache on network storage makes
  each pair wait for a round trip.  Set
  ``catalog_waveform_disk_cache_path`` to a node-local path and copy
  the prefetched file there before the scan; see :doc:`wfcache`.

* **Tune the search radius.**  A larger ``catalog_search_range`` finds
  more candidate pairs but increases runtime.  Choose a value that
  reflects the maximum expected distance between repeating events in
  your study area.

* **Limit memory.**  If you hit memory limits, reduce
  ``catalog_waveform_cache_size`` and let the on-disk cache handle
  persistence instead.

See :doc:`performances` for measured runtimes and for how the number
of pairs, the cache and the number of workers add up to a wall time.
