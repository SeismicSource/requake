# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Storage of the per-pair results of a catalog scan.

Writing one row per pair into the SQLite database costs far more than
computing the pair: on a network filesystem an ``INSERT OR REPLACE``
into a table of billions of rows updates a few random pages, and the
scan is single-threaded on the writer.  The results of a scan are
therefore appended to a flat file, which is sequential, and loaded into
the database in batches.

Each batch is framed with a header and a CRC, so that a truncated tail
is recognized and discarded instead of being loaded as garbage.  The
file is only ever appended to: a restart keeps what a previous run
wrote.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""
import json
import logging
import os
import struct
import time
import zlib
from pathlib import Path

from ..config.utils import format_duration
from ..database.pairs import PairRecord, write_pair_records
from .scan_catalog_pair_list import _write_atomic, pair_list_dir

logger = logging.getLogger(__name__.rsplit('.', maxsplit=1)[-1])

RESULTS_VERSION = 1
RESULTS_NAME = 'results.bin'
RESULTS_META_NAME = 'results.json'
# status, trace_id index, first event, second event, lag, cc, sampling rate
RECORD = struct.Struct('<BBiiiff')
CHUNK_HEADER = struct.Struct('<II')
CHUNK_CRC = struct.Struct('<I')
CHUNK_MAGIC = 0x52515253
# Rows written before a batch is flushed to the file.  Each row is about
# two dozen bytes, so a batch is a few hundred kilobytes.
RESULTS_FLUSH_ROWS = 20_000
# Batches loaded into the database per import chunk.
IMPORT_BATCH_ROWS = 50_000
# Pairs-to-length samples kept in the metadata: the position stored with
# the results file has to be recoverable if the file loses its tail.
CURSOR_SAMPLES = 40
# Rows a results file holds before it is closed and handed to the
# importer.  At 22 bytes per row this is about 440 MB.
RESULTS_ROTATE_ROWS = 20_000_000
ROTATED_NAME = 'results-{:06d}.bin'
ROTATED_GLOB = 'results-*.bin'

STATUS_OK = 0
STATUS_NO_WAVEFORM = 1
STATUS_ERROR = 2
# The load of the results is tagged apart from the bookkeeping of the
# results file.
IMPORTER_TAG = '[rq:importer]'
IMPORT_PROGRESS_ROWS = 5_000_000


def _results_path(scan_id):
    """Return the path of the results file of a scan."""
    directory = pair_list_dir(scan_id)
    return None if directory is None else directory / RESULTS_NAME


def rotated_path(scan_id, sequence):
    """Return the path of one closed results file of a scan."""
    directory = pair_list_dir(scan_id)
    if directory is None:
        return None
    return directory / ROTATED_NAME.format(int(sequence))


def pending_files(scan_id):
    """
    Return the closed results files waiting to be imported.

    :param scan_id: scan whose results are looked for
    :type scan_id: int
    :rtype: list of Path
    """
    directory = pair_list_dir(scan_id)
    if directory is None or not directory.exists():
        return []
    return sorted(directory.glob(ROTATED_GLOB))


def _results_meta_path(scan_id):
    """Return the path of the results metadata file of a scan."""
    directory = pair_list_dir(scan_id)
    return None if directory is None else directory / RESULTS_META_NAME


def _trace_ids():
    """Return the ordered trace ids a scan stores results for."""
    from ..config import config
    traceid = getattr(getattr(config, 'args', None), 'traceid', None)
    if traceid is not None:
        return [str(traceid)]
    trace_ids = getattr(config, 'catalog_trace_id', None) or []
    return [str(trace_id) for trace_id in trace_ids]


def _pack_row(row):
    """Pack one result row into its binary form."""
    status, trace_index, idx1, idx2, lag, cc_max, sampling_rate = row
    return RECORD.pack(
        int(status),
        int(trace_index),
        int(idx1),
        int(idx2),
        0 if lag is None else int(lag),
        0.0 if cc_max is None else float(cc_max),
        0.0 if sampling_rate is None else float(sampling_rate),
    )


def _unpack_row(payload, offset):
    """Unpack one result row from a batch payload."""
    fields = RECORD.unpack_from(payload, offset)
    status, trace_index, idx1, idx2, lag, cc_max, sampling_rate = fields
    if status != STATUS_OK:
        lag = cc_max = sampling_rate = None
    elif sampling_rate == 0.0:
        sampling_rate = None
    return (status, trace_index, idx1, idx2, lag, cc_max, sampling_rate)


