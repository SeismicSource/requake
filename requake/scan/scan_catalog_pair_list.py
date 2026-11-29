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
import os
import shutil
import time
from pathlib import Path

import numpy as np

from ..config import config
from ..config.utils import log_once

logger = logging.getLogger(__name__.rsplit('.', maxsplit=1)[-1])

PAIR_LIST_VERSION = 1
PAIR_LIST_DTYPE = '<i4'
PAIR_LIST_NCOLS = 2
PAIR_LIST_ITEMSIZE = np.dtype(PAIR_LIST_DTYPE).itemsize
DATA_NAME = 'pairs.i32'
META_NAME = 'pairs.json'
CURSOR_NAME = 'cursor.txt'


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


class PairListWriter:
    """Write the pairs of a catalog scan to a flat file."""

    def __init__(
        self, scan_id, catalog_id=None, params_hash=None, nevents=None,
    ):
        """
        Open the data file of a scan pair list.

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
        directory = pair_list_dir(self.scan_id)
        directory.mkdir(parents=True, exist_ok=True)
        self.data_path = directory / DATA_NAME
        self.tmp_path = directory / f'{DATA_NAME}.tmp'
        self._fh = open(self.tmp_path, 'wb')

    def write_block(self, block):
        """
        Append a block of pair indices.

        :param block: array of shape (n, 2), with the two event indices
        :type block: numpy.ndarray
        """
        count = len(block)
        if count == 0:
            return
        self._fh.write(
            np.ascontiguousarray(block, dtype=PAIR_LIST_DTYPE).tobytes()
        )
        self.npairs += count

    def write_group(self, first, seconds):
        """
        Append the pairs sharing a first event.

        :param first: index of the first event
        :type first: int
        :param seconds: indices of the second events
        :type seconds: numpy.ndarray
        """
        count = len(seconds)
        if count == 0:
            return
        block = np.empty((count, PAIR_LIST_NCOLS), dtype=PAIR_LIST_DTYPE)
        block[:, 0] = first
        block[:, 1] = seconds
        self.write_block(block)

    def abort(self):
        """Discard the partial data file."""
        if not self._fh.closed:
            self._fh.close()
        try:
            self.tmp_path.unlink()
        except OSError:
            pass
        self.npairs = -1

    def finish(self):
        """
        Publish the data file and write the metadata and the cursor.

        :return: metadata of the pair list
        :rtype: dict
        """
        self._fh.flush()
        os.fsync(self._fh.fileno())
        self._fh.close()
        os.replace(self.tmp_path, self.data_path)
        meta = {
            'version': PAIR_LIST_VERSION,
            'dtype': PAIR_LIST_DTYPE,
            'ncols': PAIR_LIST_NCOLS,
            'npairs': self.npairs,
            'nevents': self.nevents,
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
    Open the pair list of a scan as a read-only array.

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


def _meta_matches(meta, catalog_id, params_hash, nevents):
    """Return True when the metadata describes the same pair list."""
    if meta.get('version') != PAIR_LIST_VERSION:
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
        size = _data_path(scan_id).stat().st_size
    except (KeyError, TypeError, ValueError, OSError):
        return None, None
    if size != npairs * PAIR_LIST_NCOLS * PAIR_LIST_ITEMSIZE:
        logger.warning(
            f'[rq:pairs] The pair list of scan {scan_id} is truncated; '
            'it will be rebuilt'
        )
        return None, None
    return meta, open_pair_list(scan_id, npairs)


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
