# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Worker and pair-processing helpers for catalog-based repeater scans.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""
import logging
import multiprocessing
import os
import signal
import time
import traceback
from collections import OrderedDict
from concurrent.futures.process import BrokenProcessPool
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait

from ..config import (
    config,
    from_picklable_config_dict,
    rq_exit,
    to_picklable_config_dict,
    wait_for_sigint_pause,
)
from ..config.utils import log_once
from ..database.pairs import (
    PairRecord,
    close_pair_write_connection,
)
from ..wfcache.storage import is_cache_staged, set_cache_read_only
from ..waveforms import (
    MetadataMismatchError,
    NoMetadataError,
    NoWaveformError,
    WaveformPair,
    cc_waveform_pair,
    process_waveforms,
)
from .parallel_diagnostics import (
    ParallelWorkerDiagnostics,
    ParallelSystemSnapshot,
    ParallelSlowTaskDetector,
    parallel_log_chunk_summary,
    parallel_log_pool_recycle,
    parallel_log_result_buffer,
    parallel_log_sqlite_info,
    parallel_rss_gb,
)
from .scan_catalog_results import (
    STATUS_NO_WAVEFORM,
    STATUS_OK,
    ResultsWriter,
    import_in_background,
    import_pending_results,
)
from .scan_catalog_helpers import (
    init_pair_processing_state,
    init_progress_bar,
    log_pair_processing_report,
    log_cache_stats,
    log_pair_timing_split,
    progress_summary,
    update_noninteractive_progress,
    get_memory_mb,
)

logger = logging.getLogger('scan_catalog')

MIN_PENDING_FUTURES = 8
PENDING_FUTURES_PER_WORKER = 1
MIN_WORKER_CACHE_SIZE = 2
# Pairs handed to a worker in one task.  The pairs of a task are a
# contiguous slice of the pair list, so a task spans several groups of
# pairs sharing their first event.  Without that, every neighbourhood is
# scattered over all the workers and no cache can hold it: at 128 workers
# a worker only sees 1/128 of each neighbourhood.
PAIRS_PER_TASK = 100_000
# A small scan still has to keep every worker busy, so the block shrinks
# when the pair list is too short to give each worker a few blocks.
MIN_PAIRS_PER_TASK = 1_000
BLOCKS_PER_WORKER = 4
# How often the pair cursor is written to disk.
CURSOR_PERSIST_INTERVAL = 30.0
# Rows written per database transaction.  A commit costs a round trip to
# the filesystem and may trigger a checkpoint, so a scan writes its pairs
# in thousands, not hundreds: on a network filesystem that is the
# difference between a batch every millisecond and a batch every minute.
PAIR_WRITE_BATCH_ROWS = 5_000
# The filtered traces are a second copy of the worker cache, and the
# pair list of a large scan leaves little room: cap it at a fixed
# number of traces (about 40 MiB in single precision each thousand).
PROCESSED_CACHE_MAX_SIZE = 4_096
# Recycle the worker pool after this many pairs.  A recycle makes the
# pool wait for the tasks already dispatched, which costs a whole
# PAIRS_PER_TASK, while the per-worker caches are bounded: keep one pool
# for the whole scan (0 disables the recycling).
WORKER_RECYCLE_CHUNK_SIZE = 0

_WORKER_WAVEFORM_PAIR = None
_WORKER_CATALOG = None
_WORKER_DIAGNOSTICS = None
_WORKER_PROCESSED = None


def _safe_exception_message(err):
    """Return a single-line message for any exception object."""
    try:
        message = str(err)
    except Exception as str_err:  # pylint: disable=broad-except
        return (
            f'Unable to format {type(err).__name__} message: '
            f'{type(str_err).__name__} while converting to string.'
        )
    return message.replace('\n', ' ')


class _WorkerLogCaptureHandler(logging.Handler):
    """Collect worker log messages for parent-side emission."""

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.messages = []

    def emit(self, record):
        """Capture warning/error messages as single-line strings."""
        message = record.getMessage().replace('\n', ' ').strip()
        if message:
            self.messages.append(message)


