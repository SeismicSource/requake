# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Unit tests for the results file of a catalog scan.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""
import tempfile
import threading
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

from requake.catalog import RequakeEvent
from requake.config import config
from requake.database.pairs import PairRecord
from requake.scan import scan_catalog_results as results_mod
from requake.scan import scan_catalog_workers as workers_mod
from requake.scan.scan_catalog_pair_list import (
    PairListWriter,
    read_cursor,
)
from requake.scan.scan_catalog_results import (
    STATUS_NO_WAVEFORM,
    STATUS_OK,
    ResultsWriter,
    has_results,
    import_pending_results,
    remove_results,
)

MISSING = object()
TRACE_ID = 'IV.ATFO..HHZ'


def _event(index):
    """Build a minimal event for the catalog of a scan."""
    return RequakeEvent(
        evid=f'ev{index:03d}',
        orig_time=f'2010-01-01T00:00:{index % 60:02d}',
        lon=10.0 + index * 1e-3,
        lat=45.0 + index * 1e-3,
        depth=10.0,
        mag_type='Ml',
        mag=2.0,
        trace_id=TRACE_ID,
    )


def _rows(count):
    """Return result rows for the first pairs of a scan."""
    return [
        (STATUS_NO_WAVEFORM, 0, index, index + 1, None, None, None)
        if index % 10 == 0 else
        (STATUS_OK, 0, index, index + 1, 12, 0.42, 40.0)
        for index in range(count)
    ]


def _write_rows(writer, rows):
    """Append rows to a results file."""
    for row in rows:
        writer.append(row)


