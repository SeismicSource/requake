# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
SQLite-backed event pair persistence.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""
import atexit
import logging
import math
import os
import sqlite3
from contextlib import suppress
from typing import NamedTuple
from obspy import UTCDateTime
from .db import (
    ABORT_CHECK_INTERVAL,
    DatabaseCorruptError,
    _abort_check,
    _configure_connection,
    check_db_exists,
    check_db_version,
    display_db_path,
    execute_with_retry,
    get_db_connection,
    initialize_database,
)
from .scans import (
    SCANS_SCHEMA_STATEMENTS,
    resolve_scan_id,
    scan_catalog_id,
)
from .trace_metadata import (
    PairsMetadataError,  # noqa: F401 (re-exported for callers)
    TRACE_METADATA_TABLE,
    TRACE_METADATA_SCHEMA_STATEMENTS,
    _is_missing_trace_metadata_table_error,
    _store_trace_metadata,
)

logger = logging.getLogger(__name__.rsplit('.', maxsplit=1)[-1])

EVENT_PAIRS_TABLE = 'event_pairs'
EVENT_KEYS_TABLE = 'event_keys'
TRACE_KEYS_TABLE = 'trace_keys'
MISSING_EVENT_PAIRS_TABLE = f'no such table: {EVENT_PAIRS_TABLE}'

# Process-local connection used by write_pair_records().  Reopening the
# database for every batch of rows costs a schema check and a WAL
# checkpoint on close, which dominates the runtime of a long scan on a
# network filesystem, so the connection is kept open until the database
# path changes or close_pair_write_connection() is called.
_PAIR_WRITE_CONN = None
_PAIR_WRITE_CONN_PATH = None
_PAIR_WRITE_CONN_PID = None

# Value-to-id maps of the lookup tables, kept for the life of the write
# connection.  A scan resolves the same few hundred thousand events
# millions of times, and in the single-threaded writer every miss costs
# two SQL statements, which on a network filesystem is more expensive
# than writing the pair itself.
_LOOKUP_ID_CACHE = {EVENT_KEYS_TABLE: {}, TRACE_KEYS_TABLE: {}}
_LOOKUP_ID_CACHE_PRIMED = False
# Batches of at least this many pairs are worth loading the maps for.
PRIME_LOOKUP_ID_MIN_PAIRS = 1000


def close_pair_write_connection():
    """Close the process-local event-pairs write connection, if any."""
    global _PAIR_WRITE_CONN  # pylint: disable=global-statement
    global _PAIR_WRITE_CONN_PATH  # pylint: disable=global-statement
    global _PAIR_WRITE_CONN_PID  # pylint: disable=global-statement
    global _LOOKUP_ID_CACHE_PRIMED  # pylint: disable=global-statement
    conn = _PAIR_WRITE_CONN
    _PAIR_WRITE_CONN = None
    _PAIR_WRITE_CONN_PATH = None
    _PAIR_WRITE_CONN_PID = None
    _LOOKUP_ID_CACHE_PRIMED = False
    for cache in _LOOKUP_ID_CACHE.values():
        cache.clear()
    if conn is not None:
        with suppress(sqlite3.Error):
            conn.close()


atexit.register(close_pair_write_connection)


def _get_pair_write_connection():
    """Return the process-local connection used to write event pairs."""
    global _PAIR_WRITE_CONN  # pylint: disable=global-statement
    global _PAIR_WRITE_CONN_PATH  # pylint: disable=global-statement
    global _PAIR_WRITE_CONN_PID  # pylint: disable=global-statement
    db_path = check_db_exists(initdb=True)
    current_pid = os.getpid()
    if (
        _PAIR_WRITE_CONN is not None
        and _PAIR_WRITE_CONN_PATH == db_path
        and _PAIR_WRITE_CONN_PID == current_pid
    ):
        return _PAIR_WRITE_CONN
    close_pair_write_connection()
    conn = sqlite3.connect(db_path)
    _configure_connection(conn)
    conn.row_factory = sqlite3.Row
    # In WAL mode synchronous=NORMAL survives an application crash and
    # only risks the last transactions on a power loss, which a scan can
    # recompute with --resume; it avoids an fsync on every batch.
    conn.execute('PRAGMA synchronous = NORMAL')
    # A checkpoint copies pages from the write-ahead log back into the
    # database, and on a network filesystem that copy is expensive: do
    # it every 32 MB instead of every 4, so a scan pays it once every
    # few thousand pairs instead of every few hundred.
    conn.execute(f'PRAGMA wal_autocheckpoint = {WAL_AUTOCHECKPOINT_PAGES}')
    conn.execute(f'PRAGMA cache_size = -{PAIR_WRITE_CACHE_KIB}')
    conn.set_progress_handler(_abort_check, ABORT_CHECK_INTERVAL)
    cursor = conn.cursor()
    initialize_database(cursor)
    check_db_version(cursor)
    _ensure_pairs_table(cursor)
    conn.commit()
    _PAIR_WRITE_CONN = conn
    _PAIR_WRITE_CONN_PATH = db_path
    _PAIR_WRITE_CONN_PID = current_pid
    return conn