class _ParallelCacheStatsCollector:
    """Collect and aggregate cache stats snapshots from workers."""

    def __init__(self):
        """Initialize the per-worker cache-stats registry."""
        self._stats_by_pid = {}
        self._pool_pids = set()
        self._rss_by_pid = {}

    def start_pool(self):
        """Mark the start of a fresh worker pool."""
        self._pool_pids = set()

    def update_from_result(self, result):
        """Store the latest cache-stats snapshot for a worker."""
        worker_pid = result.get('worker_pid')
        stats = result.get('worker_cache_stats')
        if worker_pid is None or stats is None:
            return
        self._stats_by_pid[worker_pid] = stats
        self._pool_pids.add(worker_pid)
        rss_mb = result.get('rss_mb')
        if rss_mb is not None:
            self._rss_by_pid[worker_pid] = rss_mb

    def get_cache_stats(self):
        """Return merged cache stats across all workers."""
        totals = {
            'trace_cache_hits': 0,
            'trace_cache_misses': 0,
            'sorted_trace_ids_cache_hits': 0,
            'sorted_trace_ids_cache_misses': 0,
            'skipped_trace_hits': 0,
            'trace_cache_evictions': 0,
            'trace_cache_size': 0,
            'max_trace_cache_size': 0,
            'disk_cache_hits': 0,
            'disk_cache_misses': 0,
            'disk_cache_writes': 0,
            'disk_cache_read_errors': 0,
            'disk_cache_write_errors': 0,
            'processed_cache_hits': 0,
            'processed_cache_misses': 0,
        }
        for stats in self._stats_by_pid.values():
            for key in totals:
                totals[key] += int(stats.get(key, 0))
        # Counters accumulate over the whole run, but the cache sizes
        # describe the workers that are alive now: workers of recycled
        # pools are gone, and adding up all of them reported a cache
        # size that no process ever had.
        live_rss = [
            self._rss_by_pid[pid]
            for pid in self._pool_pids
            if pid in self._rss_by_pid
        ]
        if live_rss:
            totals['worker_rss_max_mb'] = max(live_rss)
            totals['worker_rss_total_gb'] = sum(live_rss) / 1024
        for key in ('trace_cache_size', 'max_trace_cache_size'):
            totals[key] = sum(
                int(self._stats_by_pid[pid].get(key, 0))
                for pid in self._pool_pids
                if pid in self._stats_by_pid
            )
        processed_lookups = (
            totals['processed_cache_hits']
            + totals['processed_cache_misses']
        )
        totals['processed_cache_hit_rate'] = (
            totals['processed_cache_hits'] / processed_lookups
            if processed_lookups > 0
            else 0.0
        )
        trace_lookups = (
            totals['trace_cache_hits'] + totals['trace_cache_misses']
        )
        sorted_lookups = (
            totals['sorted_trace_ids_cache_hits']
            + totals['sorted_trace_ids_cache_misses']
        )
        totals['trace_cache_hit_rate'] = (
            totals['trace_cache_hits'] / trace_lookups
            if trace_lookups > 0
            else 0.0
        )
        totals['sorted_trace_ids_cache_hit_rate'] = (
            totals['sorted_trace_ids_cache_hits'] / sorted_lookups
            if sorted_lookups > 0
            else 0.0
        )
        return totals


def _effective_worker_cache_size(nprocs):
    """Return per-worker waveform cache size."""
    parallel_cache_size = int(
        getattr(config, 'catalog_waveform_cache_size_parallel', 0)
    )
    if parallel_cache_size > 0:
        return max(parallel_cache_size, MIN_WORKER_CACHE_SIZE)
    global_cache_size = max(
        int(getattr(config, 'catalog_waveform_cache_size', 5000)),
        MIN_WORKER_CACHE_SIZE,
    )
    return max(MIN_WORKER_CACHE_SIZE, global_cache_size // max(nprocs, 1))


def _set_cache_read_only():
    """
    Read the staged cache without locking when nothing can write it.

    A staged cache is a private copy, so its readers do not have to
    queue on a lock: SQLite can open it with ``immutable=1``.  A scan
    that may download waveforms writes the cache and must keep locking.
    """
    set_cache_read_only(
        is_cache_staged()
        and bool(getattr(
            config, 'catalog_waveform_require_prefetch', False))
    )


def _connect_worker_clients():
    """
    Prepare the process-local clients of a worker.

    The FDSN clients are created on first use, not here.  Creating them
    in every worker of every recycled pool makes each worker discover the
    service at startup: that is wasted work when the waveforms come from
    the cache, and it aborts the scan when the service is unreachable.
    """
    config.station_client = None
    _set_cache_read_only()
    if config.sds_data_path is not None:
        from obspy.clients.filesystem.sds import Client as SDSClient

        config.dataselect_client = SDSClient(config.sds_data_path)
    else:
        config.dataselect_client = None


def _silence_worker_console_logging():
    """Disable worker console logging to keep tqdm output stable."""
    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)
    root_logger.addHandler(logging.NullHandler())
    root_logger.setLevel(logging.INFO)


def _use_processed_cache(max_size):
    """Keep the filtered traces of this process in a bounded cache."""
    global _WORKER_PROCESSED
    _WORKER_PROCESSED = _ProcessedTraceCache(max_size)


def _prepare_catalog_for_pool(catalog):
    """
    Return the catalog to send to the workers, or ``None`` to inherit it.

    Sending the catalog costs a pickle and a copy per worker: for a
    catalog of a few hundred thousand events that is minutes of startup
    and gigabytes of memory.  A forking pool inherits the catalog from
    this process instead, so only the spawning pools need the copy.
    """
    global _WORKER_CATALOG
    if multiprocessing.get_start_method() == 'fork':
        _WORKER_CATALOG = catalog
        return None
    return catalog


def _worker_initializer(cfg_dict, worker_cache_size, catalog=None):
    """Initialize process-local worker state."""
    global _WORKER_WAVEFORM_PAIR
    global _WORKER_CATALOG
    global _WORKER_DIAGNOSTICS
    global _WORKER_PROCESSED

    _silence_worker_console_logging()
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    restored_cfg = from_picklable_config_dict(cfg_dict)
    config.clear()
    config.update(restored_cfg)
    _connect_worker_clients()
    config.catalog_waveform_cache_size = worker_cache_size
    if catalog is not None:
        _WORKER_CATALOG = catalog
    _WORKER_WAVEFORM_PAIR = WaveformPair()
    _WORKER_WAVEFORM_PAIR.single_precision_cache = True
    _WORKER_DIAGNOSTICS = ParallelWorkerDiagnostics()
    _WORKER_PROCESSED = _ProcessedTraceCache(worker_cache_size)
    parallel_log_sqlite_info()


