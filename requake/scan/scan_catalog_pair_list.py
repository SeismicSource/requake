# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Storage of the event-pair list of a catalog scan.

A scan of a large catalog holds billions of pairs, which take tens of
gigabytes in memory and minutes to build.  The list is written to a
flat file in the output directory so that a restart reuses it, and the
position reached is kept next to it, so that a restart resumes at the
pair it stopped at.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""
import json
import logging
import mmap
import os
import shutil
import time
from pathlib import Path

import numpy as np

from ..config import config
from ..config.utils import log_once

logger = logging.getLogger(__name__.rsplit('.', maxsplit=1)[-1])

PAIR_LIST_VERSION = 2
# Version 1 stored one (first, second) row of two int32 per pair; version
# 2 stores the second indices of a group as deltas in one byte each, and
# keeps the groups in an index, which is eight times smaller and can
# still be read from any pair.
PAIR_LIST_LEGACY_VERSION = 1
PAIR_LIST_DTYPE = '<i4'
PAIR_LIST_NCOLS = 2
PAIR_LIST_ITEMSIZE = np.dtype(PAIR_LIST_DTYPE).itemsize
DATA_NAME = 'pairs.i32'
COMPACT_DATA_NAME = 'pairs.varint'
COMPACT_INDEX_NAME = 'pairs.index'
META_NAME = 'pairs.json'
CURSOR_NAME = 'cursor.txt'
# A delta at or above this value is written apart instead of in its byte.
ESCAPE = 255
INDEX_DTYPE = np.dtype([
    ('first', '<i4'), ('pair_start', '<i8'), ('byte_offset', '<i8'),
])


def _outdir():
    """Return the output directory, or ``None`` when it is not set."""
    args = getattr(config, 'args', None)
    outdir = getattr(args, 'outdir', None)
    return Path(outdir) if outdir is not None else None


def pair_list_dir(scan_id):
    """
    Return the directory holding the pair list of a scan.

    :param scan_id: scan the pair list belongs to
    :type scan_id: int
    :return: directory, or ``None`` when there is no output directory
    :rtype: Path or None
    """
    directory = _outdir()
    return None if directory is None else (
        directory / f'scan_{int(scan_id)}_pairs'
    )


def _data_path(scan_id):
    """Return the path of the pair data file."""
    directory = pair_list_dir(scan_id)
    return None if directory is None else directory / DATA_NAME


def _compact_data_path(scan_id):
    """Return the path of the compact pair data file."""
    directory = pair_list_dir(scan_id)
    return None if directory is None else directory / COMPACT_DATA_NAME


def _compact_index_path(scan_id):
    """Return the path of the compact pair index file."""
    directory = pair_list_dir(scan_id)
    return None if directory is None else directory / COMPACT_INDEX_NAME


def _meta_path(scan_id):
    """Return the path of the pair list metadata file."""
    directory = pair_list_dir(scan_id)
    return None if directory is None else directory / META_NAME


def _cursor_path(scan_id):
    """Return the path of the resume cursor file."""
    directory = pair_list_dir(scan_id)
    return None if directory is None else directory / CURSOR_NAME


def _spatial_order():
    """Return whether the catalog is visited along a spatial curve."""
    return bool(config.get('catalog_scan_spatial_order', True))


def _write_atomic(path, text):
    """Write a small file so that a reader never sees it half written."""
    tmp_path = path.with_name(f'{path.name}.tmp')
    tmp_path.write_text(text, encoding='utf-8')
    os.replace(tmp_path, path)


def _encode_varint(value):
    """Encode a non-negative integer as a variable-length byte string."""
    value = int(value)
    if value < 0:
        raise ValueError(f'Cannot encode a negative number: {value}')
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _decode_varint(buffer, position):
    """Decode a variable-length integer, returning it and the new position."""
    value = 0
    shift = 0
    while True:
        byte = buffer[position]
        position += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, position
        shift += 7