class PairsTableNotFoundError(LookupError):
    """Raised when the event pairs table is missing from the database."""


# Pages of write-ahead log written before SQLite checkpoints them back
# into the database (32 MB, with the default 4 KiB pages).
WAL_AUTOCHECKPOINT_PAGES = 8_000
# Page cache of the write connection, in KiB (256 MB).  The default of
# 2 MB is smaller than the pages one batch of pairs touches, so a scan
# of billions of pairs would evict the index pages it is inserting into
# and read them back from the database after every batch.
PAIR_WRITE_CACHE_KIB = 262_144


class PairRecord(NamedTuple):
    """
    Lightweight write-side record for one event pair.

    ``lag_samples`` and ``cc_max`` are ``None`` for unanalyzable pairs.
    ``sampling_rate_hz`` is ``None`` for failed pairs where the rate
    cannot be determined from the waveform.
    """

    event1: object
    event2: object
    trace_id: str
    lag_samples: object
    cc_max: object
    sampling_rate_hz: object = None

    def db_values(self, cursor, scan_id):
        """Return an event_pairs row tuple for SQLite insertion."""
        event1_id = _lookup_id(
            cursor, EVENT_KEYS_TABLE, 'event_id', 'evid',
            self.event1.evid,
        )
        event2_id = _lookup_id(
            cursor, EVENT_KEYS_TABLE, 'event_id', 'evid',
            self.event2.evid,
        )
        trace_key_id = _lookup_id(
            cursor, TRACE_KEYS_TABLE, 'trace_key_id', 'trace_id',
            self.trace_id,
        )
        lag_samples = (
            int(self.lag_samples) if self.lag_samples is not None else None
        )
        cc_x100 = (
            _encode_cc_max(self.cc_max) if self.cc_max is not None else None
        )
        return (
            int(scan_id), event1_id, event2_id, trace_key_id,
            lag_samples, cc_x100,
        )


class PairsSchemaError(RuntimeError):
    """Raised when stored pairs use an incompatible database schema."""


# Combined schema for event_pairs, lookup tables, and trace_metadata.
# Used by _ensure_pairs_table and the local migration helper.
PAIRS_SCHEMA_STATEMENTS = [
    *SCANS_SCHEMA_STATEMENTS,
    f'''
    CREATE TABLE IF NOT EXISTS {EVENT_KEYS_TABLE} (
      event_id        INTEGER PRIMARY KEY AUTOINCREMENT,
      evid            TEXT NOT NULL UNIQUE
    )
    ''',
    f'''
    CREATE TABLE IF NOT EXISTS {TRACE_KEYS_TABLE} (
      trace_key_id    INTEGER PRIMARY KEY AUTOINCREMENT,
      trace_id        TEXT NOT NULL UNIQUE
    )
    ''',
    f'''
    CREATE TABLE IF NOT EXISTS {EVENT_PAIRS_TABLE} (
      id              INTEGER PRIMARY KEY AUTOINCREMENT,
      scan_id         INTEGER NOT NULL,
      event1_id       INTEGER NOT NULL,
      event2_id       INTEGER NOT NULL,
      trace_key_id    INTEGER NOT NULL,
      lag_samples     INTEGER,
      cc_x100         INTEGER,
      invalid         INTEGER NOT NULL DEFAULT 0,
      FOREIGN KEY (scan_id)
        REFERENCES scans(scan_id)
        ON UPDATE CASCADE ON DELETE CASCADE,
      FOREIGN KEY (event1_id)
        REFERENCES {EVENT_KEYS_TABLE}(event_id)
        ON UPDATE CASCADE ON DELETE RESTRICT,
      FOREIGN KEY (event2_id)
        REFERENCES {EVENT_KEYS_TABLE}(event_id)
        ON UPDATE CASCADE ON DELETE RESTRICT,
      FOREIGN KEY (trace_key_id)
        REFERENCES {TRACE_KEYS_TABLE}(trace_key_id)
        ON UPDATE CASCADE ON DELETE RESTRICT,
      UNIQUE (scan_id, event1_id, event2_id, trace_key_id)
    )
    ''',
    *TRACE_METADATA_SCHEMA_STATEMENTS,
]


