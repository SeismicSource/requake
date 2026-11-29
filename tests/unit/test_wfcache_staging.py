# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Unit tests for staging the waveform cache on node-local storage.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""

import os
import sqlite3
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import numpy as np
from obspy import Trace, UTCDateTime

from requake.config import config
from requake.wfcache import storage as storage_mod
from requake.wfcache import staging as staging_mod
from requake.wfcache.staging import (
    _prune_stale_copies,
    _staged_path,
    merge_staged_cache,
    stage_cache_for_scan,
)
from requake.wfcache.storage import (
    get_waveform_cache_db_path,
    register_waveform_failure,
    write_waveform_to_cache,
)

MISSING = object()
START = UTCDateTime('2020-01-01T00:00:00')


def _build_trace(starttime):
    """Build a minimal trace suitable for cache storage."""
    tr = Trace(data=np.arange(20, dtype=np.float32))
    tr.stats.starttime = starttime
    tr.stats.delta = 1.0
    tr.stats.network = 'IV'
    tr.stats.station = 'ATFO'
    tr.stats.location = ''
    tr.stats.channel = 'HHZ'
    return tr


def _row_count(path, table):
    """Return the number of rows in one cache table."""
    conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
    try:
        return conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
    finally:
        conn.close()


class TestCacheStaging(unittest.TestCase):
    """Validate the node-local staging of the waveform cache."""

    def setUp(self):
        """Store and override config values used by the tests."""
        self.config_keys = (
            'args',
            'catalog_waveform_disk_cache_enabled',
            'catalog_waveform_disk_cache_path',
            'catalog_waveform_disk_cache_stage_dir',
            'catalog_waveform_cache_failure_max_retries',
            'catalog_waveform_cache_failure_backoff_s',
        )
        self.original_config = {
            key: config.get(key, MISSING) for key in self.config_keys
        }
        self.cache_dir = tempfile.TemporaryDirectory()
        self.stage_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.cache_dir.cleanup)
        self.addCleanup(self.stage_dir.cleanup)
        config['catalog_waveform_disk_cache_enabled'] = True
        config['catalog_waveform_disk_cache_path'] = None
        config['args'] = Namespace(outdir=self.cache_dir.name)
        storage_mod.reset_waveform_cache_path()

    def tearDown(self):
        """Restore config values and forget the staged path."""
        for key, value in self.original_config.items():
            if value is MISSING:
                config.pop(key, None)
            else:
                config[key] = value
        storage_mod.reset_waveform_cache_path()

    def _populate_cache(self):
        """Store one waveform and one failure in the shared cache."""
        write_waveform_to_cache(
            'ev1', 'IV.ATFO..HHZ', START, START + 10, _build_trace(START),
        )
        register_waveform_failure(
            'ev2', 'IV.ATFO..HHZ', START, START + 10, 'no data',
        )
        return get_waveform_cache_db_path()

    def test_stage_copies_cache_and_switches_path(self):
        """Staging must copy the cache and point the config at the copy."""
        canonical = self._populate_cache()
        config['catalog_waveform_disk_cache_stage_dir'] = self.stage_dir.name
        staging = stage_cache_for_scan()
        self.assertIsNotNone(staging)
        self.assertEqual(staging.canonical_path, str(canonical))
        self.assertNotEqual(staging.staged_path, str(canonical))
        self.assertEqual(
            str(get_waveform_cache_db_path()), staging.staged_path
        )
        self.assertEqual(
            _row_count(staging.staged_path, 'waveform_cache'), 1
        )
        self.assertEqual(
            _row_count(staging.staged_path, 'waveform_failures'), 1
        )

    def test_stage_skipped_without_stage_dir(self):
        """No staging happens without a staging directory."""
        self._populate_cache()
        self.assertIsNone(stage_cache_for_scan())

    def test_stage_skipped_when_source_missing(self):
        """A missing shared cache must not be staged."""
        config['catalog_waveform_disk_cache_stage_dir'] = self.stage_dir.name
        self.assertIsNone(stage_cache_for_scan())

    def test_merge_brings_back_only_new_rows(self):
        """Only the rows written during the run must be merged back."""
        canonical = self._populate_cache()
        config['catalog_waveform_disk_cache_stage_dir'] = self.stage_dir.name
        staging = stage_cache_for_scan()
        self.assertIsNotNone(staging)
        # rows written while the scan runs go to the staged copy
        write_waveform_to_cache(
            'ev3', 'IV.ATFO..HHZ', START, START + 10, _build_trace(START),
        )
        register_waveform_failure(
            'ev4', 'IV.ATFO..HHZ', START, START + 10, 'no data',
        )
        self.assertEqual(
            _row_count(staging.staged_path, 'waveform_cache'), 2
        )
        merge_staged_cache(staging)
        self.assertEqual(_row_count(canonical, 'waveform_cache'), 2)
        self.assertEqual(_row_count(canonical, 'waveform_failures'), 2)
        self.assertFalse(Path(staging.staged_path).exists())


class TestStagedCopyName(unittest.TestCase):
    """The staged copy must be private to the process that made it."""

    def test_staged_path_carries_the_pid(self):
        """Two scans on the same node must not stage to the same file."""
        path = _staged_path('/dev/shm')
        self.assertEqual(str(path.parent), '/dev/shm')
        self.assertEqual(
            path.name, f'waveform_cache_{os.getpid()}.sqlite')

    def test_prune_removes_dead_copies(self):
        """A copy left by a process that is gone is removed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            dead = Path(tmpdir) / 'waveform_cache_424242.sqlite'
            dead.write_bytes(b'x')
            dead_wal = Path(f'{dead}-wal')
            dead_wal.write_bytes(b'x')
            with patch.object(
                staging_mod.os, 'kill', side_effect=ProcessLookupError,
            ):
                _prune_stale_copies(tmpdir)
            self.assertFalse(dead.exists())
            self.assertFalse(dead_wal.exists())

    def test_prune_keeps_copies_of_live_processes(self):
        """A copy of a running process is kept, including our own."""
        with tempfile.TemporaryDirectory() as tmpdir:
            alive = Path(tmpdir) / 'waveform_cache_515151.sqlite'
            alive.write_bytes(b'x')
            mine = _staged_path(tmpdir)
            mine.write_bytes(b'x')
            with patch.object(staging_mod.os, 'kill', return_value=None):
                _prune_stale_copies(tmpdir)
            self.assertTrue(alive.exists())
            self.assertTrue(mine.exists())


if __name__ == '__main__':
    unittest.main()
