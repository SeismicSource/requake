# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Unit tests for reading the waveform cache without locking.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""

import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

import numpy as np
from obspy import Trace, UTCDateTime

from requake.config import config
from requake.wfcache.storage import (
    has_exhausted_failure,
    is_cache_read_only,
    is_cache_staged,
    read_waveform_from_cache,
    register_waveform_failure,
    reset_waveform_cache_path,
    set_cache_read_only,
    set_cache_staged,
    write_waveform_to_cache,
)

MISSING = object()
START = UTCDateTime('2020-01-01T00:00:00')
TRACE_ID = 'IV.ATFO..HHZ'


def _build_trace():
    """Build a minimal trace suitable for cache storage."""
    tr = Trace(data=np.arange(20, dtype=np.float32))
    tr.stats.network = 'IV'
    tr.stats.station = 'ATFO'
    tr.stats.location = ''
    tr.stats.channel = 'HHZ'
    tr.stats.sampling_rate = 20.0
    tr.stats.starttime = START
    return tr


class TestReadOnlyCache(unittest.TestCase):
    """A staged cache must be readable without taking a lock."""

    def setUp(self):
        """Point the cache to a temporary database holding one window."""
        self.tmpdir = tempfile.TemporaryDirectory()
        self.saved_config = {
            key: config.get(key, MISSING)
            for key in (
                'args',
                'catalog_waveform_disk_cache_enabled',
                'catalog_waveform_disk_cache_path',
            )
        }
        config['args'] = Namespace(outdir=self.tmpdir.name)
        config['catalog_waveform_disk_cache_enabled'] = True
        config['catalog_waveform_disk_cache_path'] = str(
            Path(self.tmpdir.name) / 'waveform_cache.sqlite')
        set_cache_staged(False)
        set_cache_read_only(False)
        reset_waveform_cache_path()
        write_waveform_to_cache(
            'ev1', TRACE_ID, START, START + 10, _build_trace())
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        set_cache_read_only(False)
        set_cache_staged(False)
        for key, value in self.saved_config.items():
            if value is MISSING:
                config.pop(key, None)
            else:
                config[key] = value
        reset_waveform_cache_path()
        self.tmpdir.cleanup()

    def test_reads_still_work(self):
        """The windows stored before switching mode must still be found."""
        set_cache_read_only(True)
        self.assertTrue(is_cache_read_only())
        tr = read_waveform_from_cache(
            'ev1', TRACE_ID, START, START + 10)
        self.assertIsNotNone(tr)

    def test_waveform_writes_are_refused(self):
        """A read-only cache must not accept new windows."""
        set_cache_read_only(True)
        written = write_waveform_to_cache(
            'ev2', TRACE_ID, START, START + 10, _build_trace())
        self.assertFalse(written)
        set_cache_read_only(False)
        self.assertIsNone(
            read_waveform_from_cache('ev2', TRACE_ID, START, START + 10))

    def test_failure_writes_are_refused(self):
        """A read-only cache must not record download failures."""
        set_cache_read_only(True)
        register_waveform_failure(
            'ev3', TRACE_ID, START, START + 10, 'no data')
        set_cache_read_only(False)
        self.assertFalse(has_exhausted_failure('ev3', TRACE_ID))

    def test_staged_flag_round_trip(self):
        """The staging flag says whether the cache is a private copy."""
        self.assertFalse(is_cache_staged())
        set_cache_staged(True)
        self.assertTrue(is_cache_staged())
        set_cache_staged(False)
        self.assertFalse(is_cache_staged())


if __name__ == '__main__':
    unittest.main()
