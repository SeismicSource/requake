# Requake Changelog

Copyright (c) 2021-2026 Claudio Satriano <satriano@ipgp.fr>

## [unreleased]

- Catalog scans visit the catalog along a spatial curve, so consecutive
  pairs share their waveforms: large scans no longer answer only half
  of the cache lookups with the in-memory cache.  Set
  ``catalog_scan_spatial_order`` to ``false`` to restore the old order.
- New ``catalog_waveform_disk_cache_path`` option to keep the waveform
  cache outside the output directory, for instance on a node-local
  filesystem.
- Waveform cache lookups no longer repeat a filesystem ``mkdir`` and
  ``stat`` of the output directory, which was slow on network storage.
- ``scan catalog --resume`` drops the pairs already stored in place, so
  resuming a multi-billion-pair scan no longer needs several extra
  copies of the pair list.
- The scan keeps its output database open across batches instead of
  reopening it every hundred pairs, which on a network filesystem cost
  a WAL checkpoint each time and could cap the scan at a thousand
  pairs per second.
- A waveform fetch costs fewer statements in the cache: the prefetch
  offsets are memoized, and the failure state of an event is reused for
  a minute instead of being queried four times per pair.
- ``scan catalog`` can copy the waveform cache into a node-local
  directory (``catalog_waveform_disk_cache_stage_dir``), merge back the
  rows it writes and remove the copy.
- Worker processes no longer contact the FDSN services when they start:
  the clients are created on the first download.  A large scan made one
  service lookup per worker at every pool recycle, and an unreachable
  service aborted the whole run.
- ``wfcache prefetch`` can now run as several instances on the same
  output directory: each instance claims the windows it downloads, so
  no window is downloaded twice.
- New ``wfcache prefetch --claim-ttl`` and ``--clear-claims`` options;
  ``wfcache inspect`` reports the active claims.
- Scan timings longer than a minute also show the equivalent minutes and
  hours, e.g. ``1553.1s (25m 53s)``.
- Cross-correlation no longer demeans, tapers and filters each trace
  for every pair: a worker keeps the filtered traces of the events it
  sees and reuses them, which nearly halves the time spent per pair.
  Serial scans use the same cache.
- A scan writes its pairs in transactions of 5,000 rows instead of 100,
  and lets the write-ahead log grow to 32 MB before checkpointing it:
  on a network filesystem a checkpoint is what makes a commit slow, and
  a large scan was paying for one every few hundred pairs.
- A catalog scan writes its event-pair list to
  ``OUTDIR/scan_<id>_pairs`` and saves the position it reached, so
  ``--resume`` no longer rebuilds the list nor scans the pair table to
  find the pairs already done.  A restart of a large scan now takes a
  minute instead of the better part of an hour, and the pair list no
  longer has to stay in memory.  Set ``catalog_scan_keep_pair_list`` to
  keep the list when the scan completes.
- Scan workers keep their cached traces in single precision, halving
  the memory of the waveform cache without changing the results.
- The scan warns when ``catalog_waveform_cache_size_parallel`` cannot
  hold the pairs that share their first event: such a cache evicts the
  waveform it is about to reuse and answers only half of the lookups.
- A forking worker pool inherits the catalog from the parent instead of
  receiving a copy, which on a large catalog cost minutes of startup and
  gigabytes of memory per worker.
- The filtered traces of a worker are capped at 4,096 entries and the
  pairs travel in blocks of 100,000, to leave room for the pair list of
  a multi-billion-pair scan.
- The waveform cache copy on node-local storage is now named after the
  process that made it, so two scans running on the same node no longer
  share the copy; the scan also removes the copies left behind by
  finished jobs.
- Parallel scans hand out blocks of contiguous pairs instead of single
  pairs, so the waveforms of a neighbourhood reach the same worker and
  are found in its cache.  With one pair per task, workers spent most of
  their time fetching and the inter-process overhead capped the scan.
- A scan reading a staged waveform cache no longer takes a SQLite read
  lock for every lookup, since the copy is private and nothing writes
  it: the workers no longer queue on the cache on a busy node.
- ``log_once`` drops a message that the logger would discard before
  hashing it: a scan called it for every pair it could not analyze.