def _ensure_pairs_table(cursor):
    """Create pair and metadata tables when needed."""
    for statement in PAIRS_SCHEMA_STATEMENTS:
        cursor.execute(statement)


def _is_missing_pairs_table_error(err):
    """Return True when sqlite error means pairs table is missing."""
    return MISSING_EVENT_PAIRS_TABLE in str(err)


def _is_incompatible_pairs_schema_error(err):
    """Return True when sqlite error means pairs schema is outdated."""
    message = str(err)
    return (
        'no such column: p.cc_x100' in message
        or 'no such column: cc_x100' in message
        or 'no such column: p.invalid' in message
        or 'has no column named invalid' in message
        or 'no such column: p.scan_id' in message
        or 'no such column: scan_id' in message
        or 'has no column named scan_id' in message
        or 'no such column: p.event1_id' in message
        or 'no such column: p.event2_id' in message
        or 'no such column: p.trace_key_id' in message
        or 'has no column named event1_id' in message
        or 'has no column named event2_id' in message
        or 'has no column named trace_key_id' in message
        or f'no such table: {EVENT_KEYS_TABLE}' in message
        or f'no such table: {TRACE_KEYS_TABLE}' in message
        or 'no such table: scans' in message
        or _is_missing_trace_metadata_table_error(err)
    )


def _incompatible_schema_message():
    """Return the error message for an outdated pairs schema."""
    return (
        'Stored event pairs schema is outdated or incompatible with this '
        f'Requake version in db file {display_db_path()}. '
        'Databases written by '
        'Requake < 0.8.5 must be migrated: see the database schemas '
        'section of the documentation.'
    )


def _cc_filter_clause(scan_id, cc_min, cc_max, include_invalid=False):
    """Build SQL filter clause and params for readable pair rows.

    Pairs flagged as invalid (e.g. because one of their events was
    marked as a duplicate) are excluded, unless *include_invalid* is
    true.
    """
    conditions = [
        'p.scan_id = ?',
        'p.cc_x100 IS NOT NULL',
        'p.lag_samples IS NOT NULL',
    ]
    if not include_invalid:
        conditions.append('p.invalid = 0')
    params = [int(scan_id)]
    if cc_min is not None:
        conditions.append('p.cc_x100 >= ?')
        params.append(int(math.ceil(cc_min * 100)))
    if cc_max is not None:
        conditions.append('p.cc_x100 <= ?')
        params.append(int(math.floor(cc_max * 100)))
    where = f'WHERE {" AND ".join(conditions)}'
    return where, params


def _encode_cc_max(cc_max):
    """Encode cc_max with 0.01 precision for compact storage."""
    return int(round(cc_max * 100))


def _decode_cc_max(cc_x100):
    """Decode compact cc_max storage to float."""
    return cc_x100 / 100.0


def _resolve_scan_and_catalog(scan_id):
    """Return the scan id to use and the catalog it was performed on."""
    scan_id = resolve_scan_id(scan_id)
    return scan_id, scan_catalog_id(scan_id)


def count_pairs_upper_bound(scan_id, cc_min, cc_max, limit,
                            include_invalid=False):
    """Return a fast upper-bound count, capped at *limit* + 1.

    Queries only the ``event_pairs`` table (no JOINs), so the result
    may be higher than the true count returned by :func:`read_pairs`
    (e.g. when orphan rows exist).  Use for quick threshold checks
    where a conservative over-estimate is acceptable.
    """
    where, params = _cc_filter_clause(
        scan_id, cc_min, cc_max, include_invalid=include_invalid
    )
    conn = get_db_connection(initdb=False)
    try:
        cursor = conn.cursor()
        rows = cursor.execute(
            f'SELECT 1 FROM {EVENT_PAIRS_TABLE} AS p '
            f'{where} LIMIT ?',
            list(params) + [limit + 1],
        ).fetchall()
        return len(rows)
    finally:
        conn.close()


