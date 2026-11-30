# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Unit tests for scan_catalog restart/continue controls.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""

import sys
import tempfile
import itertools
import logging
import re
import unittest
import importlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import numpy as np

from requake.cli import parse_arguments
from requake.scan.scan_catalog import _process_pairs
from requake.scan.scan_catalog_pairs import (
    load_existing_pair_ids,
    mask_existing_pair_indices,
)
from requake.scan.scan_catalog_helpers import (
    init_progress_bar,
    log_pair_processing_report,
    resolve_scan_catalog_nprocs,
)
from requake.scan.slurm_diagnostics import (
    slurm_get_context,
    slurm_progress_suffix,
)
from requake.scan.scan_catalog_workers import (
    _PairCursor,
    _ParallelCacheStatsCollector,
    _ProcessedTraceCache,
    _effective_worker_cache_size,
    _max_pending_futures,
    process_valid_pair_indices,
    _handle_block_result,
    _iter_pair_blocks,
    _pairs_per_task,
    _prepare_catalog_for_pool,
    _silence_worker_console_logging,
)

SCAN_CATALOG_MODULE = importlib.import_module('requake.scan.scan_catalog')
PAIRS_MODULE = importlib.import_module('requake.scan.scan_catalog_pairs')
RUNTIME_MODULE = importlib.import_module('requake.scan.scan_catalog_helpers')
WORKERS_MODULE = importlib.import_module('requake.scan.scan_catalog_workers')


class _DummyEvent:
    """Minimal event object used by scan_catalog helper tests."""

    def __init__(self, evid):
        self.evid = evid


class _FakeFuture:
    """Simple future stub returning a precomputed result."""

    def __init__(self, result, executor):
        self._result = result
        self._executor = executor

    def result(self):
        return self._result


class _RecordingResults:
    """Results-writer stub counting the rows it receives."""

    def __init__(self):
        self.rows = 0

    def append(self, row):
        del row
        self.rows += 1

    def sync(self):
        pass


class _RecordingExecutor:
    """Executor stub recording max in-flight submissions."""

    max_pending_seen = 0

    def __init__(self, *args, **kwargs):
        del args, kwargs
        self.pending = set()
        _RecordingExecutor.max_pending_seen = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        del exc_type, exc, tb
        return False

    def submit(self, fn, idx_block, start=0):
        del fn
        results = [
            (
                WORKERS_MODULE._RESULT_OK,
                int(idx1),
                int(idx2),
                'WI.TDBA.00.HHZ',
                0,
                1.0,
                100.0,
                0.0,
                0.0,
                '',
            )
            for idx1, idx2 in idx_block
        ]
        future = _FakeFuture(
            {
                'start': start,
                'results': results,
                'worker_pid': 100 + int(results[0][1]),
                'worker_messages': (),
                'worker_cache_stats': {},
            },
            self,
        )
        self.pending.add(future)
        _RecordingExecutor.max_pending_seen = max(
            _RecordingExecutor.max_pending_seen,
            len(self.pending),
        )
        return future


class _DummyConfig:
    """Config stub used by scan_catalog helper tests."""

    def __init__(self):
        self.args = SimpleNamespace(traceid=None)
        self.catalog_trace_id = ['WI.TDBA.00.HHZ']


