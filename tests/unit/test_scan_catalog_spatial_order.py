# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Unit tests for the spatial ordering of the catalog scan.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""

import unittest

import numpy as np

from requake.catalog.catalog import RequakeCatalog, RequakeEvent
from requake.config import config
from requake.scan.scan_catalog_pairs import (
    build_valid_pair_indices,
    spatial_order_indices,
)

MISSING = object()


def _grid_catalog(nside=8, spacing_deg=0.02, scramble=True):
    """Return a catalog of events on a regular lat/lon grid."""
    rng = np.random.default_rng(0)
    events = [
        RequakeEvent(
            evid=f'{i:02d}{j:02d}',
            lat=14.0 + i * spacing_deg,
            lon=-61.0 + j * spacing_deg,
        )
        for i in range(nside) for j in range(nside)
    ]
    if scramble:
        order = rng.permutation(len(events))
        events = [events[idx] for idx in order]
    return RequakeCatalog(events)


def _mean_step(catalog, order):
    """Return the mean distance between consecutive events."""
    lats = np.array([catalog[idx].lat for idx in order])
    lons = np.array([catalog[idx].lon for idx in order])
    cos_lat = np.cos(np.radians(np.mean(lats)))
    return float(np.mean(np.hypot(np.diff(lats), np.diff(lons) * cos_lat)))


class TestSpatialOrder(unittest.TestCase):
    """Validate the Z-order catalog ordering."""

    def setUp(self):
        """Store and override config values used by the helpers."""
        self.config_keys = ('catalog_search_range',)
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

    def test_order_is_a_permutation_with_short_steps(self):
        """Spatial order must be a permutation with shorter steps."""
        catalog = _grid_catalog(nside=16, spacing_deg=0.02)
        order = spatial_order_indices(catalog)
        self.assertIsNotNone(order)
        self.assertEqual(sorted(order.tolist()), list(range(len(catalog))))
        original_step = _mean_step(catalog, range(len(catalog)))
        ordered_step = _mean_step(catalog, order)
        self.assertLess(ordered_step, original_step / 3)
        # Consecutive events stay within a few grid cells of each other.
        self.assertLess(ordered_step, 4 * 0.02)

    def test_pair_set_does_not_depend_on_order(self):
        """Reordering the catalog must not change the event pairs."""
        config['catalog_search_range'] = 5.0
        catalog = _grid_catalog(nside=5, spacing_deg=0.02)
        order = spatial_order_indices(catalog)
        reordered = RequakeCatalog([catalog[idx] for idx in order])

        def _pair_ids(cat):
            pairs = build_valid_pair_indices(cat)
            return {
                tuple(sorted((cat[i].evid, cat[j].evid)))
                for i, j in pairs
            }

        self.assertEqual(_pair_ids(catalog), _pair_ids(reordered))

    def test_neighbours_are_sorted_by_index(self):
        """Pairs must be generated in increasing neighbour order."""
        config['catalog_search_range'] = 5.0
        catalog = _grid_catalog(nside=5, spacing_deg=0.02)
        order = spatial_order_indices(catalog)
        reordered = RequakeCatalog([catalog[idx] for idx in order])
        pairs = build_valid_pair_indices(reordered)
        first = pairs[:, 0]
        same_group = first[1:] == first[:-1]
        steps = np.diff(pairs[:, 1])[same_group]
        self.assertTrue(steps.size > 0)
        self.assertTrue(np.all(steps > 0))

    def test_unusable_catalog_returns_none(self):
        """Ordering must be skipped when coordinates cannot be used."""
        self.assertIsNone(spatial_order_indices(_grid_catalog(nside=5)[:2]))
        degenerate = RequakeCatalog([
            RequakeEvent(evid='a', lat=14.0, lon=-61.0),
            RequakeEvent(evid='b', lat=14.0, lon=-61.0),
            RequakeEvent(evid='c', lat=14.0, lon=-61.0),
        ])
        self.assertIsNone(spatial_order_indices(degenerate))
        missing = RequakeCatalog([
            RequakeEvent(evid='a', lat=14.0, lon=-61.0),
            RequakeEvent(evid='b', lat=None, lon=-61.1),
            RequakeEvent(evid='c', lat=14.2, lon=-61.2),
        ])
        self.assertIsNone(spatial_order_indices(missing))


if __name__ == '__main__':
    unittest.main()