def _encode_group(first, seconds):
    """
    Encode the second indices of one group as deltas.

    The first index is not stored: it is the key of the group in the
    index file, and every second index is recorded as the distance from
    the previous one, which is a small number when the events of a
    neighbourhood are close along the spatial curve.

    :param first: index of the first event of the group
    :type first: int
    :param seconds: sorted indices of the second events
    :type seconds: numpy.ndarray
    :rtype: bytes
    """
    seconds = np.asarray(seconds, dtype=np.int64)
    count = len(seconds)
    deltas = np.empty(count, dtype=np.int64)
    deltas[0] = int(seconds[0]) - int(first)
    np.subtract(seconds[1:], seconds[:-1], out=deltas[1:])
    if deltas.min() < 1:
        raise ValueError(
            f'Second events of group {first} are not increasing: '
            f'{seconds[:8].tolist()}'
        )
    clipped = np.minimum(deltas, ESCAPE - 1).astype(np.uint8)
    escapes = np.flatnonzero(deltas >= ESCAPE)
    record = bytearray(_encode_varint(count))
    record += clipped.tobytes()
    record += _encode_varint(len(escapes))
    for position in escapes:
        record += _encode_varint(position)
        record += _encode_varint(deltas[position])
    return bytes(record)


def _decode_group(buffer, position):
    """Decode one group, returning its deltas and the new position."""
    count, position = _decode_varint(buffer, position)
    clipped = np.frombuffer(
        buffer, dtype=np.uint8, count=count, offset=position)
    position += count
    escapes, position = _decode_varint(buffer, position)
    deltas = clipped.astype(np.int64)
    for _index in range(escapes):
        at, position = _decode_varint(buffer, position)
        value, position = _decode_varint(buffer, position)
        deltas[at] = value
    return deltas, position


class PairListWriter:
    """Write the pairs of a catalog scan to disk, group by group."""

    def __init__(
        self, scan_id, catalog_id=None, params_hash=None, nevents=None,
    ):
        """
        Open the files of a scan pair list.

        :param scan_id: scan the pair list belongs to
        :param catalog_id: id of the catalog the pairs were built from
        :param params_hash: digest of the scan parameters
        :param nevents: number of events in the catalog
        """
        self.scan_id = int(scan_id)
        self.catalog_id = catalog_id
        self.params_hash = params_hash
        self.nevents = nevents
        self.npairs = 0
        self.ngroups = 0
        directory = pair_list_dir(self.scan_id)
        directory.mkdir(parents=True, exist_ok=True)
        self.data_path = _compact_data_path(self.scan_id)
        self.index_path = _compact_index_path(self.scan_id)
        self.tmp_data = self.data_path.with_name(
            f'{self.data_path.name}.tmp')
        self.tmp_index = self.index_path.with_name(
            f'{self.index_path.name}.tmp')
        self._fh = open(self.tmp_data, 'wb')
        self._index = []
        self._offset = 0
        self._pending_first = None
        self._pending_seconds = []

    def write_block(self, block):
        """
        Append a block of pair indices, which may span several groups.

        :param block: array of shape (n, 2), with the two event indices
        :type block: numpy.ndarray
        """
        block = np.asarray(block, dtype=PAIR_LIST_DTYPE)
        if len(block) == 0:
            return
        firsts = block[:, 0]
        edges = np.flatnonzero(np.diff(firsts)) + 1
        bounds = np.concatenate(([0], edges, [len(firsts)]))
        for start, stop in zip(bounds[:-1], bounds[1:]):
            self.write_group(int(firsts[start]), block[start:stop, 1])

    def write_group(self, first, seconds):
        """
        Append the pairs sharing a first event.

        :param first: index of the first event
        :type first: int
        :param seconds: indices of the second events
        :type seconds: numpy.ndarray
        """
        if len(seconds) == 0:
            return
        first = int(first)
        if self._pending_first is not None and first != self._pending_first:
            self._flush_group()
        if (
            self._pending_first is not None
            and first < self._pending_first
        ):
            raise ValueError(
                f'Groups are not in increasing order: {first} after '
                f'{self._pending_first}'
            )
        self._pending_first = first
        self._pending_seconds.append(np.asarray(seconds, dtype=np.int32))

    def _flush_group(self):
        """Encode the buffered group and append it to the data file."""
        if self._pending_first is None:
            return
        seconds = np.concatenate(self._pending_seconds)
        record = _encode_group(self._pending_first, seconds)
        self._fh.write(record)
        self._index.append((self._pending_first, self.npairs, self._offset))
        self._offset += len(record)
        self.npairs += len(seconds)
        self.ngroups += 1
        self._pending_first = None
        self._pending_seconds = []

    def abort(self):
        """Discard the partial files."""
        if not self._fh.closed:
            self._fh.close()
        for path in (self.tmp_data, self.tmp_index):
            try:
                path.unlink()
            except OSError:
                pass
        self.npairs = -1

    def _write_index(self):
        """Write the index of the groups."""
        index = np.array(self._index, dtype=INDEX_DTYPE)
        index.tofile(self.tmp_index)

    def finish(self):
        """
        Publish the files and write the metadata and the cursor.

        :return: metadata of the pair list
        :rtype: dict
        """
        self._flush_group()
        self._fh.flush()
        os.fsync(self._fh.fileno())
        self._fh.close()
        self._write_index()
        os.replace(self.tmp_data, self.data_path)
        os.replace(self.tmp_index, self.index_path)
        meta = {
            'version': PAIR_LIST_VERSION,
            'dtype': PAIR_LIST_DTYPE,
            'ncols': PAIR_LIST_NCOLS,
            'npairs': self.npairs,
            'nevents': self.nevents,
            'ngroups': self.ngroups,
            'data_size': self.data_path.stat().st_size,
            'index_size': self.index_path.stat().st_size,
            'catalog_id': self.catalog_id,
            'params_hash': self.params_hash,
            'spatial_order': _spatial_order(),
            'created_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
        }
        _write_atomic(
            _meta_path(self.scan_id),
            json.dumps(meta, indent=2, sort_keys=True) + '\n',
        )
        write_cursor(self.scan_id, 0)
        return meta