def _fix_trace_id(stats):
    """
    Fix trace_id in an ObsPy stats object by replacing dots.

    This makes trace_id compliant with the FDSN standard.

    The fixes are done in place.

    :param stats: ObsPy stats object
    :type stats: ObsPy AttribDict
    """
    stats.network = stats.network.replace('.', '_')
    stats.station = stats.station.replace('.', '_')
    stats.location = stats.location.replace('.', '_')
    stats.channel = stats.channel.replace('.', '_')


def _process_pair(pair, waveform_pair):
    """Process a single pair and return result plus timing."""
    t_fetch_start = time.monotonic()
    pair_st = waveform_pair.get_waveform_pair(pair)
    waveform_fetch_dt = time.monotonic() - t_fetch_start
    tr1, tr2 = pair_st.traces
    t_cc_start = time.monotonic()
    if _WORKER_PROCESSED is None:
        lag, _, cc_max = cc_waveform_pair(tr1, tr2)
    else:
        lag, _, cc_max = cc_waveform_pair(
            _WORKER_PROCESSED.get(pair[0], tr1),
            _WORKER_PROCESSED.get(pair[1], tr2),
            processed=True,
        )
    crosscorr_dt = time.monotonic() - t_cc_start
    _fix_trace_id(tr1.stats)
    _fix_trace_id(tr2.stats)
    if waveform_fetch_dt > 5.0:
        logger.warning(
            '[rq:perf] Slow pair fetch: ev1=%s ev2=%s '
            'fetch=%.1fs cc=%.3fs tr1_npts=%d tr2_npts=%d',
            pair[0].evid,
            pair[1].evid,
            waveform_fetch_dt,
            crosscorr_dt,
            tr1.stats.npts,
            tr2.stats.npts,
        )
    return PairRecord(
        pair[0],
        pair[1],
        tr1.id,
        lag,
        cc_max,
        float(tr1.stats.sampling_rate),
    ), waveform_fetch_dt, crosscorr_dt


class _ProcessedTraceCache:
    """
    Cache of the demeaned and filtered traces of a worker.

    Cross-correlation demeans, tapers and bandpass-filters both traces
    of a pair, which costs more than the correlation itself.  A trace is
    shared by all the pairs of its event, and the pairs of an event
    reach the same worker, so the filtered copy is worth keeping.

    A processed trace is only used for cross-correlation, never for
    plots or alignment, so shrinking its data to single precision halves
    the memory it adds to the worker.
    """

    def __init__(self, max_size):
        self.max_size = max(min(int(max_size), PROCESSED_CACHE_MAX_SIZE), 2)
        self.hits = 0
        self.misses = 0
        self._traces = OrderedDict()

    @staticmethod
    def _key(event):
        return f'{event.evid}_{event.trace_id}'

    def get(self, event, trace):
        """Return the filtered trace, computing it on a miss."""
        key = self._key(event)
        cached = self._traces.get(key)
        if cached is not None:
            self._traces.move_to_end(key)
            self.hits += 1
            return cached
        self.misses += 1
        processed = process_waveforms(trace)
        processed.data = processed.data.astype('float32', copy=False)
        self._traces[key] = processed
        if len(self._traces) > self.max_size:
            self._traces.popitem(last=False)
        return processed

    def get_cache_stats(self):
        """Return the hit/miss counters of this cache."""
        lookups = self.hits + self.misses
        return {
            'processed_cache_hits': self.hits,
            'processed_cache_misses': self.misses,
            'processed_cache_hit_rate': (
                self.hits / lookups if lookups else 0.0
            ),
            'processed_cache_size': len(self._traces),
        }


class _PairCursor:
    """
    Track how far a scan got through its pair list.

    Blocks are handed to the workers in order but complete out of order,
    so the pairs below the *lowest unfinished block* are the only ones
    guaranteed to be in the database.  That position is what a restart
    resumes from; the pairs of the blocks still running are analyzed
    again, which is harmless because writing a pair replaces it.
    """

    def __init__(self, scan_id, start_index, write):
        self.scan_id = int(scan_id)
        self.start_index = int(start_index)
        self.next_start = int(start_index)
        self.outstanding = {}
        self.persisted = int(start_index)
        self.last_write = time.monotonic()
        self.after_persist = None
        self._write = write

    def submitted(self, start, length):
        """Record a block handed to a worker."""
        self.outstanding[int(start)] = int(length)
        self.next_start = int(start) + int(length)

    def completed(self, start):
        """Record a block whose results were stored."""
        self.outstanding.pop(int(start), None)

    def advance(self, count):
        """Move forward by count pairs, when pairs are done in order."""
        self.next_start = self.start_index + int(count)

    def value(self):
        """Return the first pair index that is not known to be stored."""
        return min(self.outstanding) if self.outstanding else self.next_start

    def maybe_persist(self, flush, force=False):
        """
        Store the cursor, after flushing the pending rows.

        :param flush: callable writing the pending pair rows to the
            database
        :param force: persist even when the interval has not elapsed
        """
        value = self.value()
        if value <= self.persisted:
            return
        if not force and time.monotonic() - self.last_write < (
            CURSOR_PERSIST_INTERVAL
        ):
            return
        flush()
        self._write(self.scan_id, value)
        if self.after_persist is not None:
            self.after_persist(value)
        self.persisted = value
        self.last_write = time.monotonic()


