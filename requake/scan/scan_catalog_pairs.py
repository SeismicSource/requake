# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Pair-index helpers for catalog-based repeater scans.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""
import math
import time
import logging
import numpy as np
from scipy.spatial import cKDTree
from ..config import config
from ..config.utils import format_duration, run_with_spinner
from ..database.pairs import read_event_key_rows, read_packed_pair_ids

logger = logging.getLogger('scan_catalog')
_EARTH_RADIUS_KM = 6371.0088
# Bits per axis of the Z-order grid used to order the catalog.
_ZORDER_BITS = 10


def _build_spatial_index(catalog):
    """Build and return KD-tree spatial index inputs."""
    range_km = config.catalog_search_range
    if range_km <= 0:
        return None, None, None
    lats = np.array([ev.lat for ev in catalog], dtype=float)
    lons = np.array([ev.lon for ev in catalog], dtype=float)
    lat_rad = np.radians(lats)
    lon_rad = np.radians(lons)
    cos_lat = np.cos(lat_rad)
    coords = np.column_stack(
        (
            cos_lat * np.cos(lon_rad),
            cos_lat * np.sin(lon_rad),
            np.sin(lat_rad),
        )
    )
    tree = cKDTree(coords)
    angular_dist = range_km / _EARTH_RADIUS_KM
    chord_dist = 2.0 * math.sin(angular_dist / 2.0)
    return coords, tree, chord_dist


def _interleave_bits(values, bits=_ZORDER_BITS):
    """Spread the low *bits* of each value into every other bit."""
    spread = np.zeros_like(values)
    for bit in range(bits):
        spread |= ((values >> bit) & 1) << (2 * bit)
    return spread


def spatial_order_indices(catalog):
    """
    Return catalog indices ordered along a Z-order (Morton) curve.

    Consecutive pairs then share their waveforms: the events near the
    one being processed stay in the per-worker in-memory cache, instead
    of being scattered over the whole catalog as they are in the
    origin-time order.

    :param catalog: a catalog of events
    :type catalog: RequakeCatalog
    :return: index array, or ``None`` when the catalog cannot be sorted
    :rtype: numpy.ndarray or None
    """
    nevents = len(catalog)
    if nevents < 3:
        return None
    lats = np.array([ev.lat for ev in catalog], dtype=float)
    lons = np.array([ev.lon for ev in catalog], dtype=float)
    if not (np.all(np.isfinite(lats)) and np.all(np.isfinite(lons))):
        return None
    # Scale longitudes by the mean latitude so that grid cells are
    # roughly square in kilometres.
    cos_lat = np.cos(np.radians(np.mean(lats)))
    x_km = lons * cos_lat
    x_span = float(np.ptp(x_km))
    y_span = float(np.ptp(lats))
    if x_span <= 0 or y_span <= 0:
        return None
    x = (x_km - x_km.min()) / x_span
    y = (lats - lats.min()) / y_span
    grid = 1 << _ZORDER_BITS
    ix = np.minimum((x * grid).astype(np.int64), grid - 1)
    iy = np.minimum((y * grid).astype(np.int64), grid - 1)
    keys = _interleave_bits(ix) | (_interleave_bits(iy) << 1)
    return np.argsort(keys, kind='stable')


def iter_pair_groups(catalog):
    """
    Yield the pairs sharing a first event.

    :param catalog: catalog events
    :return: pairs of (index of the first event, sorted second events)
    :rtype: iterator
    """
    nevents = len(catalog)
    coords, tree, chord_dist = _build_spatial_index(catalog)
    if coords is None:
        return
    logger.info(
        '[rq:pairs] Grouping valid pairs while building '
        'the spatial index...'
    )
    for idx in range(nevents):
        seconds = np.asarray(
            tree.query_ball_point(coords[idx], chord_dist),
            dtype=np.int32,
        )
        seconds = seconds[seconds > idx]
        # Processing neighbours in index order keeps the waveform cache
        # accesses monotonic, which greatly improves locality.
        seconds.sort()
        yield idx, seconds


def build_valid_pair_indices(catalog):
    """Build grouped event-pair indices using int32 storage."""
    nevents = len(catalog)
    counts = np.zeros(nevents, dtype=np.int32)
    grouped_seconds = []
    npairs = 0
    for idx, seconds in iter_pair_groups(catalog):
        grouped_seconds.append(seconds)
        counts[idx] = len(seconds)
        npairs += len(seconds)
    if npairs == 0:
        return np.empty((0, 2), dtype=np.int32)
    pair_idx = np.empty((npairs, 2), dtype=np.int32)
    offsets = np.empty(nevents + 1, dtype=np.int64)
    offsets[0] = 0
    np.cumsum(counts, out=offsets[1:])
    for idx, neighbors in enumerate(grouped_seconds):
        if counts[idx] == 0:
            continue
        start = offsets[idx]
        stop = offsets[idx + 1]
        pair_idx[start:stop, 0] = idx
        pair_idx[start:stop, 1] = neighbors
    return pair_idx


# Average number of pairs sharing their first event, filled in by
# log_pair_grouping_stats() for the checks that follow.
_AVG_GROUP_SIZE = {'pairs': 0.0}


def average_group_size():
    """Return the average number of pairs sharing their first event."""
    return _AVG_GROUP_SIZE['pairs']