- Travel times are memoized per geometry: a scan asked the velocity
  model for the same event over and over, and each answer deep-copied
  and depth-corrected the model, which took most of the time of a
  worker in a dense area of the catalog.
- The writer of a scan resolves the event ids once instead of twice per
  pair: it keeps the lookup tables in memory instead of running two
  statements per pair, which was the bulk of the time of a large scan.
  It also gets a 256 MB page cache, which the default of 2 MB could not
  hold even one batch of pairs.
- ``scan catalog`` appends the results of its pairs to
  ``OUTDIR/scan_<id>_pairs/results.bin`` and loads them into the
  database at the end of the run, or at the start of the next one if
  the run was interrupted.  Inserting a row per pair into a table of
  billions of rows was the slowest part of a large scan, and the file
  is written sequentially in a few microseconds per pair.  The file
  survives a kill: its batches are checksummed, and the saved position
  never moves past the pairs that reached the disk.

## [0.8.5] - 2026-11-09

- Commands are now a verb followed by an object, as in ``requake print
  pairs`` or ``requake plot map``; the old one-word names are gone, so
  scripts using them need updating.
- ``sample_config`` and ``update_config`` are now ``config sample`` and
  ``config update``.
- New ``list`` command, with ``catalogs``, ``scans`` and ``builds``
  subcommands, replacing ``print_catalogs``, ``print_scans`` and
  ``print_family_builds``.
- New ``edit`` command, with ``catalog``, ``scan`` and ``build``
  subcommands, to change the label of a stored entry.
- New ``delete`` command, with ``catalog``, ``scan`` and ``build``
  subcommands, to remove an entry and everything built from it.
- ``flag family`` is now ``edit family``, and ``flag duplicates`` is
  now ``scan duplicates``.
- ``scan catalog --force-continue`` is now ``--resume``; multi-word
  options are hyphenated (``--cc-min``, ``--freq-band``,
  ``--longer-than``, ...), and the old spellings are still accepted.
- The output database now keeps several catalogs, several scans per
  catalog and several family builds per scan, each with its parameters.
- Reading a catalog is now two commands, ``read fdsn`` for the online
  source and ``read file`` for a local file; neither replaces the
  stored catalog, and ``-l``/``--label`` names it.
- ``plot families`` keeps an extra quarter of the signal length before
  and after it.
- ``plot families`` in wiggle mode: press ``w`` to show or hide the
  cross-correlation window behind the waveforms.
- On Windows, the ``windows-curses`` package is now installed
  automatically, so the interactive pager works out of the box.
- Fixed ``--longer-than``, ``--shorter-than`` and the ``wfcache``
  durations, where an hour counted as 24 minutes.
- ``scan catalog --resume`` no longer crashes while loading the pairs
  already stored for the scan.
- Resuming a scan no longer fails with ``Overlapping trace metadata
  intervals`` when the station metadata is read back from the database.
- ``build families`` with ``clustering_algorithm = UPGMA`` now only
  considers the event pairs with ``cc >= cc_min``, as ``shared`` always
  did: large catalogs can be clustered and weak pairs no longer merge
  unrelated events into one family.
- ``plot families`` now computes the family cross-correlation on the
  scan window (``cc_pre_P``, ``cc_trace_length``), so cached waveforms
  no longer add out-of-window artifacts or ringing at the window edges.
- ``plot families --mode heatmap`` now covers the whole trace, so
  de-zooming reveals the waveforms beyond the default view.
- ``plot families`` labels traces at a regular interval with
  ``--max-labels``, instead of clustering some labels together.
- In-place progress messages are shown only on an interactive
  terminal, so that carriage returns and escape sequences no longer
  end up in the output file of a batch job.

## [0.8.4] - 2026-10-23

- ``plot_families``: new ``--mode`` option, to draw the families as a
  heatmap (``--mode heatmap``): one row per event, with the trace
  amplitudes encoded in color and the family average drawn as a wiggle
  below. The default remains the wiggle plot (``--mode wiggle``).