class PairListReader:
    """Read a compact pair list, from any pair onwards."""

    def __init__(self, scan_id, npairs):
        """
        Open the files of a compact pair list.

        :param scan_id: scan the pair list belongs to
        :type scan_id: int
        :param npairs: number of pairs stored in the file
        :type npairs: int
        """
        self.scan_id = int(scan_id)
        self.npairs = int(npairs)
        self._index = np.memmap(
            _compact_index_path(self.scan_id), dtype=INDEX_DTYPE, mode='r',
        )
        self._fh = open(_compact_data_path(self.scan_id), 'rb')
        self._buffer = mmap.mmap(self._fh.fileno(), 0, access=mmap.ACCESS_READ)

    def close(self):
        """Release the files of the list."""
        if self._buffer is not None:
            self._buffer.close()
            self._buffer = None
        if self._fh is not None:
            self._fh.close()
            self._fh = None

    def __len__(self):
        """Return the number of pairs of the list."""
        return self.npairs

    def __getitem__(self, key):
        """Return one pair, or a block of pairs, by position."""
        if isinstance(key, slice):
            if key.step not in (None, 1):
                raise ValueError('Pair lists only support unit steps')
            start = 0 if key.start is None else int(key.start)
            stop = self.npairs if key.stop is None else int(key.stop)
            start = max(start, 0)
            stop = min(stop, self.npairs)
            if stop <= start:
                return np.empty((0, PAIR_LIST_NCOLS), dtype=PAIR_LIST_DTYPE)
            return self._decode(start, stop)
        position = int(key)
        if position < 0:
            position += self.npairs
        if not 0 <= position < self.npairs:
            raise IndexError(f'Pair {position} is out of range')
        return self._decode(position, position + 1)[0]

    def _group_of(self, position):
        """Return the group holding a pair."""
        starts = self._index['pair_start']
        return max(int(np.searchsorted(starts, position, side='right')) - 1, 0)

    def _decode(self, start, stop):
        """Decode the pairs between two positions."""
        out = np.empty((stop - start, PAIR_LIST_NCOLS), dtype=PAIR_LIST_DTYPE)
        group = self._group_of(start)
        offset = int(self._index['byte_offset'][group])
        filled = 0
        while filled < stop - start:
            if group >= len(self._index):
                raise IndexError(
                    f'Pair list of scan {self.scan_id} ends before pair '
                    f'{stop}'
                )
            first = int(self._index['first'][group])
            group_start = int(self._index['pair_start'][group])
            deltas, offset = _decode_group(self._buffer, offset)
            seconds = first + np.cumsum(deltas)
            low = max(start, group_start) - group_start
            high = min(stop, group_start + len(seconds)) - group_start
            if high > low:
                out[filled:filled + high - low, 0] = first
                out[filled:filled + high - low, 1] = seconds[low:high]
                filled += high - low
            group += 1
        return out

    def stats(self):
        """
        Return the shape of the groups, from the index alone.

        :rtype: dict
        """
        counts = np.diff(
            np.append(self._index['pair_start'], self.npairs))
        if len(counts) == 0:
            return {'groups': 0}
        return {
            'groups': len(counts),
            'mean': float(counts.mean()),
            'median': float(np.median(counts)),
            'max': int(counts.max()),
        }

    def to_array(self):
        """Return the whole list as an array; meant for small lists."""
        return self._decode(0, self.npairs)