_RESULT_OK = 0
_RESULT_NO_WAVEFORM = 1
_RESULT_ERROR = 2
_EMPTY_MESSAGE = ''


def _worker_process_pair(idx1, idx2):
    """Process one pair in a worker and return a compact result tuple."""
    pair = (_WORKER_CATALOG[idx1], _WORKER_CATALOG[idx2])
    try:
        pair_out, fetch_dt, crosscorr_dt = _process_pair(
            pair,
            _WORKER_WAVEFORM_PAIR,
        )
        if _WORKER_DIAGNOSTICS is not None:
            _WORKER_DIAGNOSTICS.pairs_processed += 1
            _WORKER_DIAGNOSTICS.record_fetch(fetch_dt)
            _WORKER_DIAGNOSTICS.record_correlation(crosscorr_dt)
            _WORKER_DIAGNOSTICS.maybe_log()
        return (
            _RESULT_OK,
            idx1,
            idx2,
            pair_out.trace_id,
            pair_out.lag_samples,
            pair_out.cc_max,
            pair_out.sampling_rate_hz,
            fetch_dt,
            crosscorr_dt,
            _EMPTY_MESSAGE,
        )
    except NoWaveformError as err:
        return (
            _RESULT_NO_WAVEFORM,
            idx1,
            idx2,
            pair[0].trace_id,
            None,
            None,
            None,
            0.0,
            0.0,
            _safe_exception_message(err),
        )
    except BaseException as err:  # pylint: disable=broad-except
        message = f'{type(err).__name__}: {_safe_exception_message(err)}'
        logger.warning(
            f'[rq:worker] Error while processing pair '
            f'({pair[0].evid}, {pair[1].evid}): {message}'
        )
        logger.debug(
            f'[rq:worker] Worker traceback: {traceback.format_exc()}'
        )
        return (
            _RESULT_ERROR,
            idx1,
            idx2,
            pair[0].trace_id,
            None,
            None,
            None,
            0.0,
            0.0,
            message,
        )


def _worker_process_pairs(idx_pairs, start=0):
    """Process a contiguous block of pair indices in a worker."""
    root_logger = logging.getLogger()
    capture_handler = _WorkerLogCaptureHandler()
    root_logger.addHandler(capture_handler)
    try:
        results = [
            _worker_process_pair(idx1, idx2) for idx1, idx2 in idx_pairs
        ]
    finally:
        root_logger.removeHandler(capture_handler)
    cache_stats = _WORKER_WAVEFORM_PAIR.get_cache_stats()
    if _WORKER_PROCESSED is not None:
        cache_stats.update(_WORKER_PROCESSED.get_cache_stats())
    return {
        'start': start,
        'results': results,
        'worker_pid': os.getpid(),
        # Pss, not Rss: the workers share the catalog and the pair
        # arrays of the parent, and Rss would count them in full.
        'rss_mb': get_memory_mb(),
        'worker_messages': tuple(capture_handler.messages),
        'worker_cache_stats': cache_stats,
    }


def _pairs_per_task(npairs, nprocs):
    """Return the number of pairs to hand a worker in one task."""
    balanced = npairs // (BLOCKS_PER_WORKER * max(nprocs, 1))
    return min(PAIRS_PER_TASK, max(MIN_PAIRS_PER_TASK, balanced))


def _iter_pair_blocks(pair_indices, block_size=PAIRS_PER_TASK, start=0):
    """Yield the start index and pairs of contiguous blocks."""
    for position in range(start, len(pair_indices), block_size):
        yield position, pair_indices[position:position + block_size]


def _iter_pairs(pair_indices, start, stop, chunk=PAIRS_PER_TASK):
    """
    Yield the pairs of a range, one chunk at a time.

    A serial scan walks the whole range, which for a compact list read
    from disk has to be decoded a block at a time instead of all at
    once.

    :param pair_indices: pair list, an array or a compact reader
    :param start: first pair to yield
    :param stop: pair to stop before
    :param chunk: pairs decoded per step
    :return: iterator of ``(first, second)`` index pairs
    """
    for position in range(start, stop, chunk):
        block = pair_indices[position:min(position + chunk, stop)]
        for idx1, idx2 in block:
            yield int(idx1), int(idx2)


def _warn_if_cache_cannot_hold_a_group(worker_cache_size, nprocs):
    """
    Warn when a worker cache is smaller than one group of pairs.

    The pairs of an event are processed together, so a worker needs the
    whole neighbourhood in its cache to find the second waveform of a
    pair there.  A cache that only holds part of it evicts the entries
    it will need next, and the hit rate collapses.
    """
    from .scan_catalog_pairs import average_group_size
    avg_group = average_group_size()
    if avg_group <= 0 or worker_cache_size <= 0:
        return
    needed = int(avg_group * 1.25) + 1
    if worker_cache_size >= needed:
        return
    # A cached trace is a float32 array of cc_trace_length seconds, of
    # the order of 10 KiB for the usual sampling rates.
    total_gb = needed * nprocs * 10 / 1024 ** 2
    logger.warning(
        f'[rq:cache] A worker cache of {worker_cache_size:n} traces is '
        f'smaller than the {avg_group:,.0f} pairs that share their first '
        'event, so the second waveform of a pair is evicted before it is '
        'reused and the cache answers about half of the lookups. Set '
        f'catalog_waveform_cache_size_parallel to {needed:n} '
        f'(about {total_gb:.0f} GiB of worker memory with {nprocs:n} '
        'workers).'
    )