- ``plot_families``: the family average is now drawn in its own panel
  also in ``--mode wiggle``, and both modes show an extra panel below
  it, where all the traces of the family are drawn stacked on top of
  each other, with the average highlighted on top, so that the waveform
  similarity can be judged at a glance.
- ``plot_families``: new ``--max-labels`` option (default 15), to set
  the maximum number of traces carrying a label. When a family has more
  traces than that, only a subset of them is labeled (in wiggle mode,
  the labeled traces are also highlighted and the traces are scaled up),
  so that large families remain readable. Use 0 to label every trace.
- New ``-E``/``--events`` option for ``print_families``, to print one
  row per event (ordered by family number and origin time), instead of
  one row per family; combine with ``-f csv`` to export the list.
- New ``dedup_events`` command: flags likely duplicate events (event
  pairs with high cross-correlation, close in time and space) with the
  new ``duplicate`` column in the catalog, and marks all the pairs
  involving them as invalid (new ``invalid`` column in ``event_pairs``);
  ``build_families`` ignores the invalid pairs. A compact report is
  printed at the end (``-n``/``--dry-run`` only prints it) and
  ``--reset`` clears the flags.
- ``print_pairs`` hides the invalid pairs by default; the new
  ``--include-invalid`` option lists them as well.
- Long operations now show a progress indicator, and long database
  queries can be interrupted with ``Ctrl+C`` (pressed twice): the
  database is closed cleanly (no stray ``-wal``/``-shm`` files) and the
  abort is no longer reported as a bug.
- Fixed the non-paged table output (``--no-pager``), which dropped all
  the rows but the last batch.
- Stylized ``◀◀ RƎQuake`` logo, shown in the command line help.
- Colored terminal output for help and usage messages, log messages,
  errors, table headers and waveform-cache diagnostics. Colors are used
  only on interactive terminals, and are therefore automatically removed
  when the output is piped or redirected. The ``NO_COLOR`` and
  ``FORCE_COLOR`` environment variables can be used to force colors off
  or on.
- New interactive curses pager for all ``print_`` commands
  (``print_catalog``, ``print_pairs``, ``print_families``).
  Automatically activated when output is a terminal; use ``--no-pager``
  to fall back to plain-text output. Requesting a specific output format
  with ``-f``/``--format`` implies ``--no-pager``.