def read_meta(scan_id):
    """
    Return the stored metadata of a pair list, or ``None``.

    :param scan_id: scan the pair list belongs to
    :type scan_id: int
    :rtype: dict or None
    """
    path = _meta_path(scan_id)
    if path is None:
        return None
    try:
        meta = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return meta if isinstance(meta, dict) else None


def open_pair_list(scan_id, npairs):
    """
    Open a pair list stored in the legacy format as a read-only array.

    :param scan_id: scan the pair list belongs to
    :type scan_id: int
    :param npairs: number of pairs stored in the file
    :type npairs: int
    :rtype: numpy.ndarray
    """
    if npairs <= 0:
        return np.empty((0, PAIR_LIST_NCOLS), dtype=PAIR_LIST_DTYPE)
    return np.memmap(
        _data_path(scan_id),
        dtype=PAIR_LIST_DTYPE,
        mode='r',
        shape=(npairs, PAIR_LIST_NCOLS),
    )


def open_compact_pair_list(scan_id, npairs):
    """
    Open a pair list stored in the compact format.

    :param scan_id: scan the pair list belongs to
    :type scan_id: int
    :param npairs: number of pairs stored in the list
    :type npairs: int
    :rtype: PairListReader
    """
    if npairs <= 0:
        return np.empty((0, PAIR_LIST_NCOLS), dtype=PAIR_LIST_DTYPE)
    return PairListReader(scan_id, npairs)


def _meta_matches(meta, catalog_id, params_hash, nevents):
    """Return True when the metadata describes the same pair list."""
    if meta.get('version') not in (
        PAIR_LIST_LEGACY_VERSION, PAIR_LIST_VERSION
    ):
        return False
    if meta.get('dtype') != PAIR_LIST_DTYPE:
        return False
    if meta.get('ncols') != PAIR_LIST_NCOLS:
        return False
    if meta.get('spatial_order') != _spatial_order():
        return False
    return not any(
        expected is not None and meta.get(key) != expected
        for key, expected in (
            ('nevents', nevents),
            ('catalog_id', catalog_id),
            ('params_hash', params_hash),
        )
    )


def load_pair_list(scan_id, catalog_id=None, params_hash=None, nevents=None):
    """
    Open the pair list of a scan when it can be reused.

    The list is reusable when it was built for the same catalog, the same
    parameters and the same number of events, and when its data file still
    holds the expected number of pairs.

    :param scan_id: scan the pair list belongs to
    :param catalog_id: id of the catalog the pairs were built from
    :param params_hash: digest of the scan parameters
    :param nevents: number of events in the catalog
    :return: pair list metadata and pairs, or ``(None, None)``
    :rtype: tuple
    """
    meta = read_meta(scan_id)
    if meta is None or not _meta_matches(
        meta, catalog_id, params_hash, nevents
    ):
        return None, None
    try:
        npairs = int(meta['npairs'])
        if meta['version'] == PAIR_LIST_LEGACY_VERSION:
            size = _data_path(scan_id).stat().st_size
            expected = npairs * PAIR_LIST_NCOLS * PAIR_LIST_ITEMSIZE
        else:
            size = _compact_data_path(scan_id).stat().st_size
            expected = int(meta['data_size'])
            if _compact_index_path(scan_id).stat().st_size != int(
                meta['index_size']
            ):
                raise ValueError('index file is truncated')
    except (KeyError, TypeError, ValueError, OSError):
        logger.warning(
            f'[rq:pairs] The pair list of scan {scan_id} is unusable; '
            'it will be rebuilt'
        )
        return None, None
    if size != expected:
        logger.warning(
            f'[rq:pairs] The pair list of scan {scan_id} is truncated; '
            'it will be rebuilt'
        )
        return None, None
    if meta['version'] == PAIR_LIST_LEGACY_VERSION:
        return meta, open_pair_list(scan_id, npairs)
    return meta, open_compact_pair_list(scan_id, npairs)