def _max_pending_futures(nprocs):
    """Return the bounded number of in-flight pair blocks."""
    return max(
        MIN_PENDING_FUTURES,
        PENDING_FUTURES_PER_WORKER * nprocs,
    )


def _result_to_row(result, state):
    """Convert a worker result tuple to a results-file row and timings."""
    status = result[0]
    message = result[-1]
    if status != _RESULT_OK and message:
        if status == _RESULT_ERROR:
            logger.warning(f'[rq:worker] {message}')
        else:
            log_once(logger, 'debug', message)
    return _result_row(result, state), result[-3], result[-2]


def _trace_index(state, trace_id):
    """Return the position of a trace id in the results file header."""
    trace_ids = state.get('result_trace_ids') or ()
    try:
        return trace_ids.index(trace_id)
    except ValueError:
        return 0


def _result_row(result, state):
    """Build the results-file row of a worker result tuple."""
    (status, idx1, idx2, trace_id, lag_samples, cc_max,
     sampling_rate_hz) = result[:7]
    return (
        status,
        _trace_index(state, trace_id),
        idx1,
        idx2,
        lag_samples,
        cc_max,
        sampling_rate_hz,
    )


def _hand_pending_rows(batch_of_pairs, state):
    """Give the pending result rows to the results file."""
    results = state.get('results')
    if results is None:
        batch_of_pairs.clear()
        return
    t_start = time.monotonic()
    for row in batch_of_pairs:
        results.append(row)
    count = len(batch_of_pairs)
    batch_of_pairs.clear()
    dt = time.monotonic() - t_start
    if dt > 1.0:
        logger.warning(
            '[rq:perf] Slow results write: dt=%.1fs n_pairs=%d',
            dt, count,
        )


def _flush_pair_batch_if_needed(batch_of_pairs, state):
    """Hand the pending result rows to the results file when it is full."""
    if len(batch_of_pairs) >= PAIR_WRITE_BATCH_ROWS:
        _hand_pending_rows(batch_of_pairs, state)


def _finalize_pair_processing(
    batch_of_pairs,
    pbar,
    npairs,
    state,
    waveform_pair,
):
    """Flush pending rows and emit final processing logs."""
    _hand_pending_rows(batch_of_pairs, state)
    if pbar is not None:
        pbar.close()
    elif npairs > 0:
        summary = progress_summary(
            state['total_pairs'],
            state['total_pairs'],
            state['start_time'],
        )
        logger.info(f'[rq:progress] Processing pairs: {summary}')
    if npairs == 0:
        return
    total_elapsed = time.monotonic() - state['start_time']
    log_pair_timing_split(
        npairs,
        total_elapsed,
        state['waveform_fetch_time'],
        state['crosscorr_time'],
    )
    log_pair_processing_report(state, npairs, total_elapsed)
    log_cache_stats(waveform_pair)


def _process_and_store_pair(
    pair, indices, waveform_pair, batch_of_pairs, state,
):
    """Process one pair and update batch/state counters."""
    pair_out, fetch_dt, crosscorr_dt = _process_pair(pair, waveform_pair)
    state['waveform_fetch_time'] += fetch_dt
    state['crosscorr_time'] += crosscorr_dt
    state['window_pair_count'] += 1
    state['window_fetch_time'] += fetch_dt
    state['window_crosscorr_time'] += crosscorr_dt
    batch_of_pairs.append((
        STATUS_OK,
        _trace_index(state, pair_out.trace_id),
        indices[0],
        indices[1],
        pair_out.lag_samples,
        pair_out.cc_max,
        pair_out.sampling_rate_hz,
    ))
    _flush_pair_batch_if_needed(batch_of_pairs, state)


def _process_candidate_pair(
    pair, indices, waveform_pair, batch_of_pairs, state,
):
    """Process one candidate pair and handle waveform-level errors."""
    try:
        _process_and_store_pair(
            pair,
            indices,
            waveform_pair,
            batch_of_pairs,
            state,
        )
    except (NoMetadataError, MetadataMismatchError) as msg:
        logger.error(f'[rq:worker] {msg}')
        rq_exit(1)
    except NoWaveformError as msg:
        log_once(logger, 'debug', msg)
        batch_of_pairs.append((
            STATUS_NO_WAVEFORM,
            _trace_index(state, pair[0].trace_id),
            indices[0],
            indices[1],
            None,
            None,
            None,
        ))
        _flush_pair_batch_if_needed(batch_of_pairs, state)


def _handle_one_result(
    result,
    catalog,
    cache_stats,
    total_analyzed,
    state,
    show_pbar,
    batch_of_pairs,
):
    """Update counters and batch from one pair result tuple."""
    _row, fetch_dt, crosscorr_dt = _result_to_row(result, state)
    state['waveform_fetch_time'] += fetch_dt
    state['crosscorr_time'] += crosscorr_dt
    state['window_pair_count'] += 1
    state['window_fetch_time'] += fetch_dt
    state['window_crosscorr_time'] += crosscorr_dt
    batch_of_pairs.append(_row)
    _flush_pair_batch_if_needed(batch_of_pairs, state)
    total_analyzed[0] += 1
    update_noninteractive_progress(
        state, cache_stats, show_pbar, total_analyzed[0],
    )