def count_pairs_up_to(scan_id, cc_min, cc_max, limit,
                      include_invalid=False):
    """Return the number of matching pairs, capped at *limit* + 1.

    Uses the same FROM / JOIN / WHERE clauses as :func:`read_pairs`
    but only selects ``1`` — no object construction — so the count
    is accurate (orphan rows are excluded).  The ``LIMIT`` stops
    scanning early.
    """
    scan_id, catalog_id = _resolve_scan_and_catalog(scan_id)
    where, where_params = _cc_filter_clause(
        scan_id, cc_min, cc_max, include_invalid=include_invalid
    )
    conn = get_db_connection(initdb=False)
    try:
        cursor = conn.cursor()
        try:
            rows = cursor.execute(
                f'''
                SELECT 1
                FROM {EVENT_PAIRS_TABLE} AS p
                JOIN {EVENT_KEYS_TABLE} AS e1
                  ON e1.event_id = p.event1_id
                JOIN {EVENT_KEYS_TABLE} AS e2
                  ON e2.event_id = p.event2_id
                JOIN {TRACE_KEYS_TABLE} AS tk
                  ON tk.trace_key_id = p.trace_key_id
                JOIN catalog AS c1
                  ON c1.evid = e1.evid AND c1.catalog_id = ?
                JOIN catalog AS c2
                  ON c2.evid = e2.evid AND c2.catalog_id = ?
                LEFT JOIN {TRACE_METADATA_TABLE} AS tm
                  ON tm.scan_id = p.scan_id
                 AND tm.trace_id = tk.trace_id
                 AND tm.valid_from_utc <= c1.orig_time
                 AND (
                   tm.valid_to_utc IS NULL
                   OR c1.orig_time < tm.valid_to_utc
                 )
                {where}
                LIMIT ?
                ''',
                [catalog_id, catalog_id] + where_params + [limit + 1],
            ).fetchall()
            return len(rows)
        except sqlite3.OperationalError as err:
            if _is_missing_pairs_table_error(err):
                raise PairsTableNotFoundError(
                    'Event pairs table not found in db file '
                    f'{display_db_path()}'
                ) from err
            if _is_incompatible_pairs_schema_error(err):
                raise PairsSchemaError(
                    _incompatible_schema_message()
                ) from err
            raise
        except sqlite3.DatabaseError as err:
            if 'database disk image is malformed' in str(err).lower():
                raise DatabaseCorruptError(
                    'The event pairs database is corrupted: '
                    f'{display_db_path()}'
                ) from err
            raise
    finally:
        conn.close()


def _prime_lookup_id_cache(cursor, npairs):
    """
    Load the lookup tables once the writer is used on many pairs.

    The maps cost a few tens of megabytes and save two SQL statements
    for every pair of a large scan.
    """
    global _LOOKUP_ID_CACHE_PRIMED  # pylint: disable=global-statement
    if _LOOKUP_ID_CACHE_PRIMED or npairs < PRIME_LOOKUP_ID_MIN_PAIRS:
        return
    _LOOKUP_ID_CACHE_PRIMED = True
    for table, id_column, value_column in (
        (EVENT_KEYS_TABLE, 'event_id', 'evid'),
        (TRACE_KEYS_TABLE, 'trace_key_id', 'trace_id'),
    ):
        cache = _LOOKUP_ID_CACHE[table]
        cache.clear()
        rows = execute_with_retry(
            lambda table=table: cursor.execute(
                f'SELECT {value_column}, {id_column} FROM {table}'
            ).fetchall(),
            f'load lookup ids from {table}',
        )
        cache.update((row[0], int(row[1])) for row in rows)