def build_pair_list(
    catalog, scan_id, catalog_id=None, params_hash=None, groups=None,
):
    """
    Build the pair list of a catalog and store it on disk.

    :param catalog: catalog events
    :param scan_id: scan the pair list belongs to
    :param catalog_id: id of the catalog the pairs are built from
    :param params_hash: digest of the scan parameters
    :param groups: iterable of ``(first, seconds)``; built from the
        catalog when not given
    :return: metadata of the pair list
    :rtype: dict
    """
    if groups is None:
        from .scan_catalog_pairs import iter_pair_groups
        groups = iter_pair_groups(catalog)
    writer = PairListWriter(
        scan_id,
        catalog_id=catalog_id,
        params_hash=params_hash,
        nevents=len(catalog),
    )
    try:
        for first, seconds in groups:
            writer.write_group(first, seconds)
    except BaseException:
        writer.abort()
        raise
    return writer.finish()


def write_pair_list(
    pair_idx, scan_id, catalog_id=None, params_hash=None, nevents=None,
    block_size=4_000_000,
):
    """
    Store an in-memory pair list on disk.

    :param pair_idx: array of shape (npairs, 2)
    :param scan_id: scan the pair list belongs to
    :param catalog_id: id of the catalog the pairs were built from
    :param params_hash: digest of the scan parameters
    :param nevents: number of events in the catalog
    :param block_size: pairs written per block
    :return: metadata of the pair list
    :rtype: dict
    """
    pair_idx = np.asarray(pair_idx, dtype=PAIR_LIST_DTYPE)
    writer = PairListWriter(
        scan_id,
        catalog_id=catalog_id,
        params_hash=params_hash,
        nevents=nevents,
    )
    try:
        for start in range(0, len(pair_idx), block_size):
            writer.write_block(pair_idx[start:start + block_size])
    except BaseException:
        writer.abort()
        raise
    return writer.finish()


def read_cursor(scan_id):
    """
    Return the number of pairs already processed.

    :param scan_id: scan the pair list belongs to
    :type scan_id: int
    :rtype: int
    """
    path = _cursor_path(scan_id)
    if path is None:
        return 0
    try:
        value = int(path.read_text(encoding='utf-8').strip())
    except (OSError, ValueError):
        return 0
    return max(value, 0)


def write_cursor(scan_id, value):
    """
    Store the number of pairs already processed.

    :param scan_id: scan the pair list belongs to
    :type scan_id: int
    :param value: number of pairs whose results are stored
    :type value: int
    """
    path = _cursor_path(scan_id)
    if path is None:
        return
    try:
        _write_atomic(path, f'{int(value)}\n')
    except OSError as err:
        log_once(
            logger, 'warning',
            f'[rq:pairs] Cannot store the pair cursor: {err}',
        )


def pair_list_size(meta):
    """
    Return the bytes a stored pair list takes, without reading it.

    :param meta: metadata of the pair list
    :type meta: dict
    :rtype: int
    """
    if not isinstance(meta, dict):
        return 0
    try:
        if meta.get('version') == PAIR_LIST_LEGACY_VERSION:
            return int(meta['npairs']) * PAIR_LIST_NCOLS * PAIR_LIST_ITEMSIZE
        return int(meta['data_size']) + int(meta['index_size'])
    except (KeyError, TypeError, ValueError):
        return 0


def has_pair_list(scan_id):
    """
    Return True when a scan has a pair list on disk.

    :param scan_id: scan the pair list belongs to
    :type scan_id: int
    :rtype: bool
    """
    path = _meta_path(scan_id)
    return path is not None and path.exists()


def remove_pair_list(scan_id):
    """
    Delete the pair list files of a scan.

    :param scan_id: scan the pair list belongs to
    :type scan_id: int
    """
    directory = pair_list_dir(scan_id)
    if directory is None:
        return
    shutil.rmtree(directory, ignore_errors=True)