class TestResultsFile(unittest.TestCase):
    """A results file must survive a restart and a truncated tail."""

    def setUp(self):
        """Point the output directory to a temporary one."""
        self.tmpdir = tempfile.TemporaryDirectory()
        self.saved = {
            key: config.get(key, MISSING)
            for key in (
                'args', 'outdir', 'catalog_trace_id',
                'catalog_scan_import_in_background',
            )
        }
        config['catalog_scan_import_in_background'] = False
        config['args'] = Namespace(outdir=self.tmpdir.name)
        config['outdir'] = self.tmpdir.name
        config['catalog_trace_id'] = [TRACE_ID]
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for key, value in self.saved.items():
            if value is MISSING:
                config.pop(key, None)
            else:
                config[key] = value
        self.tmpdir.cleanup()

    def test_rows_round_trip_through_the_file(self):
        """The rows written to the file are read back unchanged."""
        writer = ResultsWriter(1)
        self.assertTrue(has_results(1) or writer.path is not None)
        _write_rows(writer, _rows(5))
        writer.close()
        chunks = list(results_mod._chunks(writer.path))
        self.assertEqual(len(chunks), 1)
        _offset, rows = chunks[0]
        expected = [
            tuple(0.0 if value is None else value for value in row[:5])
            + (row[6] or 0.0,)
            for row in _rows(5)
        ]
        actual = [
            tuple(0.0 if value is None else value for value in row[:5])
            + (row[6] or 0.0,)
            for row in rows
        ]
        self.assertEqual(actual, expected)

    def test_truncated_tail_is_discarded(self):
        """A batch cut short by a kill is not read as garbage."""
        writer = ResultsWriter(1)
        _write_rows(writer, _rows(results_mod.RESULTS_FLUSH_ROWS))
        writer.sync()
        good_length = writer.path.stat().st_size
        _write_rows(writer, _rows(10))
        writer.close()
        with open(writer.path, 'r+b') as fh:
            fh.truncate(writer.path.stat().st_size - 7)
        chunks = list(results_mod._chunks(writer.path))
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0][0], good_length)
        self.assertEqual(len(chunks[0][1]), results_mod.RESULTS_FLUSH_ROWS)

    def test_lost_rows_roll_the_position_back(self):
        """A position that points past the file loses no pair."""
        pair_list = PairListWriter(1)
        pair_list.write_block(np.array([[0, 1], [1, 2]], dtype=np.int32))
        pair_list.finish()
        writer = ResultsWriter(1)
        _write_rows(writer, _rows(5))
        writer.sync()
        writer.note_cursor(3)
        writer.close()
        good_length = writer.path.stat().st_size
        writer = ResultsWriter(1)
        _write_rows(writer, _rows(5))
        writer.sync()
        writer.note_cursor(9)
        self.assertEqual(writer.path.stat().st_size, 2 * good_length)
        writer.close()
        # a crash kept only the first batch of the file
        with open(writer.path, 'r+b') as fh:
            fh.truncate(good_length)
        from requake.scan.scan_catalog_pair_list import write_cursor
        write_cursor(1, 9)
        self.assertEqual(read_cursor(1), 9)
        self.assertEqual(results_mod.reconcile_results(1), 3)
        self.assertEqual(read_cursor(1), 3)

    def test_a_full_file_is_handed_to_the_importer(self):
        """A file that reaches the rotation size is closed and renamed."""
        with patch.object(results_mod, 'RESULTS_ROTATE_ROWS', 3):
            writer = ResultsWriter(1)
            _write_rows(writer, _rows(3))
            writer.note_cursor(3)
            self.assertEqual(writer.path.stat().st_size, 0)
            rotated = results_mod.pending_files(1)
            self.assertEqual(len(rotated), 1)
            self.assertEqual(rotated[0].name, 'results-000001.bin')
            writer.close()
        rows = [row for _offset, rows in results_mod._chunks(rotated[0])
                for row in rows]
        self.assertEqual(len(rows), 3)
        self.assertEqual(results_mod._read_meta(1)['samples'], [[0, 3]])

    def test_handed_over_files_are_loaded_first(self):
        """The closed files reach the database before the open one."""
        catalog = [_event(index) for index in range(8)]
        with patch.object(results_mod, 'RESULTS_ROTATE_ROWS', 3):
            writer = ResultsWriter(1)
            _write_rows(writer, _rows(3))
            writer.note_cursor(3)
            _write_rows(writer, _rows(2))
            writer.close()
        self.assertEqual(len(results_mod.pending_files(1)), 1)
        loaded = []
        with patch.object(
            results_mod, 'write_pair_records',
            side_effect=lambda pairs, scan_id, append: loaded.append(
                len(pairs)),
        ):
            total = import_pending_results(1, catalog)
        self.assertEqual(total, 5)
        self.assertEqual(loaded, [3, 2])
        self.assertFalse(results_mod.pending_files(1))
        self.assertFalse(has_results(1))

    def test_the_importer_loads_what_is_handed_over(self):
        """The background loop drains the closed files and returns."""
        catalog = [_event(index) for index in range(8)]
        with patch.object(results_mod, 'RESULTS_ROTATE_ROWS', 3):
            writer = ResultsWriter(1)
            _write_rows(writer, _rows(3))
            writer.note_cursor(3)
            writer.close()
        stop = threading.Event()
        stop.set()
        loaded = []
        with patch.object(
            results_mod, 'write_pair_records',
            side_effect=lambda pairs, scan_id, append: loaded.append(
                len(pairs)),
        ):
            results_mod.import_in_background(1, catalog, stop)
        self.assertEqual(loaded, [3])
        self.assertFalse(results_mod.pending_files(1))

    def test_the_importer_reports_its_progress(self):
        """A long load says where it is, under its own tag."""
        catalog = [_event(index) for index in range(8)]
        with patch.object(results_mod, 'RESULTS_ROTATE_ROWS', 3):
            writer = ResultsWriter(1)
            _write_rows(writer, _rows(3))
            writer.note_cursor(3)
            writer.close()
        stop = threading.Event()
        stop.set()
        with patch.object(results_mod, 'write_pair_records'):
            with patch.object(results_mod, 'IMPORT_PROGRESS_ROWS', 2):
                with self.assertLogs(
                    'scan_catalog_results', level='INFO'
                ) as logs:
                    results_mod.import_in_background(1, catalog, stop)
        progress = [
            line for line in logs.output if results_mod.IMPORTER_TAG in line
        ]
        self.assertTrue(progress)
        self.assertTrue(
            any('Loaded 3 pairs from results-000001.bin' in line
                and 'pairs/s' in line
                for line in progress)
        )

    def test_a_restart_hands_the_leftover_to_the_importer(self):
        """What a killed run left open becomes a file to load."""
        pair_list = PairListWriter(1)
        pair_list.write_block(np.array([[0, 1]], dtype=np.int32))
        pair_list.finish()
        writer = ResultsWriter(1)
        _write_rows(writer, _rows(4))
        writer.sync()
        writer.close()
        from requake.scan.scan_catalog_pair_list import write_cursor
        write_cursor(1, 4)
        target = results_mod.hand_over_leftover(1)
        self.assertIsNotNone(target)
        self.assertFalse(results_mod.has_results(1))
        self.assertEqual(
            [path.name for path in results_mod.pending_files(1)],
            ['results-000001.bin'],
        )
        meta = results_mod._read_meta(1)
        self.assertEqual(meta['length'], 0)
        self.assertEqual(meta['samples'], [])
        self.assertEqual(read_cursor(1), 4)
        self.assertEqual(results_mod.reconcile_results(1), 4)
        writer = ResultsWriter(1)
        self.assertEqual(writer.sequence, 1)
        writer.close()
        self.assertEqual(len(results_mod.pending_files(1)), 1)

    def test_a_clean_file_is_not_rescanned(self):
        """A restart trusts the length the last sync recorded."""
        writer = ResultsWriter(1)
        _write_rows(writer, _rows(3))
        writer.sync()
        writer.close()
        with patch.object(
            results_mod, '_valid_length',
            side_effect=AssertionError('rescanned a clean file'),
        ):
            writer = ResultsWriter(1)
        expected = 3 * results_mod.RECORD.size + (
            results_mod.CHUNK_HEADER.size + results_mod.CHUNK_CRC.size
        )
        self.assertEqual(writer.path.stat().st_size, expected)
        writer.close()

    def test_writer_drops_the_truncated_tail_before_appending(self):
        """A restart appends after the last good batch, not after junk."""
        writer = ResultsWriter(1)
        _write_rows(writer, _rows(results_mod.RESULTS_FLUSH_ROWS))
        writer.sync()
        good_length = writer.path.stat().st_size
        writer.close()
        with open(writer.path, 'r+b') as fh:
            fh.seek(good_length)
            fh.write(b'\x00' * 13)
        writer = ResultsWriter(1)
        self.assertEqual(writer.path.stat().st_size, good_length)
        _write_rows(writer, _rows(3))
        writer.close()
        total = sum(
            len(rows) for _offset, rows in results_mod._chunks(writer.path)
        )
        self.assertEqual(total, results_mod.RESULTS_FLUSH_ROWS + 3)

    def test_pending_results_are_imported_and_removed(self):
        """The database receives every stored row, then the file goes."""
        catalog = [_event(index) for index in range(6)]
        writer = ResultsWriter(1)
        _write_rows(writer, _rows(5))
        writer.close()
        imported = []
        with patch.object(
            results_mod, 'write_pair_records',
            side_effect=lambda pairs, scan_id, append: imported.extend(
                pairs),
        ):
            count = import_pending_results(1, catalog)
        self.assertEqual(count, 5)
        self.assertEqual(len(imported), 5)
        by_evid = {pair.event1.evid: pair for pair in imported}
        good = by_evid['ev001']
        self.assertEqual(good.event2.evid, 'ev002')
        self.assertEqual(good.trace_id, TRACE_ID)
        self.assertAlmostEqual(good.cc_max, 0.42, places=5)
        self.assertEqual(good.sampling_rate_hz, 40.0)
        self.assertEqual(good.lag_samples, 12)
        failed = by_evid['ev000']
        self.assertIsNone(failed.lag_samples)
        self.assertIsNone(failed.cc_max)
        self.assertFalse(has_results(1))

    def test_import_is_idempotent(self):
        """Loading the same file twice stores the same rows twice over."""
        catalog = [_event(index) for index in range(4)]
        writer = ResultsWriter(1)
        _write_rows(writer, _rows(3))
        writer.close()
        calls = []
        with patch.object(
            results_mod, 'write_pair_records',
            side_effect=lambda pairs, scan_id, append: calls.append(
                len(pairs)),
        ):
            first = import_pending_results(1, catalog, remove=False)
            second = import_pending_results(1, catalog, remove=True)
        self.assertEqual(first, 3)
        self.assertEqual(second, 3)
        self.assertEqual(calls, [3, 3])
        self.assertFalse(has_results(1))

    def test_force_removes_the_results_file(self):
        """A replaced scan starts without the results of the old one."""
        writer = ResultsWriter(1)
        _write_rows(writer, _rows(2))
        writer.close()
        self.assertTrue(has_results(1))
        remove_results(1)
        self.assertFalse(has_results(1))
        self.assertFalse(
            Path(self.tmpdir.name, 'scan_1_pairs', 'results.json').exists()
        )

    def _run_scan(self, npairs, fail_after=None):
        """Run a serial scan over npairs pairs with stubbed waveforms."""
        catalog = [_event(index) for index in range(npairs + 1)]
        block = np.array(
            [[index, index + 1] for index in range(npairs)], dtype=np.int32)
        pair_list = PairListWriter(1)
        pair_list.write_block(block)
        pair_list.finish()
        calls = []

        def _fake_process_pair(pair, waveform_pair):
            del waveform_pair
            if fail_after is not None and len(calls) >= fail_after:
                raise SystemExit('interrupted')
            calls.append(pair)
            return (
                PairRecord(pair[0], pair[1], TRACE_ID, 7, 0.5, 40.0),
                0.001,
                0.001,
            )

        with patch.object(
            workers_mod, '_process_pair', side_effect=_fake_process_pair,
        ), patch.object(
            workers_mod, '_set_cache_read_only',
        ), patch.object(
            workers_mod, 'WaveformPair', return_value=MagicMock(),
        ), patch.object(
            workers_mod, '_use_processed_cache',
        ), patch.object(
            workers_mod, 'update_noninteractive_progress',
        ), patch.object(
            workers_mod, 'log_cache_stats',
        ), patch.object(
            workers_mod, 'log_pair_processing_report',
        ):
            workers_mod.process_valid_pair_indices(
                catalog, block, npairs, nprocs=1, scan_id=1,
            )
        return catalog

    def test_scan_writes_results_then_loads_them(self):
        """A scan fills the results file, loads it, then removes it."""
        stored = []
        with patch.object(
            results_mod, 'write_pair_records',
            side_effect=lambda pairs, scan_id, append: stored.extend(pairs),
        ):
            self._run_scan(4)
        self.assertEqual(len(stored), 4)
        self.assertEqual(stored[0].event1.evid, 'ev000')
        self.assertEqual(read_cursor(1), 4)
        self.assertFalse(has_results(1))

    def test_interrupted_scan_keeps_its_results(self):
        """An interrupted run leaves the pairs it analyzed on disk."""
        stored = []
        with patch.object(
            results_mod, 'write_pair_records',
            side_effect=lambda pairs, scan_id, append: stored.extend(pairs),
        ):
            with self.assertRaises(SystemExit):
                self._run_scan(6, fail_after=3)
            self.assertEqual(stored, [])
            self.assertTrue(has_results(1))
            self.assertEqual(read_cursor(1), 0)
            catalog = [_event(index) for index in range(7)]
            loaded = import_pending_results(1, catalog)
        self.assertEqual(loaded, 3)
        self.assertEqual(len(stored), 3)
        self.assertFalse(has_results(1))

    def test_file_grows_without_the_database(self):
        """Writing results never opens the database."""
        with patch.object(
            results_mod, 'write_pair_records',
            side_effect=AssertionError('the writer touched the database'),
        ):
            writer = ResultsWriter(1)
            _write_rows(writer, _rows(results_mod.RESULTS_FLUSH_ROWS + 1))
            writer.close()


if __name__ == '__main__':
    unittest.main()