def _lookup_id(
    cursor,
    table,
    id_column,
    value_column,
    value,
):
    """Return integer key for a lookup-table value, creating row if needed."""
    cache = _LOOKUP_ID_CACHE[table]
    cached = cache.get(value)
    if cached is not None:
        return cached
    execute_with_retry(
        lambda: cursor.execute(
            f'INSERT OR IGNORE INTO {table} ({value_column}) VALUES (?)',
            (value,),
        ),
        f'ensure lookup row in {table}',
    )
    row = cursor.execute(
        f'SELECT {id_column} AS lookup_id '
        f'FROM {table} '
        f'WHERE {value_column} = ?',
        (value,),
    ).fetchone()
    if row is None:
        raise RuntimeError(
            f'Failed to resolve lookup id in {table} for value {value}'
        )
    lookup_id = int(row['lookup_id'])
    cache[value] = lookup_id
    return lookup_id


def _pair_from_row(row):
    """Build a RequakeEventPair from a SQLite row."""
    from ..catalog import RequakeEvent
    from ..families.pairs import RequakeEventPair

    event1 = RequakeEvent(
        evid=row['evid1'],
        orig_time=UTCDateTime(row['orig_time1']),
        lon=row['lon1'],
        lat=row['lat1'],
        depth=row['depth_km1'],
        mag_type=row['mag_type1'],
        mag=row['mag1'],
        trace_id=row['trace_id'],
    )
    event2 = RequakeEvent(
        evid=row['evid2'],
        orig_time=UTCDateTime(row['orig_time2']),
        lon=row['lon2'],
        lat=row['lat2'],
        depth=row['depth_km2'],
        mag_type=row['mag_type2'],
        mag=row['mag2'],
        trace_id=row['trace_id'],
    )
    # lag_sec is reconstructed at read time from lag_samples and the
    # sampling rate resolved at the first event time.
    return RequakeEventPair(
        event1,
        event2,
        row['trace_id'],
        row['lag_samples'],
        row['lag_samples'] / row['sampling_rate_hz'],
        _decode_cc_max(row['cc_x100']),
        invalid=bool(row['invalid']),
    )


def write_pair_records(pairs, scan_id, append=True):
    """
    Write a list of PairRecord objects into SQLite.

    :param pairs: pair records to write; each item must be a PairRecord.
        Unanalyzable pairs have ``lag_samples=None`` and ``cc_max=None``.
    :param scan_id: scan the pairs belong to
    :type scan_id: int
    :param append: if False, clear the existing pairs of this scan
    :type append: bool

    The connection is kept open between calls: opening it costs a
    schema check and a journal checkpoint on close, which on a network
    filesystem is far more expensive than writing the rows themselves.
    Call :func:`close_pair_write_connection` before forking.
    """
    pairs = list(pairs)
    scan_id = int(scan_id)
    conn = _get_pair_write_connection()
    try:
        cursor = conn.cursor()
        if not append:
            for table, label in (
                (EVENT_PAIRS_TABLE, 'event pairs'),
                (TRACE_METADATA_TABLE, 'trace metadata'),
            ):
                execute_with_retry(
                    lambda table=table: cursor.execute(
                        f'DELETE FROM {table} WHERE scan_id = ?',
                        (scan_id,),
                    ),
                    f'clear {label} of scan {scan_id}',
                )
        if pairs:
            _store_trace_metadata(cursor, pairs, scan_id)
            _prime_lookup_id_cache(cursor, len(pairs))
            pair_rows = [
                pair.db_values(cursor, scan_id) for pair in pairs
            ]
            execute_with_retry(
                lambda: cursor.executemany(
                    f'''
                    INSERT OR REPLACE INTO {EVENT_PAIRS_TABLE} (
                      scan_id,
                      event1_id,
                      event2_id,
                      trace_key_id,
                      lag_samples,
                      cc_x100
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ''',
                    pair_rows,
                ),
                'write event pairs batch',
            )
        conn.commit()
    except sqlite3.OperationalError as err:
        with suppress(sqlite3.Error):
            conn.rollback()
        if _is_incompatible_pairs_schema_error(err):
            raise PairsSchemaError(_incompatible_schema_message()) from err
        raise