- New ``-b/--backend`` option for ``map_families``, to plot families on
  an interactive HTML map using
  [folium](https://python-visualization.github.io/folium/), instead of
  the default static Cartopy map. Folium is an optional dependency (not
  installed by default): the folium backend is only used if folium is
  installed.
- Family marker size is now scaled with a quantity selected with the new
  ``-s/--sizeby`` option (default: number of events), and a legend on the
  map explains the marker size. This applies to both the Cartopy and the
  Folium map backends.
- Clickable URLs in terminal output for compatible terminals, e.g. in the
  help messages and in the bug report.
- New documentation page on event pairs, covering `print_pairs`,
  `plot_pair` and `dedup_events`.

## [0.8.3] - 2026-06-19

Note: you should run `requake update_config` to update your config file
to the latest version.

The waveform disk cache is now a single SQLite database
(`OUTDIR/waveform_cache.sqlite`) with a persistent negative cache that
remembers failed downloads across runs, eliminating redundant HTTP requests.

- New `wfcache` CLI: `prefetch`, `print`/`inspect`, `extract`,
  `reset-failures`.
- New config: `catalog_waveform_cache_failure_max_retries`,
  `catalog_waveform_cache_failure_backoff_s`,
  `catalog_waveform_require_prefetch`.
- Several optimization for parallel runs in `scan_catalog` (especially on
  Slurm clusters) and for startup time of `scan_catalog -c` (continue an
  interrupted scan).
- Extended documentation for `read_catalog`, `scan_catalog` and `wfcache`.

## [0.8.2] - 2026-06-03

Note: you might want to run `requake update_config` to update your config file
to the latest version.

- Parallel processing of earthquake pairs in `scan_catalog`. On by default
  with automatic detection of the number of worker processes. This can be
  configured with the `catalog_scan_nprocs` config option.

## [0.8.1] - 2026-05-31

- Slimmed-down DB size by optimizing `event_pairs` storage. This allows storing
  also invalid pairs, so that resuming catalog scan is faster.
- Dramatic speedup of event pairs building by using a KD-tree
  spatial index and approximate geodetic distance calculations.
- Dramatic speedup of waveform fetching by improving the caching mechanism.
  A new config option `catalog_waveform_cache_size` allows to set the maximum
  number of waveforms to cache.
- Dramatically faster reading of event pairs with cross-correlation
  filters in large catalogs, thanks to the new SQLite-backed storage.
- Add an optional disk cache, through the `catalog_waveform_disk_cache_enabled`
  config option.
- `scan_catalog`: when running as a batch job, log a progress
  report every minute, instead of showing the progress bar.
- `scan_catalog`: if event pairs already exist in the database,
  ask whether to overwrite or continue from an interrupted run.
  Add `--force` to restart from scratch and `--force-continue`
  (short `-c`) to resume without prompting.
- `print_families`: add horizontal and vertical distance min/max values
  to both summary and detailed (`-d`) outputs.
- `print_families`: add `-f stats` output format for summary family
  statistics.

## [0.8] - 2026-05-22

This release introduces a major storage change.

Requake now stores scan-related data (catalog, event pairs, and families) in a
SQLite database instead of CSV files. This improves storage efficiency and
data access performance, especially for large catalogs.

This change is not backward compatible at the data format level. The
high-level behavior of the command-line interface remains unchanged.

Note: further improvements based on this new storage system will be introduced
throughout the 0.8.x release series.

## [0.7.3] - 2026-04-14

This release is intended to validate the new release workflow.
It introduces no new features or bug fixes.

## [0.7.2] - 2026-04-13

This release is intended to validate the new release workflow.
It introduces no new features or bug fixes.

## [0.7.1] - 2026-04-13

This release is intended to validate the new release workflow.
It introduces no new features or bug fixes.

## [0.7] - 2026-04-10

This version requires at least Python 3.9.

Note: you might want to run `requake update_config` to update your config file
to the latest version.

- New option `--shorterthan` to select families with a duration shorter than a
  given value. For this option and for `--longerthan` it is now possible to
  specify the duration in seconds, minutes, hours, or months, in addition to
  days and years.
- New option `--colorby` for many plot commands, to color families by a
  specific attribute other than the family number
- New option `--colormap` for many plot commands, to select a colormap
  for coloring families. If not specified, a default colormap for each
  attribute specified in `--colorby` is used.
- New option `--range` to manually specify the range of values for the color
  scale
- New option `--force` for commands that write files, to overwrite existing
  files without asking
- New option `--freq_band` for trace plotting commands, to override the
  frequency band specified in the config file
- New option `--detailed` for `print_families`, to print more detailed
  information about each family, including the list of events
- New option `--output` to save plots to files instead of showing them on
  screen
- Config option `waveform_data_path` renamed to `sds_data_path`
- New config option `event_data_path` to specify the path to a local directory
  with waveform files organized per event
- Add missing `street` map style for `map_families`
- Catalog scan: when more than a station is provided and the closest station
  to the event is not available, use the next closest station instead.
- Catalog scan: accurate estimation of the number of event pairs to process
- Initial support for plotting families found with template scan
- Improved reading of CSV catalog files:
  - avoid duplicated column guessing
  - ensure that prefectly matching column field names are correctly guessed
  - warn if an invalid time format is found
- Colored terminal output for warnings and errors

## [0.6] - 2024-05-04

Note: you might want to run `requake update_config` to update your config file
to the latest version.

- Verb `plot_slip` renamed to `plot_cumulative`. This new verb has new options
  to plot cumulative slip, cumulative moment, and cumulative number of events,
  and to make the plot logarithmic.
- New verb `print_catalog`: print the event catalog to screen
- New verb `print_pairs`: print the event pairs to screen
- `print_families`: also print minimum and maximum family magnitudes
- Additional models to convert magnitude to slip. Currently supported models
  are: Nadeau and Johnson (1998), Beeler et al. (2001), Eshelby (1957).
  Model selection is done using the `mag_to_slip_model` config parameter.
- New verb `update_config`: update an existing config file to the latest
  version

## [0.5] - 2024-04-23

- New config options: `station_metadata_path` and `waveform_data_path` to
  read station metadata and waveform data from files. Supports any metadata
  format supported by ObsPy and SDS (SeisComp Data Structure) waveform
  archives.
- Filter catalog files on reading using the criteria in the config file
- Improved time axes in `plot_timespans` and `plot_slip` for short time
  intervals
- `print_families`: autoset duration units based on the average duration
- `plot_timespans`: default sorting changed to `family_number`

## [0.4.1] - 2024-03-11

- Bugfix: `requake` executable was not installed

## [0.4] - 2024-03-11

- Package license changed to GPL-3.0 or later
- New verb: `read_catalog`: read a catalog from web services or from a file
  (FDSN text, QuakeML, or CSV)
- New verb: `scan_templates`: scan a continuous waveform stream using one
  or more templates. Templates can be from families or from file
- New verb: `print_families`: print families to screen
- New verb: `plot_slip`: plot cumulative slip for one or more families
- New config parameter: `clustering_algorithm` to select the algorithm
  for building event families. Currently supported options are `shared` and
  `UPGMA` (default: `shared`)
- `family_numbers` argument is no more mandatory (default: `all`)
  - argument added to `map_families` and `plot_timespans`
- Config parameter `trace_average_from_normalized_traces` renamed to
  `normalize_traces_before_averaging`
- `plot_timespans`: possibility to sort by `family_number`
- New options for `map_families` to select a map style and a zoom level for the
  map tiles
- New option `--minevents` (`-m`) for many verbs, to select families with a
  minimum number of events
- Support for events with no location
- Bugfix: `plot_timespans`: correctly plot x time axis when sort by `time`

## [0.3] - 2021-11-08

- New verb: `build_templates`
- New option: `cc_allow_negative` to search for anticorrelated events
- New progressbar, using `tqdm`
- `plot_families`:
  - show average trace
  - pan/zoom traces using arrows
  - show/hide theoretical arrivals using 'a' (command line option removed)
  - show event origin time as y-label
  - show trace mean CC
  - also shift theoretical arrivals when aligning traces
- Bugfix: last family was not read from family file

## [0.2] - 2021-09-24

Mostly a bugfix release with a slightly improved trace plotting.

- Bugfix: `scan_catalog` could not run properly due to missing variable
- Bugfix: detrend traces before filtering
- `plot_families`: print number of events and station-event distance

## [0.1] - 2021-09-16

- Initial release, not yet feature complete

[unreleased]: https://github.com/SeismicSource/requake/compare/v0.8.5...HEAD
[0.8.5]: https://github.com/SeismicSource/requake/compare/v0.8.4...v0.8.5
[0.8.4]: https://github.com/SeismicSource/requake/compare/v0.8.3...v0.8.4
[0.8.3]: https://github.com/SeismicSource/requake/compare/v0.8.2...v0.8.3
[0.8.2]: https://github.com/SeismicSource/requake/compare/v0.8.1...v0.8.2
[0.8.1]: https://github.com/SeismicSource/requake/compare/v0.8...v0.8.1
[0.8]: https://github.com/SeismicSource/requake/compare/v0.7.3...v0.8
[0.7.3]: https://github.com/SeismicSource/requake/compare/v0.7.2...v0.7.3
[0.7.2]: https://github.com/SeismicSource/requake/compare/v0.7.1...v0.7.2
[0.7.1]: https://github.com/SeismicSource/requake/compare/v0.7...v0.7.1
[0.7]: https://github.com/SeismicSource/requake/compare/v0.6...v0.7
[0.6]: https://github.com/SeismicSource/requake/compare/v0.5...v0.6
[0.5]: https://github.com/SeismicSource/requake/compare/v0.4.1...v0.5
[0.4.1]: https://github.com/SeismicSource/requake/compare/v0.4...v0.4.1
[0.4]: https://github.com/SeismicSource/requake/compare/v0.3...v0.4
[0.3]: https://github.com/SeismicSource/requake/compare/v0.2...v0.3
[0.2]: https://github.com/SeismicSource/requake/compare/v0.1...v0.2
[0.1]: https://github.com/SeismicSource/requake/releases/tag/v0.1