class TestScanCatalogResume(unittest.TestCase):
    """Test scan_catalog resume and overwrite selection features."""

    @staticmethod
    def _resolve_nprocs(nprocs, npairs, slurm_context=None):
        """Resolve nprocs with a config stub patched in."""
        dummy_config = SimpleNamespace(
            args=SimpleNamespace(nprocs=nprocs),
            catalog_scan_nprocs=0,
        )
        with patch.object(RUNTIME_MODULE, 'config', dummy_config):
            return resolve_scan_catalog_nprocs(npairs, slurm_context or {})

    def test_scan_catalog_force_flag(self):
        """--force should be accepted for scan catalog."""
        argv = ['requake', 'scan', 'catalog', '--force']
        with patch.object(sys, 'argv', argv):
            args = parse_arguments('requake')
        self.assertEqual(args.action, 'scan_catalog')
        self.assertTrue(args.force)
        self.assertFalse(args.force_continue)

    def test_scan_catalog_resume_flag(self):
        """--resume should be accepted for scan catalog."""
        argv = ['requake', 'scan', 'catalog', '--resume']
        with patch.object(sys, 'argv', argv):
            args = parse_arguments('requake')
        self.assertEqual(args.action, 'scan_catalog')
        self.assertFalse(args.force)
        self.assertTrue(args.force_continue)

    def test_scan_catalog_force_continue_flag(self):
        """The deprecated --force-continue spelling should keep working."""
        argv = ['requake', 'scan', 'catalog', '--force-continue']
        with patch.object(sys, 'argv', argv):
            args = parse_arguments('requake')
        self.assertEqual(args.action, 'scan_catalog')
        self.assertFalse(args.force)
        self.assertTrue(args.force_continue)

    def test_scan_catalog_force_modes_are_mutually_exclusive(self):
        """--force and --resume cannot be used together."""
        argv = [
            'requake',
            'scan',
            'catalog',
            '--force',
            '--resume',
        ]
        with patch.object(sys, 'argv', argv):
            with self.assertRaises(SystemExit) as exc:
                parse_arguments('requake')
        self.assertEqual(exc.exception.code, 2)

    def test_scan_catalog_nprocs_flag(self):
        """--nprocs should be accepted for scan catalog."""
        argv = ['requake', 'scan', 'catalog', '--nprocs', '4']
        with patch.object(sys, 'argv', argv):
            args = parse_arguments('requake')
        self.assertEqual(args.action, 'scan_catalog')
        self.assertEqual(args.nprocs, 4)

    def test_scan_catalog_nprocs_invalid(self):
        """--nprocs must be a non-negative integer."""
        argv = ['requake', 'scan', 'catalog', '--nprocs', '-1']
        with patch.object(sys, 'argv', argv):
            with self.assertRaises(SystemExit) as exc:
                parse_arguments('requake')
        self.assertEqual(exc.exception.code, 2)

    def test_load_existing_pair_ids_uses_canonical_keys(self):
        """Existing-pair IDs should be canonicalized by catalog index."""
        catalog = [_DummyEvent('A'), _DummyEvent('B'), _DummyEvent('C')]
        event_keys = [(10, 'A'), (11, 'B'), (12, 'C')]
        nevents = len(catalog)
        packed = {0 * nevents + 1, 1 * nevents + 2}
        with patch.object(
            PAIRS_MODULE,
            'read_event_key_rows',
            return_value=event_keys,
        ), patch.object(
            PAIRS_MODULE,
            'read_packed_pair_ids',
            return_value=packed,
        ):
            existing_ids = load_existing_pair_ids(catalog, 1)
        self.assertEqual(existing_ids, packed)

    def test_noninteractive_progress_uses_total_pair_count(self):
        """Resume progress log should use total pairs, not remaining."""
        with patch.object(
            WORKERS_MODULE,
            'init_progress_bar',
            return_value=(False, None),
        ), patch.object(
            WORKERS_MODULE,
            'update_noninteractive_progress',
        ) as update_progress, patch.object(
            WORKERS_MODULE,
            '_process_pair',
            side_effect=AssertionError('No pairs should be processed'),
        ), patch.object(
            WORKERS_MODULE,
            'WaveformPair',
            return_value=MagicMock(),
        ):
            process_valid_pair_indices(
                catalog=[],
                valid_pair_idx=np.empty((0, 2), dtype=np.int32),
                npairs=0,
                initial_processed=7,
                total_pairs=10,
            )
        self.assertFalse(update_progress.called)

    def test_tqdm_uses_total_and_initial_on_resume(self):
        """Resume progress bar should initialize with total and offset."""
        with patch.object(
            RUNTIME_MODULE.sys.stderr,
            'isatty',
            return_value=True,
        ), patch.object(
            RUNTIME_MODULE,
            'tqdm',
        ) as tqdm_mock:
            tqdm_mock.return_value = MagicMock()
            init_progress_bar(
                {
                    'nprocs': 1,
                    'total_pairs': 40,
                    'initial_processed': 12,
                }
            )
        kwargs = tqdm_mock.call_args.kwargs
        self.assertEqual(kwargs['total'], 40)
        self.assertEqual(kwargs['initial'], 12)

    def test_resolve_nprocs_prefers_cli(self):
        """CLI nprocs should override config value."""
        resolved = self._resolve_nprocs(nprocs=3, npairs=100)
        self.assertEqual(resolved, 3)

    def test_resolve_nprocs_auto_slurm(self):
        """Auto nprocs should use Slurm cpus per task."""
        resolved = self._resolve_nprocs(
            nprocs=None, npairs=100,
            slurm_context={'SLURM_CPUS_PER_TASK': '8'},
        )
        self.assertEqual(resolved, 8)

    def test_resolve_nprocs_clamps_to_pair_count(self):
        """Resolved workers should be clamped to pair count."""
        resolved = self._resolve_nprocs(nprocs=32, npairs=5)
        self.assertEqual(resolved, 5)

    def test_resolve_nprocs_uses_slurm_cpus_on_node(self):
        """Automatic nprocs should use SLURM_CPUS_ON_NODE."""
        resolved = self._resolve_nprocs(
            nprocs=None, npairs=100,
            slurm_context={'SLURM_CPUS_ON_NODE': '12'},
        )
        self.assertEqual(resolved, 12)

    def test_resolve_nprocs_parses_job_cpus_per_node(self):
        """Automatic nprocs should parse SLURM_JOB_CPUS_PER_NODE."""
        resolved = self._resolve_nprocs(
            nprocs=None, npairs=100,
            slurm_context={'SLURM_JOB_CPUS_PER_NODE': '8(x2),4'},
        )
        self.assertEqual(resolved, 8)

    def test_get_slurm_context_returns_only_set_values(self):
        """Slurm context should include only environment variables set."""
        env = {
            'SLURM_JOB_ID': '1234',
            'SLURM_CPUS_PER_TASK': '12',
            'SLURM_NODELIST': 'node001',
        }
        with patch.dict(RUNTIME_MODULE.os.environ, env, clear=True):
            context = slurm_get_context()
        self.assertEqual(context['SLURM_JOB_ID'], '1234')
        self.assertEqual(context['SLURM_CPUS_PER_TASK'], '12')
        self.assertEqual(context['SLURM_NODELIST'], 'node001')
        self.assertNotIn('SLURM_JOB_NAME', context)

    def test_slurm_progress_suffix(self):
        """Progress suffix should include compact Slurm metadata."""
        context = {
            'SLURM_JOB_ID': '77',
            'SLURM_PROCID': '2',
            'SLURM_NODELIST': 'nodeA',
            'SLURM_CPUS_PER_TASK': '16',
        }
        suffix = slurm_progress_suffix(context)
        self.assertIn('SLURM_JOB_ID=77', suffix)
        self.assertIn('SLURM_PROCID=2', suffix)
        self.assertIn('SLURM_NODELIST=nodeA', suffix)
        self.assertNotIn('SLURM_CPUS_PER_TASK', suffix)

    def test_max_pending_futures_is_bounded(self):
        """Pending futures should have a deterministic lower bound."""
        self.assertEqual(_max_pending_futures(1), 8)
        self.assertEqual(_max_pending_futures(4), 8)
        self.assertEqual(_max_pending_futures(20), 20)

    def test_effective_worker_cache_size_splits_global_cache(self):
        """Without override, parallel cache should split global budget."""
        dummy_config = SimpleNamespace(
            catalog_waveform_cache_size=5000,
            catalog_waveform_cache_size_parallel=0,
        )
        with patch.object(WORKERS_MODULE, 'config', dummy_config):
            size = _effective_worker_cache_size(7)
        self.assertEqual(size, 714)

    def test_effective_worker_cache_size_parallel_override(self):
        """Parallel override should set per-worker cache size directly."""
        dummy_config = SimpleNamespace(
            catalog_waveform_cache_size=5000,
            catalog_waveform_cache_size_parallel=1200,
        )
        with patch.object(WORKERS_MODULE, 'config', dummy_config):
            size = _effective_worker_cache_size(7)
        self.assertEqual(size, 1200)

    def test_process_valid_pair_indices_uses_parallel_branch(self):
        """nprocs>1 should route processing through parallel helper."""
        with patch.object(
            WORKERS_MODULE,
            'init_progress_bar',
            return_value=(False, None),
        ), patch.object(
            WORKERS_MODULE,
            '_process_valid_pair_indices_parallel',
            return_value=11,
        ) as parallel_mock:
            result = process_valid_pair_indices(
                catalog=[],
                valid_pair_idx=np.array([[0, 0]], dtype=np.int32),
                npairs=1,
                initial_processed=0,
                total_pairs=1,
                nprocs=2,
                slurm_context={},
            )
        self.assertEqual(result, 11)
        self.assertTrue(parallel_mock.called)

    def test_process_pairs_loads_inventory_before_trace_metadata(self):
        """Parent should load inventory before parent-side metadata writes."""
        call_order = []
        dummy_config = _DummyConfig()
        valid_pair_idx = np.empty((0, 2), dtype=np.int32)
        catalog = [_DummyEvent('A'), _DummyEvent('B')]

        def _mark_load_inventory():
            call_order.append('load_inventory')

        def _mark_store_trace_metadata(_trace_ids, _scan_id):
            call_order.append('store_trace_metadata')

        with (
            patch.object(SCAN_CATALOG_MODULE, 'config', dummy_config),
            patch.object(
                SCAN_CATALOG_MODULE,
                'write_pair_records',
            ),
            patch.object(
                SCAN_CATALOG_MODULE,
                'load_inventory',
                side_effect=_mark_load_inventory,
            ),
            patch.object(
                SCAN_CATALOG_MODULE,
                'store_trace_metadata_from_inventory',
                side_effect=_mark_store_trace_metadata,
            ),
            patch.object(
                SCAN_CATALOG_MODULE,
                'build_valid_pair_indices',
                return_value=valid_pair_idx,
            ),
            patch.object(
                SCAN_CATALOG_MODULE,
                'resolve_scan_catalog_nprocs',
                return_value=1,
            ),
            patch.object(
                SCAN_CATALOG_MODULE,
                'process_valid_pair_indices',
                return_value=0,
            ),
        ):
            _process_pairs(catalog, 1, continue_scan=False, slurm_context={})

        self.assertGreaterEqual(len(call_order), 2)
        self.assertEqual(call_order[0], 'load_inventory')
        self.assertEqual(call_order[1], 'store_trace_metadata')

    def test_worker_process_pairs_returns_compact_payload(self):
        """Block payload should carry compact per-pair result tuples."""
        dummy_pair_record = SimpleNamespace(
            trace_id='WI.TDBA.00.HHZ',
            lag_samples=12,
            cc_max=0.95,
            sampling_rate_hz=100.0,
        )
        waveform_pair = MagicMock()
        waveform_pair.get_cache_stats.return_value = {
            'trace_cache_hits': 1,
            'trace_cache_misses': 1,
            'trace_cache_hit_rate': 0.5,
            'sorted_trace_ids_cache_hits': 0,
            'sorted_trace_ids_cache_misses': 0,
            'sorted_trace_ids_cache_hit_rate': 0.0,
            'skipped_trace_hits': 0,
            'trace_cache_evictions': 0,
            'trace_cache_size': 1,
            'max_trace_cache_size': 10,
            'disk_cache_hits': 0,
            'disk_cache_misses': 0,
            'disk_cache_writes': 0,
            'disk_cache_read_errors': 0,
            'disk_cache_write_errors': 0,
        }
        with patch.object(
            WORKERS_MODULE,
            '_WORKER_WAVEFORM_PAIR',
            waveform_pair,
        ), patch.object(
            WORKERS_MODULE,
            '_WORKER_CATALOG',
            [_DummyEvent('A'), _DummyEvent('B'), _DummyEvent('C')],
        ), patch.object(
            WORKERS_MODULE,
            '_process_pair',
            return_value=(dummy_pair_record, 0.1, 0.2),
        ), patch.object(WORKERS_MODULE.os, 'getpid', return_value=321):
            payload = WORKERS_MODULE._worker_process_pairs(
                np.array([[0, 1], [1, 2]]),
            )
        self.assertEqual(payload['worker_pid'], 321)
        self.assertIsInstance(payload['worker_messages'], tuple)
        self.assertIsInstance(payload['worker_cache_stats'], dict)
        results = payload['results']
        expected = (
            WORKERS_MODULE._RESULT_OK,
            0,
            1,
            'WI.TDBA.00.HHZ',
            12,
            0.95,
            100.0,
            0.1,
            0.2,
            '',
        )
        self.assertEqual(results[0], expected)
        self.assertEqual(results[1][:3], (
            WORKERS_MODULE._RESULT_OK, 1, 2,
        ))

    def test_warns_when_the_cache_cannot_hold_a_group(self):
        """A cache smaller than a group of pairs must be reported."""
        # Numbers without a thousands separator: the message formats
        # them with the process locale.
        with patch.object(
            PAIRS_MODULE, 'average_group_size', return_value=800.0,
        ), patch.object(WORKERS_MODULE.logger, 'warning') as warning:
            WORKERS_MODULE._warn_if_cache_cannot_hold_a_group(500, 128)
        self.assertEqual(warning.call_count, 1)
        message = warning.call_args.args[0]
        self.assertIn('A worker cache of 500 traces is smaller', message)
        match = re.search(r'parallel to ([\d.,]+)', message)
        self.assertIsNotNone(match)
        # The separator follows the process locale.
        value = match[1].replace(',', '').replace('.', '')
        self.assertEqual(value, '1001')

    def test_does_not_warn_when_the_cache_holds_a_group(self):
        """A cache larger than a group of pairs is fine."""
        with patch.object(
            PAIRS_MODULE, 'average_group_size', return_value=20_000.0,
        ), patch.object(WORKERS_MODULE.logger, 'warning') as warning:
            WORKERS_MODULE._warn_if_cache_cannot_hold_a_group(30_000, 128)
        warning.assert_not_called()

    def test_catalog_is_inherited_by_a_forking_pool(self):
        """A forking pool inherits the catalog instead of copying it."""
        catalog = [_DummyEvent('ev1')]
        with patch.object(
            WORKERS_MODULE.multiprocessing,
            'get_start_method',
            return_value='fork',
        ):
            sent = _prepare_catalog_for_pool(catalog)
        self.assertIsNone(sent)
        self.assertIs(WORKERS_MODULE._WORKER_CATALOG, catalog)

    def test_catalog_is_sent_to_a_spawning_pool(self):
        """A spawning pool has to receive the catalog."""
        catalog = [_DummyEvent('ev1')]
        with patch.object(
            WORKERS_MODULE.multiprocessing,
            'get_start_method',
            return_value='spawn',
        ):
            sent = _prepare_catalog_for_pool(catalog)
        self.assertIs(sent, catalog)

    def test_worker_initializer_keeps_an_inherited_catalog(self):
        """A worker that inherits the catalog must not lose it."""
        inherited = [_DummyEvent('ev1')]
        with patch.object(
            WORKERS_MODULE, '_WORKER_CATALOG', inherited,
        ), patch.object(
            WORKERS_MODULE, '_silence_worker_console_logging',
        ), patch.object(
            WORKERS_MODULE, '_connect_worker_clients',
        ), patch.object(
            WORKERS_MODULE, 'from_picklable_config_dict',
            return_value={},
        ), patch.object(
            WORKERS_MODULE, 'WaveformPair',
        ), patch.object(
            WORKERS_MODULE, 'ParallelWorkerDiagnostics',
        ), patch.object(
            WORKERS_MODULE, 'parallel_log_sqlite_info',
        ), patch.object(
            WORKERS_MODULE.signal, 'signal',
        ):
            WORKERS_MODULE._worker_initializer({}, 100, None)
            self.assertIs(WORKERS_MODULE._WORKER_CATALOG, inherited)

    def test_processed_cache_reuses_the_filtered_trace(self):
        """Filtering a trace must happen once, not once per pair."""
        event = _DummyEvent('ev1')
        event.trace_id = 'IV.ATFO..HHZ'
        trace = SimpleNamespace(data=None)
        filtered = SimpleNamespace(data=np.zeros(4))
        cache = _ProcessedTraceCache(10)
        with patch.object(
            WORKERS_MODULE, 'process_waveforms', return_value=filtered,
        ) as process:
            first = cache.get(event, trace)
            second = cache.get(event, trace)
        self.assertIs(first, second)
        self.assertEqual(process.call_count, 1)
        self.assertEqual(cache.hits, 1)
        self.assertEqual(cache.misses, 1)
        stats = cache.get_cache_stats()
        self.assertEqual(stats['processed_cache_hits'], 1)
        self.assertEqual(stats['processed_cache_hit_rate'], 0.5)

    def test_processed_cache_evicts_the_oldest_trace(self):
        """The cache must not grow past its size."""
        cache = _ProcessedTraceCache(2)
        filtered = SimpleNamespace(data=np.zeros(4))
        ev1 = _DummyEvent('ev1')
        ev1.trace_id = 'IV.ATFO..HHZ'
        ev2 = _DummyEvent('ev2')
        ev2.trace_id = 'IV.ATFO..HHZ'
        ev3 = _DummyEvent('ev3')
        ev3.trace_id = 'IV.ATFO..HHZ'
        with patch.object(
            WORKERS_MODULE, 'process_waveforms', return_value=filtered,
        ):
            cache.get(ev1, SimpleNamespace(data=None))
            cache.get(ev2, SimpleNamespace(data=None))
            cache.get(ev3, SimpleNamespace(data=None))
        self.assertEqual(cache.get_cache_stats()['processed_cache_size'], 2)

    def test_pairs_per_task_balances_small_scans(self):
        """A short pair list still gives each worker several tasks."""
        self.assertEqual(_pairs_per_task(9_578_329_698, 128), 100_000)
        self.assertEqual(_pairs_per_task(1_000_000, 128), 1_953)
        self.assertEqual(_pairs_per_task(3_000_000, 8), 93_750)
        self.assertEqual(_pairs_per_task(10, 4), 1_000)
        self.assertEqual(_pairs_per_task(0, 8), 1_000)

    def test_pair_cursor_follows_the_unfinished_blocks(self):
        """The cursor must stop at the lowest block still running."""
        stored = []
        cursor = _PairCursor(1, 0, lambda scan_id, value: stored.append(value))
        cursor.submitted(0, 100)
        cursor.submitted(100, 100)
        cursor.submitted(200, 100)
        self.assertEqual(cursor.value(), 0)
        cursor.completed(0)
        self.assertEqual(cursor.value(), 100)
        cursor.completed(200)
        self.assertEqual(cursor.value(), 100)
        cursor.completed(100)
        self.assertEqual(cursor.value(), 300)

    def test_pair_cursor_persists_after_the_interval(self):
        """The cursor must reach the disk, after flushing the rows."""
        written = []
        cursor = _PairCursor(
            1, 0, lambda scan_id, value: written.append(value),
        )
        cursor.last_write -= 3600
        cursor.submitted(0, 100)
        cursor.completed(0)
        flush = MagicMock()
        cursor.maybe_persist(flush)
        flush.assert_called_once()
        self.assertEqual(written, [100])
        # A second call within the interval writes nothing.
        cursor.submitted(100, 100)
        cursor.completed(100)
        cursor.maybe_persist(flush)
        self.assertEqual(written, [100])
        # Unless the scan asks for it.
        cursor.maybe_persist(flush, force=True)
        self.assertEqual(written, [100, 200])

    def test_pair_cursor_does_not_move_backwards(self):
        """A cursor already stored must not be written again."""
        written = []
        cursor = _PairCursor(
            1, 50, lambda scan_id, value: written.append(value),
        )
        cursor.advance(0)
        cursor.maybe_persist(MagicMock(), force=True)
        self.assertEqual(written, [])

    def test_pair_list_reports_whether_it_was_built(self):
        """A list built now must not count as reused.

        A freshly built list means the scan has to mask the pairs still
        stored from an earlier run.
        """
        meta = {'npairs': 3, 'version': 2}
        with patch.object(
            SCAN_CATALOG_MODULE, 'load_pair_list',
            return_value=(None, None),
        ), patch.object(
            SCAN_CATALOG_MODULE, 'build_pair_list', return_value=meta,
        ), patch.object(
            SCAN_CATALOG_MODULE, 'open_compact_pair_list',
            return_value=np.zeros((3, 2), dtype=np.int32),
        ):
            _, npairs, reused = SCAN_CATALOG_MODULE._pair_list_from_disk(
                [_DummyEvent('A')], 1, 1, 'abc',
            )
        self.assertEqual(npairs, 3)
        self.assertFalse(reused)

    def test_pair_list_built_now_is_read_back(self):
        """A list built during the scan is opened in its own format."""
        from requake.config import config
        from requake.scan import scan_catalog_pair_list as pair_list
        previous_args = config.get('args', None)
        with tempfile.TemporaryDirectory() as tmpdir:
            config['args'] = SimpleNamespace(outdir=tmpdir)
            self.addCleanup(config.__setitem__, 'args', previous_args)
            meta = pair_list.write_pair_list(
                np.array([[0, 1], [0, 2], [1, 2]], dtype='<i4'),
                1, catalog_id=1, params_hash='abc', nevents=3,
            )
            with patch.object(
                SCAN_CATALOG_MODULE, 'load_pair_list',
                return_value=(None, None),
            ), patch.object(
                SCAN_CATALOG_MODULE, 'build_pair_list',
                return_value=meta,
            ):
                pair_idx, npairs, reused = (
                    SCAN_CATALOG_MODULE._pair_list_from_disk(
                        [_DummyEvent('A')], 1, 1, 'abc',
                    )
                )
            self.assertFalse(reused)
            self.assertEqual(npairs, 3)
            self.assertEqual(
                pair_idx[:3].tolist(), [[0, 1], [0, 2], [1, 2]])

    def test_pair_list_reports_a_reused_list(self):
        """A list already on disk must be reported as reused."""
        with patch.object(
            SCAN_CATALOG_MODULE, 'load_pair_list',
            return_value=({'npairs': 2}, np.zeros((2, 2), dtype=np.int32)),
        ), patch.object(
            SCAN_CATALOG_MODULE, 'build_pair_list',
        ) as build:
            _, npairs, reused = SCAN_CATALOG_MODULE._pair_list_from_disk(
                [_DummyEvent('A')], 1, 1, 'abc',
            )
        self.assertEqual(npairs, 2)
        self.assertTrue(reused)
        build.assert_not_called()

    def test_resuming_a_complete_scan_does_nothing(self):
        """A scan that ran to completion must not be reprocessed."""
        with patch.object(
            SCAN_CATALOG_MODULE, '_scan_is_complete', return_value=True,
        ), patch.object(
            SCAN_CATALOG_MODULE, 'build_valid_pair_indices',
        ) as build, patch.object(
            SCAN_CATALOG_MODULE, 'process_valid_pair_indices',
        ) as process:
            result = _process_pairs(
                [_DummyEvent('A')], 1, continue_scan=True, slurm_context={},
            )
        self.assertEqual(result, (0, 0))
        build.assert_not_called()
        process.assert_not_called()

    def test_iter_pair_blocks_is_contiguous(self):
        """Task blocks should be contiguous slices covering every pair."""
        pair_idx = np.array([[idx, idx + 1] for idx in range(7)])
        blocks = list(_iter_pair_blocks(pair_idx, 3))
        self.assertEqual([start for start, _ in blocks], [0, 3, 6])
        self.assertEqual([len(block) for _, block in blocks], [3, 3, 1])
        np.testing.assert_array_equal(
            np.concatenate([block for _, block in blocks], axis=0), pair_idx,
        )

    def test_iter_pair_blocks_starts_where_the_scan_resumes(self):
        """A resumed scan must skip the pairs below the cursor."""
        pair_idx = np.array([[idx, idx + 1] for idx in range(10)])
        blocks = list(_iter_pair_blocks(pair_idx, 3, start=4))
        self.assertEqual([start for start, _ in blocks], [4, 7])
        np.testing.assert_array_equal(blocks[0][1], pair_idx[4:7])

    def test_parallel_path_bounds_pending_futures(self):
        """Parallel scheduler should never exceed max_pending futures."""
        valid_pair_idx = np.array([[idx, idx + 1] for idx in range(40)])
        catalog = [_DummyEvent(f'ev_{idx}') for idx in range(41)]
        state = {
            'scan_id': 1,
            'nprocs': 2,
            'initial_processed': 0,
            'total_pairs': len(valid_pair_idx),
            'waveform_fetch_time': 0.0,
            'crosscorr_time': 0.0,
            'window_pair_count': 0,
            'window_fetch_time': 0.0,
            'window_crosscorr_time': 0.0,
            'next_log_time': 0.0,
            'window_start_time': 0.0,
            'slurm_context': {},
            'start_time': 0.0,
        }

        def _fake_wait(pending, return_when):
            del return_when
            future = next(iter(pending))
            pending.remove(future)
            future._executor.pending.remove(future)
            return {future}, pending

        with patch.object(
            WORKERS_MODULE,
            'ProcessPoolExecutor',
            _RecordingExecutor,
        ), patch.object(
            WORKERS_MODULE,
            'wait',
            side_effect=_fake_wait,
        ), patch.object(
            WORKERS_MODULE,
            'to_picklable_config_dict',
            return_value={},
        ), patch.object(
            WORKERS_MODULE,
            '_effective_worker_cache_size',
            return_value=100,
        ), patch.object(
            WORKERS_MODULE,
            'update_noninteractive_progress',
        ), patch.object(
            WORKERS_MODULE,
            '_finalize_pair_processing',
        ), patch.object(
            WORKERS_MODULE,
            '_flush_pair_batch_if_needed',
        ):
            analyzed = (
                WORKERS_MODULE._process_valid_pair_indices_parallel(
                    catalog,
                    valid_pair_idx,
                    len(valid_pair_idx),
                    state,
                    show_pbar=False,
                    pbar=None,
                )
            )
        self.assertEqual(analyzed, len(valid_pair_idx))
        self.assertLessEqual(
            _RecordingExecutor.max_pending_seen,
            WORKERS_MODULE._max_pending_futures(2),
        )

    def test_parallel_path_flushes_batches_at_threshold(self):
        """Parallel path should flush parent batches at the fixed threshold."""
        npairs = WORKERS_MODULE.PAIR_WRITE_BATCH_ROWS + 200
        valid_pair_idx = np.array(
            [[idx, idx + 1] for idx in range(npairs)])
        catalog = [_DummyEvent(f'ev_{idx}') for idx in range(npairs + 1)]
        state = {
            'scan_id': 1,
            'nprocs': 2,
            'initial_processed': 0,
            'total_pairs': len(valid_pair_idx),
            'waveform_fetch_time': 0.0,
            'crosscorr_time': 0.0,
            'window_pair_count': 0,
            'window_fetch_time': 0.0,
            'window_crosscorr_time': 0.0,
            'next_log_time': 0.0,
            'window_start_time': 0.0,
            'slurm_context': {},
            'start_time': 0.0,
        }
        flush_lengths = []
        written = _RecordingResults()
        state['results'] = written

        def _fake_wait(pending, return_when):
            del return_when
            future = next(iter(pending))
            pending.remove(future)
            future._executor.pending.remove(future)
            return {future}, pending

        def _record_finalize(batch_of_pairs, pbar, npairs, state_arg, cache):
            del pbar, npairs, state_arg, cache
            flush_lengths.append(len(batch_of_pairs))

        with patch.object(
            WORKERS_MODULE,
            'ProcessPoolExecutor',
            _RecordingExecutor,
        ), patch.object(
            WORKERS_MODULE,
            'wait',
            side_effect=_fake_wait,
        ), patch.object(
            WORKERS_MODULE,
            'to_picklable_config_dict',
            return_value={},
        ), patch.object(
            WORKERS_MODULE,
            '_effective_worker_cache_size',
            return_value=100,
        ), patch.object(
            WORKERS_MODULE,
            'update_noninteractive_progress',
        ), patch.object(
            WORKERS_MODULE,
            '_finalize_pair_processing',
            side_effect=_record_finalize,
        ):
            WORKERS_MODULE._process_valid_pair_indices_parallel(
                catalog,
                valid_pair_idx,
                len(valid_pair_idx),
                state,
                show_pbar=False,
                pbar=None,
            )
        self.assertEqual(
            written.rows, WORKERS_MODULE.PAIR_WRITE_BATCH_ROWS)
        self.assertEqual(flush_lengths[-1], 200)

    def test_silence_worker_console_logging(self):
        """Worker logging setup should remove visible root handlers."""
        root_logger = logging.getLogger()
        original_handlers = list(root_logger.handlers)
        original_level = root_logger.level
        extra_handler = logging.StreamHandler(stream=sys.stderr)
        root_logger.addHandler(extra_handler)
        try:
            _silence_worker_console_logging()
            self.assertEqual(root_logger.level, logging.INFO)
            self.assertEqual(len(root_logger.handlers), 1)
            self.assertIsInstance(root_logger.handlers[0], logging.NullHandler)
        finally:
            root_logger.handlers.clear()
            root_logger.handlers.extend(original_handlers)
            root_logger.setLevel(original_level)

    def test_handle_block_result_logs_worker_messages_in_parent(self):
        """Forwarded worker messages should be logged by parent once."""
        payload = {
            'results': [
                (
                    WORKERS_MODULE._RESULT_NO_WAVEFORM,
                    0,
                    1,
                    'WI.TDBA.00.HHZ',
                    None,
                    None,
                    None,
                    0.0,
                    0.0,
                    'unique worker failure detail 1',
                ),
                (
                    WORKERS_MODULE._RESULT_OK,
                    1,
                    2,
                    'WI.TDBA.00.HHZ',
                    3,
                    0.5,
                    100.0,
                    0.1,
                    0.2,
                    '',
                ),
            ],
            'worker_pid': 7,
            'worker_messages': (
                'unique worker warning one',
                'unique worker warning one',
            ),
            'worker_cache_stats': {},
        }
        catalog = [
            _DummyEvent('A'),
            _DummyEvent('B'),
            _DummyEvent('C'),
        ]
        state = {
            'scan_id': 1,
            'window_pair_count': 0,
            'waveform_fetch_time': 0.0,
            'crosscorr_time': 0.0,
            'window_fetch_time': 0.0,
            'window_crosscorr_time': 0.0,
        }
        total_analyzed = [0]
        batch_of_pairs = []
        with patch.object(
            WORKERS_MODULE, 'update_noninteractive_progress',
        ), patch.object(
            WORKERS_MODULE.logger, 'isEnabledFor', return_value=True,
        ), patch.object(
            WORKERS_MODULE.logger, 'warning',
        ) as warning, patch.object(
            WORKERS_MODULE.logger, 'debug',
        ) as debug:
            _handle_block_result(
                payload,
                catalog,
                MagicMock(),
                total_analyzed,
                state,
                False,
                None,
                batch_of_pairs,
            )
        self.assertEqual(total_analyzed, [2])
        self.assertEqual(len(batch_of_pairs), 2)
        warnings = [call.args[0] for call in warning.call_args_list]
        self.assertEqual(warnings, ['[rq:worker] unique worker warning one'])
        debugs = [call.args[0] for call in debug.call_args_list]
        self.assertEqual(debugs, ['unique worker failure detail 1'])
        self.assertEqual(state['window_pair_count'], 2)

    def test_pair_processing_report_contains_benchmark_fields(self):
        """End report should include stable metrics for comparisons."""
        state = {
            'nprocs': 7,
            'initial_processed': 10,
            'total_pairs': 110,
            'waveform_fetch_time': 12.0,
            'crosscorr_time': 8.0,
        }
        with patch.object(RUNTIME_MODULE.logger, 'info') as info_log:
            log_pair_processing_report(
                state,
                analyzed_pairs=100,
                elapsed=40.0,
            )
        self.assertEqual(info_log.call_count, 1)
        message = info_log.call_args.args[0]
        self.assertIn('[rq:report] Pair processing report:', message)
        self.assertIn('mode=parallel', message)
        self.assertIn('workers=7', message)
        self.assertIn('analyzed_pairs=100', message)
        self.assertIn('skipped_pairs=10', message)
        self.assertIn('total_pairs=110', message)
        self.assertIn('elapsed_s=40.000', message)
        self.assertIn('pairs_per_s=2.5', message)

    def test_parallel_cache_stats_collector_aggregates_workers(self):
        """Parallel cache collector should merge worker snapshots."""
        collector = _ParallelCacheStatsCollector()
        collector.update_from_result(
            {
                'worker_pid': 11,
                'worker_cache_stats': {
                    'trace_cache_hits': 10,
                    'trace_cache_misses': 5,
                    'sorted_trace_ids_cache_hits': 2,
                    'sorted_trace_ids_cache_misses': 2,
                    'skipped_trace_hits': 1,
                    'trace_cache_evictions': 0,
                    'trace_cache_size': 4,
                    'max_trace_cache_size': 100,
                    'disk_cache_hits': 7,
                    'disk_cache_misses': 1,
                    'disk_cache_writes': 0,
                    'disk_cache_read_errors': 0,
                    'disk_cache_write_errors': 0,
                },
            }
        )
        collector.update_from_result(
            {
                'worker_pid': 22,
                'worker_cache_stats': {
                    'trace_cache_hits': 30,
                    'trace_cache_misses': 10,
                    'sorted_trace_ids_cache_hits': 3,
                    'sorted_trace_ids_cache_misses': 1,
                    'skipped_trace_hits': 2,
                    'trace_cache_evictions': 1,
                    'trace_cache_size': 5,
                    'max_trace_cache_size': 100,
                    'disk_cache_hits': 10,
                    'disk_cache_misses': 3,
                    'disk_cache_writes': 1,
                    'disk_cache_read_errors': 0,
                    'disk_cache_write_errors': 0,
                },
            }
        )
        stats = collector.get_cache_stats()
        self.assertEqual(stats['trace_cache_hits'], 40)
        self.assertEqual(stats['trace_cache_misses'], 15)
        self.assertEqual(stats['trace_cache_size'], 9)
        self.assertEqual(stats['max_trace_cache_size'], 200)
        self.assertEqual(stats['disk_cache_hits'], 17)
        self.assertEqual(stats['disk_cache_misses'], 4)
        self.assertAlmostEqual(stats['trace_cache_hit_rate'], 40 / 55)


