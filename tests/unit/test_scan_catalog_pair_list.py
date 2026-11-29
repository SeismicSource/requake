# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Unit tests for the stored event-pair list of a catalog scan.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""

import json
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

import numpy as np

from requake.config import config
from requake.scan import scan_catalog_pair_list as pair_list


def _groups():
    """Return two groups of pairs, as the builder yields them."""
    return [
        (0, np.array([1, 2], dtype=np.int32)),
        (1, np.array([2], dtype=np.int32)),
        (2, np.array([], dtype=np.int32)),
    ]


EXPECTED = [[0, 1], [0, 2], [1, 2]]


class TestPairListStorage(unittest.TestCase):
    """Write, reload and validate the pair list of a scan."""

    def setUp(self):
        """Point the output directory to a temporary one."""
        self.tmpdir = tempfile.TemporaryDirectory()
        self.previous_args = config.get('args', None)
        config['args'] = Namespace(outdir=self.tmpdir.name)
        self.addCleanup(self.tmpdir.cleanup)
        self.addCleanup(self._restore_args)

    def _restore_args(self):
        """Put back the configuration the other tests expect."""
        config['args'] = self.previous_args

    def test_build_and_reload(self):
        """A stored pair list must come back as it was written."""
        meta = pair_list.build_pair_list(
            [None, None, None], 1, catalog_id=7,
            params_hash='abc', groups=_groups(),
        )
        self.assertEqual(meta['npairs'], 3)
        self.assertTrue(pair_list.has_pair_list(1))
        loaded_meta, pair_idx = pair_list.load_pair_list(
            1, catalog_id=7, params_hash='abc', nevents=3,
        )
        self.assertEqual(loaded_meta['npairs'], 3)
        np.testing.assert_array_equal(pair_idx, EXPECTED)
        self.assertEqual(pair_list.read_cursor(1), 0)

    def test_pair_order_is_preserved(self):
        """The pairs must keep the order they were built in."""
        pair_list.build_pair_list(
            [None] * 3, 2, catalog_id=7, params_hash='abc', groups=_groups(),
        )
        _, pair_idx = pair_list.load_pair_list(2, params_hash='abc')
        self.assertEqual([list(row) for row in pair_idx], EXPECTED)

    def test_reuse_requires_the_same_parameters(self):
        """A pair list built for other parameters must not be reused."""
        pair_list.build_pair_list(
            [None] * 3, 3, catalog_id=7, params_hash='abc', groups=_groups(),
        )
        meta, pair_idx = pair_list.load_pair_list(3, params_hash='other')
        self.assertIsNone(meta)
        self.assertIsNone(pair_idx)
        meta, pair_idx = pair_list.load_pair_list(3, catalog_id=8)
        self.assertIsNone(meta)
        self.assertIsNone(pair_idx)
        meta, pair_idx = pair_list.load_pair_list(3, nevents=4)
        self.assertIsNone(meta)
        self.assertIsNone(pair_idx)

    def test_reuse_requires_the_same_catalog_order(self):
        """A list built along a spatial curve must not serve a linear run."""
        config['catalog_scan_spatial_order'] = True
        pair_list.build_pair_list(
            [None] * 3, 9, catalog_id=7, params_hash='abc', groups=_groups(),
        )
        config['catalog_scan_spatial_order'] = False
        meta, _ = pair_list.load_pair_list(9, params_hash='abc')
        self.assertIsNone(meta)

    def test_truncated_list_is_rejected(self):
        """A pair list whose data file is short must be rebuilt."""
        pair_list.build_pair_list(
            [None] * 3, 4, catalog_id=7, params_hash='abc', groups=_groups(),
        )
        data_path = pair_list._data_path(4)
        with open(data_path, 'r+b') as fh:
            fh.truncate(8)
        meta, _ = pair_list.load_pair_list(4, params_hash='abc')
        self.assertIsNone(meta)

    def test_write_pair_list_from_an_array(self):
        """An in-memory list must survive a round trip through the file."""
        pair_idx = np.array(EXPECTED, dtype='<i4')
        pair_list.write_pair_list(
            pair_idx, 5, catalog_id=7, params_hash='abc', nevents=3,
        )
        _, loaded = pair_list.load_pair_list(5, params_hash='abc')
        np.testing.assert_array_equal(loaded, pair_idx)

    def test_metadata_is_json(self):
        """The sidecar must be valid JSON with the documented keys."""
        pair_list.build_pair_list(
            [None] * 3, 6, catalog_id=7, params_hash='abc', groups=_groups(),
        )
        meta = json.loads(pair_list._meta_path(6).read_text())
        self.assertEqual(
            sorted(meta),
            ['catalog_id', 'created_at', 'dtype', 'ncols', 'nevents',
             'npairs', 'params_hash', 'spatial_order', 'version'],
        )

    def test_cursor_round_trip(self):
        """The cursor must store and return the pair count."""
        pair_list.build_pair_list(
            [None] * 3, 7, catalog_id=7, params_hash='abc', groups=_groups(),
        )
        pair_list.write_cursor(7, 2)
        self.assertEqual(pair_list.read_cursor(7), 2)
        self.assertEqual(
            pair_list._cursor_path(7).read_text().strip(), '2')

    def test_cursor_of_a_missing_file_is_zero(self):
        """An absent or unreadable cursor means nothing was done."""
        self.assertEqual(pair_list.read_cursor(99), 0)

    def test_remove_pair_list(self):
        """Removing the list must delete the directory."""
        pair_list.build_pair_list(
            [None] * 3, 8, catalog_id=7, params_hash='abc', groups=_groups(),
        )
        pair_list.remove_pair_list(8)
        self.assertFalse(pair_list.has_pair_list(8))
        self.assertFalse(Path(pair_list.pair_list_dir(8)).exists())

    def test_no_output_directory_disables_the_list(self):
        """Without an output directory nothing is stored."""
        config['args'] = Namespace(outdir=None)
        self.assertIsNone(pair_list.pair_list_dir(1))
        self.assertEqual(pair_list.read_cursor(1), 0)
        pair_list.write_cursor(1, 10)
        meta, pair_idx = pair_list.load_pair_list(1)
        self.assertIsNone(meta)
        self.assertIsNone(pair_idx)


if __name__ == '__main__':
    unittest.main()