def _handle_block_result(
    payload,
    catalog,
    cache_stats,
    total_analyzed,
    state,
    show_pbar,
    pbar,
    batch_of_pairs,
):
    """Update counters and batch from a completed block of pairs."""
    cache_stats.update_from_result(payload)
    for message in payload.get('worker_messages', ()):
        log_once(logger, 'warning', f'[rq:worker] {message}')
    results = payload['results']
    for result in results:
        _handle_one_result(
            result,
            catalog,
            cache_stats,
            total_analyzed,
            state,
            show_pbar,
            batch_of_pairs,
        )
    if pbar is not None:
        pbar.update(len(results))


def _drain_pending_futures(
    pending,
    catalog,
    cache_stats,
    total_analyzed,
    state,
    show_pbar,
    pbar,
    batch_of_pairs,
    cursor=None,
):
    """Drain all remaining pending futures before closing the pool."""
    while pending:
        wait_for_sigint_pause()
        done, pending = wait(pending, return_when=FIRST_COMPLETED)
        for future in done:
            payload = future.result()
            _handle_block_result(
                payload,
                catalog,
                cache_stats,
                total_analyzed,
                state,
                show_pbar,
                pbar,
                batch_of_pairs,
            )
            if cursor is not None:
                cursor.completed(payload.get('start'))
                cursor.maybe_persist(_batch_flusher(batch_of_pairs, state))


def _record_slow_task(payload, task_duration, detector):
    """Feed the per-pair duration of a block into the detector."""
    if detector is None:
        return
    results = payload.get('results') or ()
    if not results:
        return
    idx1 = results[0][1]
    idx2 = results[0][2]
    detector.record(task_duration / len(results), f'{idx1},{idx2}')


def _handle_done_futures(
    done,
    executor,
    valid_pair_idx_iter,
    pending,
    catalog,
    cache_stats,
    total_analyzed,
    state,
    show_pbar,
    pbar,
    batch_of_pairs,
    t_before_wait,
    slow_task_detector,
    cursor=None,
):
    """Process completed futures and resubmit new work."""
    for future in done:
        wait_for_sigint_pause()
        t_result = time.monotonic()
        payload = future.result()
        _record_slow_task(
            payload, t_result - t_before_wait, slow_task_detector,
        )
        _handle_block_result(
            payload, catalog, cache_stats, total_analyzed,
            state, show_pbar, pbar, batch_of_pairs,
        )
        if cursor is not None:
            cursor.completed(payload.get('start'))
            cursor.maybe_persist(_batch_flusher(batch_of_pairs, state))
        if total_analyzed[0] - _handle_done_futures.chunk_start >= (
            _handle_done_futures._chunk_size
        ):
            _drain_pending_futures(
                pending, catalog, cache_stats, total_analyzed,
                state, show_pbar, pbar, batch_of_pairs, cursor=cursor,
            )
            return True
        try:
            block_start, idx_block = next(valid_pair_idx_iter)
        except StopIteration:
            continue
        pending.add(
            executor.submit(_worker_process_pairs, idx_block, block_start)
        )
        if cursor is not None:
            cursor.submitted(block_start, len(idx_block))
    return False


def _batch_flusher(batch_of_pairs, state):
    """Return a callable making the pending result rows durable."""
    def _flush():
        _hand_pending_rows(batch_of_pairs, state)
        results = state.get('results')
        if results is not None:
            results.sync()
    return _flush


def _make_pair_cursor(scan_id, start_index):
    """Return a cursor for the pair list of a scan, when it is on disk."""
    if scan_id is None:
        return None
    from .scan_catalog_pair_list import has_pair_list, write_cursor
    if not has_pair_list(scan_id):
        return None
    return _PairCursor(scan_id, start_index, write_cursor)


def _fill_initial_pending(
    executor, valid_pair_idx_iter, max_pending, cursor=None,
):
    """Submit initial batch of futures up to max_pending."""
    pending = set()
    while len(pending) < max_pending:
        try:
            block_start, idx_block = next(valid_pair_idx_iter)
        except StopIteration:
            break
        pending.add(
            executor.submit(_worker_process_pairs, idx_block, block_start)
        )
        if cursor is not None:
            cursor.submitted(block_start, len(idx_block))
    return pending


def _start_importer(scan_id, catalog, state):
    """
    Load the results of a scan in a process of its own.

    The database has a single writer, so the load cannot be made
    faster by running it beside the scan; what it buys is that the
    scan never waits for it, and that the database is filled while
    the scan runs instead of at the end.

    :return: the importer process, or None when it is disabled
    :rtype: multiprocessing.Process or None
    """
    if scan_id is None or not config.get(
        'catalog_scan_import_in_background', True
    ):
        return None
    stop_event = multiprocessing.get_context('fork').Event()
    process = multiprocessing.get_context('fork').Process(
        target=import_in_background,
        args=(scan_id, catalog, stop_event),
        name='rq-results-importer',
        daemon=True,
    )
    try:
        process.start()
    except (OSError, ValueError) as err:
        logger.warning(
            '[rq:importer] Cannot start the results importer, the '
            f'results will be loaded at the end: {err}'
        )
        return None
    state['importer'] = (process, stop_event)
    return process