def mark_duplicate_pairs_invalid(scan_id):
    """
    Mark all pairs involving a duplicated catalog event as invalid.

    Duplicated events are those with ``duplicate = 1`` in the catalog
    table of the catalog the scan was performed on.

    :param scan_id: scan whose pairs are updated
    :type scan_id: int
    :return: number of pairs newly flagged as invalid
    :rtype: int
    """
    scan_id, catalog_id = _resolve_scan_and_catalog(scan_id)
    duplicated_events = (
        f'SELECT k.event_id FROM {EVENT_KEYS_TABLE} AS k '
        'JOIN catalog AS c ON c.evid = k.evid '
        'WHERE c.duplicate = 1 AND c.catalog_id = ?'
    )
    conn = get_db_connection(initdb=False)
    try:
        cursor = conn.cursor()
        try:
            execute_with_retry(
                lambda: cursor.execute(
                    f'UPDATE {EVENT_PAIRS_TABLE} SET invalid = 1 '
                    'WHERE invalid = 0 AND scan_id = ? AND ('
                    f'event1_id IN ({duplicated_events}) '
                    f'OR event2_id IN ({duplicated_events})'
                    ')',
                    (int(scan_id), catalog_id, catalog_id),
                ),
                'mark duplicate pairs as invalid',
            )
            count = cursor.rowcount
        except sqlite3.OperationalError as err:
            if _is_incompatible_pairs_schema_error(err):
                raise PairsSchemaError(
                    _incompatible_schema_message()
                ) from err
            raise
        conn.commit()
        return count
    finally:
        conn.close()


def count_pairs(scan_id=None):
    """Return whether a scan has stored event pairs.

    Uses ``SELECT 1 ... LIMIT 1`` instead of ``COUNT(*)`` because
    the latter performs a full table scan, which is prohibitively
    slow (20+ minutes for 300M rows) on network filesystems such
    as GPFS.

    :param scan_id: scan to inspect; defaults to the latest one
    :type scan_id: int or None
    :return: 1 when the scan has pairs, 0 otherwise
    :rtype: int
    """
    scan_id, _ = _resolve_scan_and_catalog(scan_id)
    conn = get_db_connection(initdb=False)
    try:
        cursor = conn.cursor()
        try:
            row = cursor.execute(
                f'SELECT 1 FROM {EVENT_PAIRS_TABLE} WHERE scan_id = ? '
                'LIMIT 1',
                (int(scan_id),),
            ).fetchone()
        except sqlite3.OperationalError as err:
            if _is_missing_pairs_table_error(err):
                return 0
            raise
    finally:
        conn.close()
    return 1 if row is not None else 0


def read_event_key_rows():
    """Read event lookup rows as ``(event_id, evid)`` tuples."""
    conn = get_db_connection(initdb=False)
    try:
        cursor = conn.cursor()
        try:
            # Fetch eagerly: the connection is closed on exit, so
            # rows left to fetch lazily would fail here.
            rows = cursor.execute(
                f'''
                SELECT event_id, evid
                FROM {EVENT_KEYS_TABLE}
                '''
            ).fetchall()
        except sqlite3.OperationalError as err:
            if _is_missing_pairs_table_error(err):
                return []
            if _is_incompatible_pairs_schema_error(err):
                raise PairsSchemaError(
                    'Stored event pairs schema is incompatible with this '
                    f'Requake version in db file {display_db_path()}'
                ) from err
            raise
    finally:
        conn.close()
    return [(int(row['event_id']), row['evid']) for row in rows]


def read_packed_pair_ids(scan_id, event_id_to_idx, nevents):
    """Stream pair keys from DB and return packed ``uint64`` IDs.

    Reads ``(event1_id, event2_id)`` rows from the database and
    packs them into a set of canonical ``uint64`` values in a
    single pass, avoiding the intermediate tuple set.

    :param scan_id: scan whose pairs are read
    :type scan_id: int
    :param event_id_to_idx: mapping from ``event_id`` to catalog index
    :param nevents: number of events in the catalog
    :return: set of packed IDs, each computed as
        ``min(idx1, idx2) * nevents + max(idx1, idx2)``
    """
    conn = get_db_connection(initdb=False)
    try:
        cursor = conn.cursor()
        try:
            rows = cursor.execute(
                f'SELECT event1_id, event2_id FROM {EVENT_PAIRS_TABLE} '
                'WHERE scan_id = ?',
                (int(scan_id),),
            )
        except sqlite3.OperationalError as err:
            if _is_missing_pairs_table_error(err):
                return set()
            if _is_incompatible_pairs_schema_error(err):
                raise PairsSchemaError(
                    _incompatible_schema_message()
                ) from err
            raise
        get_idx = event_id_to_idx.get
        result = set()
        add_id = result.add
        for event1_id, event2_id in rows:
            idx1 = get_idx(int(event1_id))
            idx2 = get_idx(int(event2_id))
            if idx1 is None or idx2 is None:
                continue
            if idx1 < idx2:
                add_id(idx1 * nevents + idx2)
            else:
                add_id(idx2 * nevents + idx1)
        return result
    finally:
        conn.close()


