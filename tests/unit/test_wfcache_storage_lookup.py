# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Unit tests for waveform-cache lookup behavior.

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
from unittest.mock import patch

import numpy as np
from obspy import Trace, UTCDateTime

from requake.config import config
from requake.wfcache import storage as storage_mod
from requake.catalog.catalog import RequakeEvent
from requake.waveforms.waveform_pair import WaveformPair
from requake.wfcache.storage import (
    clear_waveform_failure,
    get_waveform_cache_db_path,
    has_exhausted_failure,
    read_cache_meta,
    read_waveform_from_cache,
    register_waveform_failure,
    should_skip_waveform_download,
    write_cache_meta,
    write_waveform_to_cache,
)

MISSING = object()


class _CountingConnection:
    """Wrap a connection and count the statements executed through it."""

    def __init__(self, conn):
        self._conn = conn
        self.executes = 0

    def execute(self, *args, **kwargs):
        """Count and forward one statement."""
        self.executes += 1
        return self._conn.execute(*args, **kwargs)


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


class TestWaveformCacheStorageLookup(unittest.TestCase):
    """Validate cache lookup with exact and covering windows."""

    def setUp(self):
        """Store and override config values used by storage helpers."""
        self.config_keys = (
            'args',
            'catalog_waveform_disk_cache_enabled',
            'catalog_waveform_disk_cache_path',
            'catalog_waveform_cache_failure_max_retries',
            'catalog_waveform_cache_failure_backoff_s',
        )
        self.original_config = {
            key: config.get(key, MISSING) for key in self.config_keys
        }

    def tearDown(self):
        """Restore config values modified by tests."""
        for key, value in self.original_config.items():
            if value is MISSING:
                config.pop(key, None)
            else:
                config[key] = value

    def test_read_waveform_from_covering_window(self):
        """Read should trim and return a trace from a covering cache row."""
        with tempfile.TemporaryDirectory() as tmpdir:
            config['catalog_waveform_disk_cache_enabled'] = True
            config['args'] = Namespace(outdir=tmpdir)

            start = UTCDateTime('2020-01-01T00:00:00')
            wide_end = start + 19
            trace = _build_trace(start)
            wrote = write_waveform_to_cache(
                'ev1',
                'IV.ATFO..HHZ',
                start,
                wide_end,
                trace,
            )
            self.assertTrue(wrote)

            req_start = start + 5
            req_end = start + 10
            cut_trace = read_waveform_from_cache(
                'ev1',
                'IV.ATFO..HHZ',
                req_start,
                req_end,
            )
            self.assertIsNotNone(cut_trace)
            self.assertAlmostEqual(
                float(cut_trace.stats.starttime.timestamp),
                float(req_start.timestamp),
                places=6,
            )
            self.assertEqual(cut_trace.stats.npts, 6)

    def test_cache_path_is_resolved_once(self):
        """Repeated lookups must not repeat the OUTDIR mkdir."""
        with tempfile.TemporaryDirectory() as tmpdir:
            config['catalog_waveform_disk_cache_enabled'] = True
            config['args'] = Namespace(outdir=tmpdir)
            calls = []
            real_mkdir = Path.mkdir

            def counting_mkdir(path, *args, **kwargs):
                calls.append(path)
                return real_mkdir(path, *args, **kwargs)

            with patch.object(Path, 'mkdir', counting_mkdir):
                paths = [get_waveform_cache_db_path() for _ in range(5)]
            path = paths[0]
            self.assertEqual(len(calls), 1)
            self.assertEqual(path.name, 'waveform_cache.sqlite')

    def test_cache_file_existence_is_memoized(self):
        """A missing cache file must be reported once, then refreshed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            config['catalog_waveform_disk_cache_enabled'] = True
            config['args'] = Namespace(outdir=tmpdir)
            path = get_waveform_cache_db_path()
            self.assertFalse(storage_mod._cache_file_exists(path))
            start = UTCDateTime('2020-01-01T00:00:00')
            # A read on a missing cache must not create the file.
            self.assertIsNone(
                read_waveform_from_cache('ev1', 'IV.ATFO..HHZ', start, start)
            )
            self.assertFalse(storage_mod._cache_file_exists(path))
            write_waveform_to_cache(
                'ev1', 'IV.ATFO..HHZ', start, start + 10,
                _build_trace(start),
            )
            self.assertTrue(storage_mod._cache_file_exists(path))

    def test_explicit_cache_path_overrides_outdir(self):
        """An explicit cache path must win over the OUTDIR default."""
        with tempfile.TemporaryDirectory() as tmpdir, \
                tempfile.TemporaryDirectory() as cachedir:
            config['catalog_waveform_disk_cache_enabled'] = True
            explicit = Path(cachedir) / 'nested' / 'cache.sqlite'
            config['catalog_waveform_disk_cache_path'] = str(explicit)
            config['args'] = Namespace(outdir=tmpdir)
            path = get_waveform_cache_db_path()
            self.assertEqual(path, explicit)
            self.assertTrue(path.parent.is_dir())
            self.assertFalse(
                (Path(tmpdir) / 'waveform_cache.sqlite').exists()
            )

    def test_cache_meta_is_memoized(self):
        """The same cache_meta key must be read from disk only once."""
        with tempfile.TemporaryDirectory() as tmpdir:
            config['catalog_waveform_disk_cache_enabled'] = True
            config['args'] = Namespace(outdir=tmpdir)
            write_cache_meta('tp_min_IV.ATFO..HHZ', '1.5')
            path = get_waveform_cache_db_path()
            storage_mod._CACHE_META_MEMO.clear()
            proxy = _CountingConnection(
                storage_mod._get_cache_connection(path)
            )
            with patch.object(
                storage_mod, '_get_cache_connection', lambda _p: proxy
            ):
                first = read_cache_meta('tp_min_IV.ATFO..HHZ')
                second = read_cache_meta('tp_min_IV.ATFO..HHZ')
            self.assertEqual(first, '1.5')
            self.assertEqual(second, '1.5')
            self.assertEqual(proxy.executes, 1)
            write_cache_meta('tp_min_IV.ATFO..HHZ', '2.5')
            self.assertEqual(read_cache_meta('tp_min_IV.ATFO..HHZ'), '2.5')

    def test_failure_check_is_memoized_and_invalidated(self):
        """Repeated failure checks must reuse the first answer."""
        with tempfile.TemporaryDirectory() as tmpdir:
            config['catalog_waveform_disk_cache_enabled'] = True
            config['catalog_waveform_cache_failure_max_retries'] = 0
            config['catalog_waveform_cache_failure_backoff_s'] = 600
            storage_mod._FAILURE_LIMITS = None
            config['args'] = Namespace(outdir=tmpdir)
            start = UTCDateTime('2020-01-01T00:00:00')
            end = start + 10
            register_waveform_failure(
                'ev1', 'IV.ATFO..HHZ', start, end, 'no data',
            )
            storage_mod._FAILURE_CHECK_MEMO.clear()
            path = get_waveform_cache_db_path()
            proxy = _CountingConnection(
                storage_mod._get_cache_connection(path)
            )
            with patch.object(
                storage_mod, '_get_cache_connection', lambda _p: proxy
            ):
                self.assertTrue(has_exhausted_failure('ev1', 'IV.ATFO..HHZ'))
                self.assertTrue(has_exhausted_failure('ev1', 'IV.ATFO..HHZ'))
            self.assertEqual(proxy.executes, 1)
            clear_waveform_failure('ev1', 'IV.ATFO..HHZ', start, end)
            self.assertFalse(has_exhausted_failure('ev1', 'IV.ATFO..HHZ'))

    def test_pair_stream_uses_memory_cache_without_lookup(self):
        """A cached trace must not trigger a failure-cache statement."""
        trace_id = 'IV.ATFO..HHZ'
        events = [
            RequakeEvent(evid=evid, trace_id=trace_id)
            for evid in ('ev_a', 'ev_b')
        ]
        waveform_pair = WaveformPair()
        waveform_pair.tr_cache.update({
            f'{ev.evid}_{trace_id}':
                _build_trace(UTCDateTime('2020-01-01T00:00:00'))
            for ev in events
        })
        with patch(
            'requake.waveforms.waveform_pair.has_exhausted_failure'
        ) as failure_check:
            stream = waveform_pair._get_pair_stream(tuple(events))
        self.assertEqual(len(stream), 2)
        self.assertFalse(failure_check.called)
        self.assertEqual(waveform_pair.trace_cache_hits, 2)

    def test_failure_skip_via_covering_window(self):
        """Negative cache should skip via covering windows as well."""
        with tempfile.TemporaryDirectory() as tmpdir:
            config['catalog_waveform_disk_cache_enabled'] = True
            config['catalog_waveform_cache_failure_max_retries'] = 0
            config['catalog_waveform_cache_failure_backoff_s'] = 0
            # Invalidate cached failure limits
            storage_mod._FAILURE_LIMITS = None
            config['args'] = Namespace(outdir=tmpdir)

            start = UTCDateTime('2020-01-01T00:00:00')
            wide_end = start + 30
            register_waveform_failure(
                'ev1',
                'IV.ATFO..HHZ',
                start,
                wide_end,
                'no data',
            )

            # Exact window within the stored covering failure
            req_start = start + 5
            req_end = start + 10
            skip, reason = should_skip_waveform_download(
                'ev1',
                'IV.ATFO..HHZ',
                req_start,
                req_end,
            )
            self.assertTrue(skip)
            self.assertIn('retry limit reached', reason)


if __name__ == '__main__':
    unittest.main()