def _stop_importer(state):
    """Ask the importer to load what is left and stop."""
    importer = state.pop('importer', None)
    if importer is None:
        return
    process, stop_event = importer
    stop_event.set()
    process.join(timeout=3600.0)
    if process.is_alive():
        logger.warning(
            '[rq:importer] The results importer is still loading; the '
            'next run will load what is left'
        )


def _store_results(catalog, state, results):
    """
    Load the results of a completed scan into the database.

    The file is removed only once every row is stored, so a run that is
    interrupted while loading is completed by the next one.

    :param catalog: events of the catalog, in the order of the pair list
    :param state: state of the pair processing
    :param results: writer of the results file
    """
    results.close()
    scan_id = state.get('scan_id')
    if scan_id is None:
        return
    _stop_importer(state)
    import_pending_results(scan_id, catalog, remove=True)


def _process_pair_chunk(
    valid_pair_idx_iter,
    chunk_size,
    nprocs,
    cfg_dict,
    catalog,
    worker_cache_size,
    cache_stats,
    state,
    show_pbar,
    pbar,
    total_analyzed,
    chunk_id=0,
    slow_task_detector=None,
    cursor=None,
):
    """Process one chunk of pairs with a fresh ProcessPoolExecutor.

    After the chunk completes, all workers exit, releasing fragmented
    memory back to the OS.  *total_analyzed* is a single-element list
    used to carry the running pair count across chunks.
    """
    _handle_done_futures.chunk_start = total_analyzed[0]
    _handle_done_futures._chunk_size = chunk_size
    batch_of_pairs = []
    # The writers of this process must not hold an open SQLite handle
    # across fork(): the pool workers inherit it.  The next batch of
    # pairs reopens the connection.
    close_pair_write_connection()
    t_pool_create = time.monotonic()
    with ProcessPoolExecutor(
        max_workers=nprocs,
        initializer=_worker_initializer,
        initargs=(
            cfg_dict,
            worker_cache_size,
            _prepare_catalog_for_pool(catalog),
        ),
    ) as executor:
        pool_startup = time.monotonic() - t_pool_create
        try:
            wait_for_sigint_pause()
            pending = _fill_initial_pending(
                executor, valid_pair_idx_iter,
                _max_pending_futures(nprocs),
                cursor=cursor,
            )
            while pending:
                wait_for_sigint_pause()
                t_before_wait = time.monotonic()
                done, pending = wait(
                    pending, return_when=FIRST_COMPLETED,
                )
                chunk_done = _handle_done_futures(
                    done, executor, valid_pair_idx_iter, pending,
                    catalog, cache_stats, total_analyzed,
                    state, show_pbar, pbar, batch_of_pairs,
                    t_before_wait, slow_task_detector,
                    cursor=cursor,
                )
                if chunk_done:
                    pool_shutdown = time.monotonic() - t_pool_create
                    _emit_chunk_diagnostics(
                        chunk_id,
                        _handle_done_futures.chunk_start,
                        total_analyzed[0],
                        batch_of_pairs,
                        pool_startup,
                        pool_shutdown,
                    )
                    return batch_of_pairs, False
        except KeyboardInterrupt:
            logger.info(
                '[rq:scan] Interrupted by user. Aborting parallel scan...'
            )
            _hand_pending_rows(batch_of_pairs, state)
            rq_exit(1, abort=True)
        except BrokenProcessPool as err:
            logger.info(
                '[rq:scan] Process pool interrupted while '
                'spawning/running workers. Aborting scan.'
            )
            logger.debug(
                f'[rq:scan] Broken process pool details: {err}'
            )
            _hand_pending_rows(batch_of_pairs, state)
            rq_exit(1, abort=True)
    pool_shutdown = time.monotonic() - t_pool_create
    _emit_chunk_diagnostics(
        chunk_id,
        _handle_done_futures.chunk_start,
        total_analyzed[0],
        batch_of_pairs,
        pool_startup,
        pool_shutdown,
    )
    return batch_of_pairs, True


def _emit_chunk_diagnostics(
    chunk_id,
    chunk_start,
    total_analyzed,
    batch_of_pairs,
    pool_startup,
    pool_shutdown,
):
    """Emit chunk-level diagnostics."""
    pairs_in_chunk = total_analyzed - chunk_start
    elapsed = pool_shutdown
    parallel_log_chunk_summary(
        chunk_id,
        pairs_in_chunk,
        elapsed,
        len(batch_of_pairs),
    )
    parallel_log_pool_recycle(chunk_id, pool_startup, pool_shutdown)
    parallel_log_result_buffer(
        chunk_id,
        len(batch_of_pairs),
        parallel_rss_gb(),
    )


