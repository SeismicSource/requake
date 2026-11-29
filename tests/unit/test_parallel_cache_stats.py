# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Unit tests for the parallel cache-stats aggregation.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""

import unittest

from requake.scan.scan_catalog_workers import _ParallelCacheStatsCollector


class TestParallelCacheStats(unittest.TestCase):
    """Validate cache-stats aggregation across worker pools."""

    def test_sizes_follow_current_pool(self):
        """Counters span all pools, cache sizes only the live workers."""
        collector = _ParallelCacheStatsCollector()
        collector.update_from_result(
            {
                'worker_pid': 11,
                'worker_cache_stats': {
                    'trace_cache_hits': 10,
                    'trace_cache_size': 4,
                    'max_trace_cache_size': 100,
                },
            }
        )
        collector.start_pool()
        collector.update_from_result(
            {
                'worker_pid': 33,
                'worker_cache_stats': {
                    'trace_cache_hits': 5,
                    'trace_cache_size': 7,
                    'max_trace_cache_size': 100,
                },
            }
        )
        stats = collector.get_cache_stats()
        self.assertEqual(stats['trace_cache_hits'], 15)
        self.assertEqual(stats['trace_cache_size'], 7)
        self.assertEqual(stats['max_trace_cache_size'], 100)

    def test_worker_memory_is_reported_for_live_workers(self):
        """Worker memory should describe the pool that is running."""
        collector = _ParallelCacheStatsCollector()
        collector.start_pool()
        collector.update_from_result(
            {
                'worker_pid': 11,
                'rss_mb': 1024,
                'worker_cache_stats': {'trace_cache_hits': 1},
            }
        )
        collector.update_from_result(
            {
                'worker_pid': 12,
                'rss_mb': 3072,
                'worker_cache_stats': {'trace_cache_hits': 1},
            }
        )
        stats = collector.get_cache_stats()
        self.assertEqual(stats['worker_rss_max_mb'], 3072)
        self.assertEqual(stats['worker_rss_total_gb'], 4.0)


if __name__ == '__main__':
    unittest.main()