def log_pair_grouping_stats(valid_pair_idx):
    """Log whether pairs are grouped by first event."""
    stats = getattr(valid_pair_idx, 'stats', None)
    if stats is not None:
        _log_compact_grouping_stats(stats())
        return
    npairs = len(valid_pair_idx)
    if npairs == 0:
        logger.info('[rq:pairs] Pair grouping: no pairs to verify')
        return
    first = valid_pair_idx[:, 0]
    if npairs == 1:
        logger.info(
            '[rq:pairs] Pair grouping: '
            'single pair, grouping is trivial'
        )
        return
    monotonic = bool(np.all(first[:-1] <= first[1:]))
    boundaries = np.flatnonzero(first[1:] != first[:-1]) + 1
    run_lengths = np.diff(np.concatenate(([0], boundaries, [npairs])))
    _AVG_GROUP_SIZE['pairs'] = float(run_lengths.mean())
    _AVG_GROUP_SIZE['pairs'] = float(run_lengths.mean())
    logger.info(
        f'[rq:pairs] Pair grouping: '
        f'monotonic_first={monotonic}, '
        f'first-event groups={len(run_lengths):n}, '
        f'avg consecutive pairs per first event='
        f'{run_lengths.mean():.1f}, '
        f'median consecutive pairs per first event='
        f'{np.median(run_lengths):.1f}, '
        f'max consecutive pairs per first event='
        f'{run_lengths.max():n}'
    )
    if not monotonic:
        logger.warning(
            '[rq:pairs] Pairs are not grouped by first event; '
            'waveform reuse may be degraded.'
        )


def _log_compact_grouping_stats(stats):
    """Log the grouping of a pair list read from its index."""
    if not stats.get('groups'):
        logger.info('[rq:pairs] Pair grouping: no pairs to verify')
        return
    _AVG_GROUP_SIZE['pairs'] = stats['mean']
    logger.info(
        f'[rq:pairs] Pair grouping: '
        f'monotonic_first=True, '
        f'first-event groups={stats["groups"]:n}, '
        f'avg consecutive pairs per first event={stats["mean"]:.1f}, '
        f'median consecutive pairs per first event={stats["median"]:.1f}, '
        f'max consecutive pairs per first event={stats["max"]:n}'
    )


def load_existing_pair_ids(catalog, scan_id):
    """Return packed pair IDs already present for a scan."""
    t_read_keys_start = time.monotonic()
    message = '[rq:pairs] Loading existing pair key IDs from db file...'
    logger.debug(message)
    existing_ids = run_with_spinner(
        message,
        lambda: _read_existing_pair_ids(catalog, scan_id),
    )
    read_keys_dt = time.monotonic() - t_read_keys_start
    logger.info(
        f'[rq:pairs] {len(existing_ids):n} unique pairs '
        f'loaded and packed in {format_duration(read_keys_dt)}'
    )
    return existing_ids


def _read_existing_pair_ids(catalog, scan_id):
    """Read and pack the pair IDs already stored for a scan."""
    event_key_rows = read_event_key_rows()
    # Map event string IDs to their position in the catalog.
    _evid_to_idx = {
        ev.evid: idx for idx, ev in enumerate(catalog)
    }
    # Map DB integer event IDs to catalog indices.
    # Only events present in the current catalog are included.
    _db_id_to_idx = {
        event_id: _evid_to_idx[evid]
        for event_id, evid in event_key_rows
        if evid in _evid_to_idx
    }
    nevents = len(catalog)
    return read_packed_pair_ids(scan_id, _db_id_to_idx, nevents)


# Pairs compared to the stored IDs at a time when resuming a scan.
_MASK_CHUNK_PAIRS = 4_000_000


def _pack_pair_ids(pair_indices, nevents_u64):
    """Pack index pairs into canonical ``uint64`` IDs."""
    return (
        pair_indices[:, 0].astype(np.uint64) * nevents_u64
        + pair_indices[:, 1].astype(np.uint64)
    )


def mask_existing_pair_indices(valid_pair_idx, existing_pair_ids, nevents):
    """
    Drop candidate pairs already present in storage.

    The candidate array is compacted in place and a view of its first
    rows is returned, so that masking a multi-billion-pair array does
    not need a second copy of it.  The membership test runs in chunks
    against a sorted array of existing IDs, because ``np.isin`` would
    allocate several copies of the candidate IDs.
    """
    npairs = len(valid_pair_idx)
    if not existing_pair_ids or npairs == 0:
        return valid_pair_idx, 0
    t_mask_start = time.monotonic()
    logger.info(
        '[rq:pairs] Masking already processed pairs '
        'before processing...'
    )
    nevents_u64 = np.uint64(nevents)
    existing_ids = np.fromiter(
        existing_pair_ids,
        dtype=np.uint64,
        count=len(existing_pair_ids),
    )
    existing_ids.sort()
    last_pos = len(existing_ids) - 1
    write = 0
    for start in range(0, npairs, _MASK_CHUNK_PAIRS):
        chunk = valid_pair_idx[start:start + _MASK_CHUNK_PAIRS]
        ids = _pack_pair_ids(chunk, nevents_u64)
        pos = np.searchsorted(existing_ids, ids)
        np.minimum(pos, last_pos, out=pos)
        kept = chunk[existing_ids[pos] != ids]
        n_kept = len(kept)
        if n_kept:
            valid_pair_idx[write:write + n_kept] = kept
            write += n_kept
    skipped = npairs - write
    filtered = valid_pair_idx[:write]
    mask_dt = time.monotonic() - t_mask_start
    logger.info(
        '[rq:pairs] Existing-pair masking completed in '
        f'{format_duration(mask_dt)}'
    )
    return filtered, skipped