def read_pairs(scan_id=None, cc_min=None, cc_max=None, offset=None,
               limit=None, count_only=False, order_by=None,
               include_invalid=False):
    """
    Read event pairs from SQLite, optionally filtering by cc_max.

    :param scan_id: scan to read; defaults to the latest one
    :type scan_id: int or None
    :param cc_min: If given, only return pairs with cc_max >= cc_min.
    :type cc_min: float or None
    :param cc_max: If given, only return pairs with cc_max <= cc_max.
    :type cc_max: float or None
    :param offset: Zero-based row offset for pagination.
    :type offset: int or None
    :param limit: Maximum number of rows to return.
    :type limit: int or None
    :param count_only: If True, return the total row count instead of
        rows.
    :type count_only: bool
    :param order_by: Optional (column_expr, asc) tuple for ORDER BY.
        When None, the default ordering is used.
    :type order_by: tuple or None
    :param include_invalid: If True, also return pairs flagged as
        invalid.
    :type include_invalid: bool
    :return: list of RequakeEventPair objects or, when count_only is
        True, an integer row count.
    :rtype: list or int

    :raise PairsTableNotFoundError: if the stored pairs table is missing
    """
    scan_id, catalog_id = _resolve_scan_and_catalog(scan_id)
    where, where_params = _cc_filter_clause(
        scan_id, cc_min, cc_max, include_invalid=include_invalid
    )
    params = [catalog_id, catalog_id] + where_params
    if order_by is None:
        order_clause = (
            'ORDER BY c1.orig_time, c2.orig_time, '
            'e1.evid, e2.evid, tk.trace_id'
        )
    else:
        col_expr, asc = order_by
        direction = 'ASC' if asc else 'DESC'
        nulls_clause = 'NULLS LAST'
        order_clause = f'ORDER BY {col_expr} {direction} {nulls_clause}'
    limit_clause = ''
    if not count_only and limit is not None:
        limit_clause = 'LIMIT ?'
        params = list(params) + [limit]
        if offset is not None:
            limit_clause += ' OFFSET ?'
            params.append(offset)
    conn = get_db_connection(initdb=False)
    try:
        cursor = conn.cursor()
        try:
            if count_only:
                count_sql = f'''
                    SELECT COUNT(*)
                    FROM {EVENT_PAIRS_TABLE} AS p
                    JOIN {EVENT_KEYS_TABLE} AS e1
                      ON e1.event_id = p.event1_id
                    JOIN {EVENT_KEYS_TABLE} AS e2
                      ON e2.event_id = p.event2_id
                    JOIN {TRACE_KEYS_TABLE} AS tk
                      ON tk.trace_key_id = p.trace_key_id
                    JOIN catalog AS c1
                      ON c1.evid = e1.evid AND c1.catalog_id = ?
                    JOIN catalog AS c2
                      ON c2.evid = e2.evid AND c2.catalog_id = ?
                    LEFT JOIN {TRACE_METADATA_TABLE} AS tm
                      ON tm.scan_id = p.scan_id
                     AND tm.trace_id = tk.trace_id
                     AND tm.valid_from_utc <= c1.orig_time
                     AND (
                       tm.valid_to_utc IS NULL
                       OR c1.orig_time < tm.valid_to_utc
                     )
                    {where}
                '''
                row = cursor.execute(count_sql, params).fetchone()
                return row[0]
            rows = cursor.execute(
                f'''
                SELECT
                  e1.evid AS evid1,
                  e2.evid AS evid2,
                  tk.trace_id AS trace_id,
                  p.lag_samples,
                  p.cc_x100,
                  c1.orig_time AS orig_time1,
                  c1.lon AS lon1,
                  c1.lat AS lat1,
                  c1.depth_km AS depth_km1,
                  c1.mag_type AS mag_type1,
                  c1.mag AS mag1,
                  c2.orig_time AS orig_time2,
                  c2.lon AS lon2,
                  c2.lat AS lat2,
                  c2.depth_km AS depth_km2,
                  c2.mag_type AS mag_type2,
                  c2.mag AS mag2,
                  tm.sampling_rate_hz,
                  tm.elevation,
                  tm.local_depth,
                  p.invalid
                FROM {EVENT_PAIRS_TABLE} AS p
                JOIN {EVENT_KEYS_TABLE} AS e1
                  ON e1.event_id = p.event1_id
                JOIN {EVENT_KEYS_TABLE} AS e2
                  ON e2.event_id = p.event2_id
                JOIN {TRACE_KEYS_TABLE} AS tk
                  ON tk.trace_key_id = p.trace_key_id
                JOIN catalog AS c1
                  ON c1.evid = e1.evid AND c1.catalog_id = ?
                JOIN catalog AS c2
                  ON c2.evid = e2.evid AND c2.catalog_id = ?
                LEFT JOIN {TRACE_METADATA_TABLE} AS tm
                  ON tm.scan_id = p.scan_id
                 AND tm.trace_id = tk.trace_id
                 AND tm.valid_from_utc <= c1.orig_time
                 AND (
                   tm.valid_to_utc IS NULL OR c1.orig_time < tm.valid_to_utc
                 )
                {where}
                {order_clause}
                {limit_clause}
                ''',
                params,
            ).fetchall()
            if any(row['sampling_rate_hz'] is None for row in rows):
                raise PairsMetadataError(
                    'Trace metadata is missing for one or more stored pairs '
                    f'in db file {display_db_path()}'
                )
        except sqlite3.OperationalError as err:
            if _is_missing_pairs_table_error(err):
                raise PairsTableNotFoundError(
                    'Event pairs table not found in db file '
                    f'{display_db_path()}'
                ) from err
            if _is_incompatible_pairs_schema_error(err):
                raise PairsSchemaError(
                    'Stored event pairs schema is incompatible with this '
                    f'Requake version in db file {display_db_path()}'
                ) from err
            raise
        except sqlite3.DatabaseError as err:
            if 'database disk image is malformed' in str(err).lower():
                raise DatabaseCorruptError(
                    'The event pairs database is corrupted or malformed: '
                    f'{display_db_path()}\n'
                    'You can try recovering it with:\n'
                    "sqlite3 requake.sqlite '.recover' | "
                    'sqlite3 requake_new.sqlite'
                ) from err
            raise
    finally:
        conn.close()
    return [_pair_from_row(row) for row in rows]