def _process_valid_pair_indices_parallel(
    catalog,
    valid_pair_idx,
    npairs,
    state,
    show_pbar,
    pbar,
    start_index=0,
    cursor=None,
):
    """Process valid pair indices with a pool of workers."""
    nprocs = state['nprocs']
    worker_cache_size = _effective_worker_cache_size(nprocs)
    block_size = _pairs_per_task(npairs, nprocs)
    _warn_if_cache_cannot_hold_a_group(worker_cache_size, nprocs)
    logger.info(
        f'[rq:scan] Using parallel pair processing: '
        f'workers={nprocs:n}, worker_cache_size={worker_cache_size:n}, '
        f'pairs per task={block_size:n}'
    )
    cache_stats = _ParallelCacheStatsCollector()
    batch_of_pairs = []
    total_analyzed = [0]
    cfg_dict = to_picklable_config_dict(config)
    pair_iter = iter(
        _iter_pair_blocks(valid_pair_idx, block_size, start_index)
    )
    chunk_size = (
        WORKER_RECYCLE_CHUNK_SIZE
        if WORKER_RECYCLE_CHUNK_SIZE > 0
        else npairs + 1
    )
    chunk = 0
    done = False

    system_snapshot = ParallelSystemSnapshot()
    slow_task_detector = ParallelSlowTaskDetector()

    while not done:
        chunk += 1
        cache_stats.start_pool()
        chunk_batch, done = _process_pair_chunk(
            pair_iter,
            chunk_size,
            nprocs,
            cfg_dict,
            catalog,
            worker_cache_size,
            cache_stats,
            state,
            show_pbar,
            pbar,
            total_analyzed,
            chunk_id=chunk,
            slow_task_detector=slow_task_detector,
            cursor=cursor,
        )
        batch_of_pairs.extend(chunk_batch)
        if system_snapshot is not None:
            system_snapshot.maybe_log(
                total_analyzed[0],
                slurm_context=state.get('slurm_context'),
            )
        if not done:
            logger.info(
                f'[rq:scan] Worker pool recycled after chunk {chunk} '
                f'({total_analyzed[0]:n} pairs processed so far)'
            )
    _finalize_pair_processing(
        batch_of_pairs,
        pbar,
        total_analyzed[0],
        state,
        cache_stats,
    )
    if cursor is not None:
        cursor.maybe_persist(
            _batch_flusher(batch_of_pairs, state), force=True,
        )
    return total_analyzed[0]


def process_valid_pair_indices(
    catalog,
    valid_pair_idx,
    npairs,
    initial_processed=0,
    total_pairs=None,
    nprocs=1,
    slurm_context=None,
    scan_id=None,
    start_index=0,
):
    """Process valid pairs from index pairs."""
    logger.info('[rq:scan] Computing waveform cross-correlation...')
    state = init_pair_processing_state(
        npairs,
        initial_processed,
        total_pairs,
        scan_id=scan_id,
    )
    state['nprocs'] = nprocs
    state['slurm_context'] = slurm_context or {}
    show_pbar, pbar = init_progress_bar(state)
    cursor = _make_pair_cursor(scan_id, start_index)
    results = ResultsWriter(scan_id) if scan_id is not None else None
    if results is not None:
        state['results'] = results
        state['result_trace_ids'] = results.trace_ids
        if cursor is not None:
            cursor.after_persist = results.note_cursor
        _start_importer(scan_id, catalog, state)
    try:
        return _process_pairs_with_results(
            catalog,
            valid_pair_idx,
            npairs,
            state,
            show_pbar,
            pbar,
            nprocs=nprocs,
            start_index=start_index,
            cursor=cursor,
            results=results,
        )
    except BaseException:
        # The results file must survive an interrupted run: it holds
        # the pairs analyzed since the last cursor was stored, and
        # the next run loads what the importer did not.
        if results is not None:
            results.close()
        _stop_importer(state)
        raise


def _process_pairs_with_results(
    catalog,
    valid_pair_idx,
    npairs,
    state,
    show_pbar,
    pbar,
    nprocs=1,
    start_index=0,
    cursor=None,
    results=None,
):
    """Process the pairs, keeping the results on disk until the end."""
    if nprocs > 1 and npairs > 0:
        analyzed_pairs = _process_valid_pair_indices_parallel(
            catalog,
            valid_pair_idx,
            npairs,
            state,
            show_pbar,
            pbar,
            start_index=start_index,
            cursor=cursor,
        )
        if results is not None:
            _store_results(catalog, state, results)
        return analyzed_pairs
    _set_cache_read_only()
    waveform_pair = WaveformPair()
    _use_processed_cache(_effective_worker_cache_size(1))
    batch_of_pairs = []
    analyzed_pairs = 0
    pairs = _iter_pairs(valid_pair_idx, start_index, start_index + npairs)
    try:
        analyzed_pairs = _process_pairs_in_order(
            pairs, catalog, state, show_pbar, pbar, cursor,
            batch_of_pairs, waveform_pair,
        )
    except BaseException:
        _hand_pending_rows(batch_of_pairs, state)
        raise
    _finalize_pair_processing(
        batch_of_pairs,
        pbar,
        analyzed_pairs,
        state,
        waveform_pair,
    )
    if cursor is not None:
        cursor.maybe_persist(
            _batch_flusher(batch_of_pairs, state), force=True,
        )
    if results is not None:
        _store_results(catalog, state, results)
    return analyzed_pairs


def _process_pairs_in_order(
    pairs, catalog, state, show_pbar, pbar, cursor, batch_of_pairs,
    waveform_pair,
):
    """Process the pairs of a serial scan in order."""
    analyzed_pairs = 0
    for processed, (idx1, idx2) in enumerate(pairs, start=1):
        update_noninteractive_progress(
            state,
            waveform_pair,
            show_pbar,
            processed,
        )
        pair = (catalog[idx1], catalog[idx2])
        analyzed_pairs += 1
        if pbar is not None:
            pbar.update()
        _process_candidate_pair(
            pair,
            (idx1, idx2),
            waveform_pair,
            batch_of_pairs,
            state,
        )
        if cursor is not None:
            cursor.advance(processed)
            cursor.maybe_persist(_batch_flusher(batch_of_pairs, state))
    return analyzed_pairs
