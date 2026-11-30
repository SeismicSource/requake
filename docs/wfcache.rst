.. _wfcache:

#########################
Waveform Cache Management
#########################

The ``requake wfcache`` command manages a persistent, on-disk SQLite cache
of waveform windows (``OUTDIR/waveform_cache.sqlite``).  Populating this
cache before a :doc:`catalog scan <scan_catalog>` avoids repeated FDSN
downloads and dramatically speeds up large catalog-based searches.

``wfcache`` provides five subcommands:

.. code-block:: text

   requake wfcache prefetch     pre-download waveform windows into the cache
   requake wfcache inspect      print cache diagnostics and summary
   requake wfcache print        list cached waveform entries
   requake wfcache extract      export cached waveforms to files
   requake wfcache reset-failures
                                reset download-failure records

All subcommands support ``-h`` for detailed help (e.g.,
``requake wfcache prefetch -h``).


Cache location
--------------

By default the cache is the file ``waveform_cache.sqlite`` in the
output directory.  Set ``catalog_waveform_disk_cache_path`` to keep it
elsewhere — typically on a shared filesystem, where the ``wfcache``
subcommands and every scan find it.

A scan reads the cache one window at a time, at random, and on a
shared filesystem the read lock that SQLite takes for each statement
dominates that latency: on the IPGP S-CAPAD cluster a single window
read took 20–30 ms from the shared scratch, against 1.3 ms from a
local copy.

Set ``catalog_waveform_disk_cache_stage_dir`` to a node-local directory
— ``/dev/shm`` on a Linux cluster — and ``requake scan catalog`` copies
the cache there before it starts and reads the copy.  At the end of the
run the windows and failures written during the scan are merged back
into the cache, and the copy is removed.  The merge only copies the
rows created during the run, so it stays cheap however large the cache
is.

Each copy is named after the process that made it, so two scans running
on the same node do not share one, and a scan removes the copies that
finished jobs left behind.

The copy is private to the node, so a scan that cannot download
waveforms — the case of ``catalog_waveform_require_prefetch = True`` —
reads it without taking a read lock at all.  Every worker then reads
the cache at full speed instead of queueing behind the others, which
matters when a scan of several billion pairs runs on a node with a
hundred workers.

.. note::

   The staging directory must have room for the cache, and the copy is
   made once per scan: a cache of a few gigabytes takes a few seconds.
   If the copy fails, for example because the directory is too small,
   the scan warns and reads the shared cache directly.


prefetch
--------

::

    requake wfcache prefetch

Reads the stored event catalog and downloads, for every event and
configured trace ID, the waveform window that
:doc:`scan_catalog` would need.  Downloaded waveforms are stored in
the persistent SQLite cache and are immediately available to subsequent
scans.

Prefetch also records download failures in a *negative cache* so that
repeated attempts to fetch permanently unavailable data are suppressed.

**Key options:**

``--event-id EVENT_ID`` (repeatable)
  Restrict prefetch to specific event IDs.

``--event-id-file PATH``
  Read event IDs from a text file (one per line, ``#`` for comments).

``--trace-id TRACE_ID`` (repeatable)
  Restrict prefetch to specific trace IDs.  Defaults to
  ``catalog_trace_id`` from the configuration.

``--max-events N``
  Limit prefetch to the first *N* catalog events (useful for testing).

``--batch-size N``
  Progress logging granularity (default: 500).

``--group-window DURATION``
  Maximum time span for grouped FDSN downloads (e.g., ``30m``, ``1h``;
  default: ``1h``).  Larger windows reduce the number of HTTP requests
  but increase individual download size.

``--claim-ttl DURATION``
  How long a download group stays reserved for the process that is
  fetching it (default: ``15m``).  The lease is renewed before every
  download, so only a crashed instance leaves a stale claim behind.

``--clear-claims``
  Remove all prefetch claims before starting, for example after an
  instance was killed and its claims did not expire yet.


Running several prefetches in parallel
--------------------------------------

Several ``requake wfcache prefetch`` processes can work on the same
output directory at the same time.  Each download group is *claimed* in
the cache database before it is fetched, so two instances never
download the same window.

The instances build their plan from the whole event catalog, not from
the part of the cache that is still missing, so they always split the
work in the same groups.  A group already claimed by another running
instance is skipped and reported as ``deferred`` in the final summary:
the owning instance writes those rows.

Claims are leases.  They expire after ``--claim-ttl`` and are renewed
before each download, so only a crashed instance leaves stale claims
behind, and those are reclaimed automatically once expired.
``requake wfcache inspect`` lists the active claims with their owners,
and ``--clear-claims`` removes all of them before a run.

For the coordination to work, every instance must use the same
``--group-window``, ``cc_pre_P`` and ``cc_trace_length``, and read the
same catalog: those values define the group boundaries, and different
boundaries mean different claims.  Splitting the work explicitly with
``--trace-id`` or ``--event-id-file`` is still the most efficient way
to use several processes, because it also removes the small overlap of
group windows at the boundary between two disjoint event sets.


inspect
-------

::

    requake wfcache inspect

Prints a summary of the waveform cache: file path, file size, schema
version, number of cached waveform rows, time span, and the most
represented trace IDs.  Also reports the state of the negative cache
(total, exhausted, and retry-pending failure records).

**Key options:**

``--integrity``
  Run ``PRAGMA integrity_check`` on the cache database.

``--json``
  Output the summary as JSON.


print
-----

::

    requake wfcache print

Lists cached waveform entries, one per line.  Each entry includes the
event ID, trace ID, start and end time.

**Key options:**

``--event-id EVENT_ID``, ``--event-id-file PATH``, ``--trace-id TRACE_ID``, ``--start-time TIME``, ``--end-time TIME``, ``--limit N``
  Filter the listed rows.

``--json``
  Output rows as a JSON array.


extract
-------

::

    requake wfcache extract

Exports cached waveform windows to standalone files (miniSEED or SAC),
one per row.  Files are written to the directory specified by
``--output-dir`` (default: ``waveform_cache``).

**Key options:**

``--event-id EVENT_ID``, ``--event-id-file PATH``, ``--trace-id TRACE_ID``, ``--start-time TIME``, ``--end-time TIME``, ``--limit N``
  Filter which rows to extract.

``--format {mseed,sac}``
  Output format (default: ``mseed``).

``--output-dir DIR``
  Output directory (default: ``waveform_cache``).


reset-failures
--------------

::

    requake wfcache reset-failures

Clears records from the negative (failure) cache, allowing Requake to
retry downloads that previously failed — for example after a temporary
network outage.

**Key options:**

``--event-id EVENT_ID``, ``--event-id-file PATH``
  Reset failures only for specific events.

``--older-than DURATION``
  Reset only records older than the given duration (e.g., ``24h``,
  ``7d``).

``--all``
  Reset all failure records regardless of event or age.

``--dry-run``
  Report how many rows would be reset without actually modifying the
  cache.