def reset_invalid_pair_flags(scan_id):
    """
    Clear the invalid flag for all the stored event pairs of a scan.

    :param scan_id: scan whose pairs are updated
    :type scan_id: int
    :return: number of pair rows changed
    :rtype: int
    """
    conn = get_db_connection(initdb=False)
    try:
        cursor = conn.cursor()
        try:
            execute_with_retry(
                lambda: cursor.execute(
                    f'UPDATE {EVENT_PAIRS_TABLE} SET invalid = 0 '
                    'WHERE invalid != 0 AND scan_id = ?',
                    (int(scan_id),),
                ),
                'reset event pair invalid flags',
            )
            changed = cursor.rowcount
        except sqlite3.OperationalError as err:
            if _is_missing_pairs_table_error(err):
                return 0
            raise
        conn.commit()
    finally:
        conn.close()
    return changed


def count_invalid_pairs(scan_id):
    """
    Return the number of pairs flagged as invalid in a scan.

    :param scan_id: scan to inspect
    :type scan_id: int
    :return: number of invalid pairs
    :rtype: int
    """
    conn = get_db_connection(initdb=False)
    try:
        cursor = conn.cursor()
        try:
            row = cursor.execute(
                f'SELECT COUNT(*) FROM {EVENT_PAIRS_TABLE} '
                'WHERE invalid != 0 AND scan_id = ?',
                (int(scan_id),),
            ).fetchone()
        except sqlite3.OperationalError as err:
            if _is_missing_pairs_table_error(err):
                return 0
            raise
        return row[0]
    finally:
        conn.close()