class TestMaskExistingPairs(unittest.TestCase):
    """Validate in-place masking of already processed pairs."""

    @staticmethod
    def _reference(pairs, remove, nevents):
        return np.array(
            [
                p for p in pairs
                if int(p[0]) * nevents + int(p[1]) not in remove
            ],
            dtype=np.int32,
        )

    @staticmethod
    def _random_pairs(npairs, nevents):
        rng = np.random.default_rng(0)
        combos = list(itertools.combinations(range(nevents), 2))
        chosen = rng.choice(len(combos), npairs, replace=False)
        return np.array([combos[i] for i in chosen], dtype=np.int32)

    def test_mask_matches_reference_and_reuses_buffer(self):
        """Masking must compact in place, without a second copy."""
        nevents = 40
        pairs = self._random_pairs(500, nevents)
        remove = {int(i) * nevents + int(j) for i, j in pairs[100:200]}
        expected = self._reference(pairs, remove, nevents)
        filtered, skipped = mask_existing_pair_indices(
            pairs, remove, nevents
        )
        self.assertEqual(skipped, 100)
        np.testing.assert_array_equal(filtered, expected)
        self.assertTrue(np.shares_memory(filtered, pairs))

    def test_mask_across_chunk_boundaries(self):
        """Chunked masking must give the same result as one pass."""
        nevents = 60
        pairs = self._random_pairs(500, nevents)
        remove = {int(i) * nevents + int(j) for i, j in pairs[::7]}
        expected = self._reference(pairs, remove, nevents)
        with patch.object(PAIRS_MODULE, '_MASK_CHUNK_PAIRS', 7):
            filtered, skipped = mask_existing_pair_indices(
                pairs, remove, nevents
            )
        self.assertEqual(skipped, len(remove))
        np.testing.assert_array_equal(filtered, expected)

    def test_no_existing_pairs_keeps_input(self):
        """Without stored pairs, the input array is returned unchanged."""
        pairs = np.zeros((3, 2), dtype=np.int32)
        filtered, skipped = mask_existing_pair_indices(pairs, set(), 10)
        self.assertIs(filtered, pairs)
        self.assertEqual(skipped, 0)


if __name__ == '__main__':
    unittest.main()