def _chunks(path):
    """
    Yield ``(offset, rows)`` for every complete batch of a results file.

    Stops at the first incomplete or corrupt batch: the file is only
    appended to, so a damaged batch can only be the last one, left by a
    process that was killed.

    :param path: results file
    :type path: Path
    """
    if path is None or not path.exists():
        return
    size = path.stat().st_size
    with open(path, 'rb') as fh:
        offset = 0
        while offset < size:
            fh.seek(offset)
            header = fh.read(CHUNK_HEADER.size)
            if len(header) < CHUNK_HEADER.size:
                logger.warning(
                    '[rq:results] Discarding the truncated tail of '
                    f'{path.name}: {size - offset} bytes'
                )
                return
            magic, count = CHUNK_HEADER.unpack(header)
            if magic != CHUNK_MAGIC:
                logger.warning(
                    '[rq:results] Discarding the unreadable tail of '
                    f'{path.name} at byte {offset}'
                )
                return
            payload_size = count * RECORD.size
            payload = fh.read(payload_size)
            crc = fh.read(CHUNK_CRC.size)
            if (
                len(payload) < payload_size
                or len(crc) < CHUNK_CRC.size
            ):
                logger.warning(
                    '[rq:results] Discarding the truncated tail of '
                    f'{path.name}: {size - offset} bytes'
                )
                return
            if zlib.crc32(payload) != CHUNK_CRC.unpack(crc)[0]:
                logger.warning(
                    '[rq:results] Discarding the corrupt tail of '
                    f'{path.name} at byte {offset}'
                )
                return
            rows = [
                _unpack_row(payload, index * RECORD.size)
                for index in range(count)
            ]
            offset += CHUNK_HEADER.size + payload_size + CHUNK_CRC.size
            yield offset, rows


def _valid_length(path):
    """Return the length of the results file up to its last good batch."""
    length = 0
    for offset, _rows in _chunks(path):
        length = offset
    return length


class ResultsWriter:
    """
    Append the results of a catalog scan to a flat file.

    The file is durable once :meth:`sync` returns, which is what a scan
    must do before it stores a resume position that skips the results.
    """

    def __init__(self, scan_id):
        """
        Open the results file of a scan for appending.

        :param scan_id: scan the results belong to
        :type scan_id: int
        """
        self.scan_id = int(scan_id)
        self.path = _results_path(self.scan_id)
        self.trace_ids = _trace_ids()
        self.samples = _stored_samples(self.scan_id)
        self.sequence = _stored_sequence(self.scan_id)
        self.rows = 0
        self._buffer = []
        self._fh = None
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._drop_partial_tail()
        self._fh = open(self.path, 'ab')
        self._write_meta()

    def _drop_partial_tail(self):
        """Cut the file back to its last complete batch."""
        if not self.path.exists():
            return
        size = self.path.stat().st_size
        if size in (0, self._stored_length()):
            return
        good_length = _valid_length(self.path)
        logger.warning(
            f'[rq:results] {self.path.name} was truncated at '
            f'{good_length} of {size} bytes: the rows after it, from a '
            'run that was killed, are analyzed again'
        )
        with open(self.path, 'r+b') as fh:
            fh.truncate(good_length)

    def _stored_length(self):
        """Return the file length recorded by the last sync."""
        meta_path = _results_meta_path(self.scan_id)
        if meta_path is None:
            return -1
        try:
            meta = json.loads(Path(meta_path).read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return -1
        length = meta.get('length')
        return length if isinstance(length, int) else -1

    def _write_meta(self, length=None):
        """Store the description of the file next to it."""
        meta_path = _results_meta_path(self.scan_id)
        if meta_path is None:
            return
        if length is None:
            length = 0
            if self._fh is not None:
                self._fh.flush()
                length = self._fh.tell()
        meta = {
            'version': RESULTS_VERSION,
            'record_size': RECORD.size,
            'trace_ids': self.trace_ids,
            'length': length,
            'samples': self.samples,
            'sequence': self.sequence,
            'created_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
        }
        _write_atomic(
            meta_path, json.dumps(meta, indent=2, sort_keys=True) + '\n',
        )

    def note_cursor(self, cursor):
        """
        Record which pairs the file certifies, and how long it is.

        The pair is the only way to tell, after the file lost a tail,
        which position is still covered by the results it holds.

        :param cursor: pair the scan may resume from
        :type cursor: int
        """
        if self._fh is None:
            return
        self._write_batch()
        self._fh.flush()
        self.samples.append([self._fh.tell(), int(cursor)])
        del self.samples[:-CURSOR_SAMPLES]
        self._write_meta(length=self._fh.tell())
        if self.rows >= RESULTS_ROTATE_ROWS:
            self.rotate(cursor)

    def rotate(self, cursor):
        """
        Hand the current file to the importer and start another.

        The closed file is never written again, so another process
        can load it while this one appends to the new one.  The
        position of the scan is recorded in the metadata of the new
        file, which is empty: the pairs before it are either in the
        database or in the files handed over before.

        :param cursor: pair the scan may resume from
        :type cursor: int
        """
        if self._fh is None:
            return
        self.sync()
        self._fh.close()
        self.sequence += 1
        target = rotated_path(self.scan_id, self.sequence)
        if target is not None:
            try:
                os.replace(self.path, target)
            except OSError as err:
                logger.warning(
                    f'[rq:results] Cannot hand over {self.path.name}'
                    f' to the importer: {err}'
                )
        self._fh = open(self.path, 'ab')
        self.rows = 0
        self.samples = [[0, int(cursor)]]
        self._write_meta(length=0)

    def _write_batch(self):
        """Append the buffered rows to the file as one framed batch."""
        if self._fh is None or not self._buffer:
            return
        payload = b''.join(_pack_row(row) for row in self._buffer)
        self._fh.write(CHUNK_HEADER.pack(CHUNK_MAGIC, len(self._buffer)))
        self._fh.write(payload)
        self._fh.write(CHUNK_CRC.pack(zlib.crc32(payload)))
        self._fh.flush()
        self.rows += len(self._buffer)
        self._buffer.clear()

    def append(self, row):
        """
        Append one result row, writing a batch when it is full.

        :param row: ``(status, trace_index, idx1, idx2, lag, cc, sr)``
        :type row: tuple
        """
        if self._fh is None:
            return
        self._buffer.append(row)
        if len(self._buffer) >= RESULTS_FLUSH_ROWS:
            self._write_batch()

    def sync(self):
        """Flush the buffered rows and make the file durable."""
        if self._fh is None:
            return
        self._write_batch()
        os.fsync(self._fh.fileno())
        self._write_meta()

    def close(self):
        """Flush and close the file."""
        if self._fh is None:
            return
        try:
            self.sync()
        finally:
            self._fh.close()
            self._fh = None


def _read_meta(scan_id):
    """Return the stored metadata of a results file, or an empty dict."""
    meta_path = _results_meta_path(scan_id)
    if meta_path is None:
        return {}
    try:
        meta = json.loads(Path(meta_path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _stored_sequence(scan_id):
    """Return the number of results files already handed over."""
    sequence = _read_meta(scan_id).get('sequence')
    return sequence if isinstance(sequence, int) else 0


def _stored_samples(scan_id):
    """Return the pairs-to-length samples of a results file."""
    samples = _read_meta(scan_id).get('samples') or []
    return [
        [int(sample[0]), int(sample[1])]
        for sample in samples
        if isinstance(sample, (list, tuple)) and len(sample) == 2
    ]


def reconcile_results(scan_id):
    """
    Make the results file and the saved position tell the same story.

    A results file can be shorter than the last position the scan
    stored, if a crash lost the data of a batch that had been flushed:
    the position then points past rows that are not there any more.  It
    is moved back to the last pair the file still certifies, so that the
    pairs it covered are analyzed again instead of being skipped.

    :param scan_id: scan whose results are checked
    :type scan_id: int
    :return: the pair the scan may resume from
    :rtype: int
    """
    from .scan_catalog_pair_list import read_cursor, write_cursor
    path = _results_path(scan_id)
    if path is None or not path.exists():
        return read_cursor(scan_id)
    size = path.stat().st_size
    stored_length = _read_meta(scan_id).get('length')
    cursor = read_cursor(scan_id)
    if size == stored_length:
        return cursor
    good_length = _valid_length(path)
    if good_length < size:
        logger.warning(
            f'[rq:results] {path.name} was truncated at {good_length} of '
            f'{size} bytes: its last rows are analyzed again'
        )
        with open(path, 'r+b') as fh:
            fh.truncate(good_length)
    if not isinstance(stored_length, int) or good_length >= stored_length:
        return cursor
    safe_cursor = 0
    for length, sample_cursor in _stored_samples(scan_id):
        if length <= good_length:
            safe_cursor = max(safe_cursor, sample_cursor)
    if safe_cursor < cursor:
        logger.warning(
            f'[rq:results] The results of scan {scan_id} reach pair '
            f'{safe_cursor:n}, not {cursor:n}: resuming from there'
        )
        write_cursor(scan_id, safe_cursor)
        return safe_cursor
    return cursor


def _row_to_pair_record(row, catalog, trace_ids):
    """Build a PairRecord from a stored result row."""
    _status, trace_index, idx1, idx2, lag, cc_max, sampling_rate = row
    try:
        trace_id = trace_ids[trace_index]
    except IndexError:
        trace_id = trace_ids[0] if trace_ids else ''
    return PairRecord(
        catalog[idx1],
        catalog[idx2],
        trace_id,
        None if lag is None else int(lag),
        cc_max,
        sampling_rate,
    )


def import_results(scan_id, catalog, path=None, trace_ids=None):
    """
    Load the results file of a scan into its database.

    The rows are written with ``INSERT OR REPLACE``, so importing the
    same file twice is harmless: an interrupted import is simply run
    again.

    :param scan_id: scan the results belong to
    :type scan_id: int
    :param catalog: events of the catalog, in the order of the pair list
    :param path: results file; defaults to the one of *scan_id*
    :type path: Path or None
    :param trace_ids: trace ids of the results file
    :type trace_ids: list or None
    :return: number of rows loaded
    :rtype: int
    """
    if path is None:
        path = _results_path(scan_id)
    if trace_ids is None:
        trace_ids = _trace_ids()
    imported = 0
    try:
        imported = _import_chunks(scan_id, catalog, path, trace_ids)
    except IndexError as err:
        raise RuntimeError(
            f'The results file {Path(path).name} of scan {scan_id} '
            'refers to events outside its catalog: it was written by a '
            'scan with different parameters'
        ) from err
    return imported


def _import_chunks(scan_id, catalog, path, trace_ids):
    """Load every batch of a results file into the database."""
    imported = 0
    reported = 0
    start_time = time.monotonic()
    for _offset, rows in _chunks(path):
        # Sorting by event id turns the random page writes of an
        # indexed insert into a run of neighbouring leaves.
        rows.sort(key=lambda row: (row[2], row[3]))
        for start in range(0, len(rows), IMPORT_BATCH_ROWS):
            batch = rows[start:start + IMPORT_BATCH_ROWS]
            records = [
                _row_to_pair_record(row, catalog, trace_ids)
                for row in batch
            ]
            write_pair_records(records, scan_id, append=True)
            imported += len(records)
        if imported - reported >= IMPORT_PROGRESS_ROWS:
            reported = imported
            elapsed = time.monotonic() - start_time
            logger.info(
                f'{IMPORTER_TAG} Loaded {imported:n} pairs from '
                f'{Path(path).name} in {format_duration(elapsed)} '
                f'({imported / max(elapsed, 1e-9):,.0f} pairs/s)'
            )
    return imported


def import_pending_results(scan_id, catalog, remove=True):
    """
    Load into the database the results a previous run left on disk.

    :param scan_id: scan the results belong to
    :type scan_id: int
    :param catalog: events of the catalog, in the order of the pair list
    :param remove: delete the file once the rows are stored
    :type remove: bool
    :return: number of rows loaded
    :rtype: int
    """
    trace_ids = _read_meta(scan_id).get('trace_ids') or _trace_ids()
    trace_ids = [str(trace_id) for trace_id in trace_ids]
    start = time.monotonic()
    imported = import_pending_files(
        scan_id, catalog, trace_ids=trace_ids, remove=remove)
    path = _results_path(scan_id)
    if path is not None and path.exists() and path.stat().st_size:
        imported += import_results(
            scan_id, catalog, path=path, trace_ids=trace_ids)
        if remove:
            for candidate in (path, _results_meta_path(scan_id)):
                if candidate is None:
                    continue
                try:
                    Path(candidate).unlink()
                except OSError:
                    pass
    if imported:
        logger.info(
            f'{IMPORTER_TAG} Loaded {imported:n} pairs from the results '
            f'file in {format_duration(time.monotonic() - start)}'
        )
    return imported


def hand_over_leftover(scan_id):
    """
    Close the results a previous run left open, for the importer.

    A run that is restarted would otherwise load what the previous
    one stored before it resumes, which for a long run means hours
    with the workers idle.  Renaming the file makes it a closed one
    that the importer loads while the scan works.

    :param scan_id: scan whose results are handed over
    :type scan_id: int
    :return: the file waiting to be loaded, or None
    :rtype: Path or None
    """
    path = _results_path(scan_id)
    if path is None or not path.exists() or path.stat().st_size == 0:
        return None
    sequence = _stored_sequence(scan_id) + 1
    target = rotated_path(scan_id, sequence)
    if target is None:
        return None
    try:
        os.replace(path, target)
    except OSError as err:
        logger.warning(
            f'[rq:results] Cannot hand over {path.name}: {err}'
        )
        return None
    meta_path = _results_meta_path(scan_id)
    if meta_path is not None:
        meta = _read_meta(scan_id)
        meta.update({'length': 0, 'samples': [], 'sequence': sequence})
        try:
            _write_atomic(
                meta_path,
                json.dumps(meta, indent=2, sort_keys=True) + '\n',
            )
        except OSError:
            pass
    logger.info(
        f'[rq:results] Handed {target.name} to the importer: it is '
        'loaded while the scan runs'
    )
    return target


def import_pending_files(scan_id, catalog, trace_ids=None, remove=True):
    """
    Load the results files a scan handed over, in order.

    Each file is removed once its rows are in the database, so an
    interrupted load is repeated by the next call.

    :param scan_id: scan the results belong to
    :type scan_id: int
    :param catalog: events of the catalog, in pair-list order
    :param trace_ids: trace ids of the results files
    :param remove: delete a file once its rows are stored
    :type remove: bool
    :return: number of rows loaded
    :rtype: int
    """
    if trace_ids is None:
        trace_ids = _trace_ids()
    imported = 0
    for path in pending_files(scan_id):
        try:
            imported += import_results(
                scan_id, catalog, path=path, trace_ids=trace_ids)
        except (OSError, RuntimeError) as err:
            logger.warning(
                f'{IMPORTER_TAG} Cannot load {path.name}: {err}'
            )
            continue
        if remove:
            try:
                path.unlink()
            except OSError:
                pass
    return imported


def import_in_background(scan_id, catalog, stop_event, interval=30.0):
    """
    Load the results a scan hands over, until it hands no more.

    This runs in its own process: the scan closes a results file
    every few million pairs and renames it, and this loop loads the
    closed files into the database while the scan keeps working, so
    that a long run does not end with one huge load and keeps a
    bounded amount of results on disk.

    :param scan_id: scan the results belong to
    :type scan_id: int
    :param catalog: events of the catalog, in pair-list order
    :param stop_event: set by the scan when it stops handing files over
    :param interval: seconds between two looks at the output directory
    :type interval: float
    """
    trace_ids = _read_meta(scan_id).get('trace_ids') or _trace_ids()
    trace_ids = [str(trace_id) for trace_id in trace_ids]
    while True:
        _drain_pending_files(scan_id, catalog, trace_ids)
        if stop_event.wait(interval):
            _drain_pending_files(scan_id, catalog, trace_ids)
            return


def _drain_pending_files(scan_id, catalog, trace_ids):
    """Load and remove the results files a scan has handed over."""
    for path in pending_files(scan_id):
        try:
            rows = import_results(
                scan_id, catalog, path=path, trace_ids=trace_ids)
        except (OSError, RuntimeError) as err:
            logger.warning(
                f'{IMPORTER_TAG} Cannot load {path.name}: {err}'
            )
            time.sleep(60.0)
            continue
        try:
            path.unlink()
        except OSError:
            continue
        logger.info(
            f'{IMPORTER_TAG} Loaded {rows:n} pairs from {path.name}'
        )


def has_results(scan_id):
    """
    Return True when a scan has results on disk.

    :param scan_id: scan to check
    :type scan_id: int
    :rtype: bool
    """
    path = _results_path(scan_id)
    return (
        path is not None and path.exists() and path.stat().st_size > 0
    )


def remove_results(scan_id):
    """
    Delete the results file of a scan.

    :param scan_id: scan whose results are deleted
    :type scan_id: int
    """
    paths = [_results_path(scan_id), _results_meta_path(scan_id)]
    paths.extend(pending_files(scan_id))
    for path in paths:
        if path is None:
            continue
        try:
            path.unlink()
        except OSError:
            pass
