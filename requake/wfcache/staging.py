# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Staging of the waveform cache on node-local storage.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""
import logging
import os
import shutil
import sqlite3
import time
from collections import namedtuple
from contextlib import suppress
from pathlib import Path

from ..config import config
from .storage import (
    get_waveform_cache_db_path,
    reset_waveform_cache_path,
    set_cache_staged,
)

logger = logging.getLogger(__name__.rsplit('.', maxsplit=1)[-1])

# The staging directory may be node-local and shared by the jobs running
# on the node, so the name of the copy carries the process that made it.
STAGED_PREFIX = 'waveform_cache_'
STAGED_SUFFIX = '.sqlite'
# Rows copied back to the shared cache per transaction.
MERGE_BATCH_ROWS = 100

CacheStaging = namedtuple(
    'CacheStaging', 'staged_path canonical_path since_ns'
)


def _format_size(nbytes):
    """Return a short human-readable file size."""
    if nbytes >= 1024 ** 3:
        return f'{nbytes / 1024 ** 3:.1f} GiB'
    if nbytes >= 1024 ** 2:
        return f'{nbytes / 1024 ** 2:.1f} MiB'
    return f'{nbytes / 1024:.0f} KiB'


def _staged_path(stage_dir):
    """Return the staging path owned by this process."""
    return Path(str(stage_dir)) / (
        f'{STAGED_PREFIX}{os.getpid()}{STAGED_SUFFIX}'
    )


def _prune_stale_copies(stage_dir):
    """Remove the staged copies left by processes that no longer exist."""
    pattern = f'{STAGED_PREFIX}*{STAGED_SUFFIX}'
    for path in Path(str(stage_dir)).glob(pattern):
        pid_text = path.name[len(STAGED_PREFIX):-len(STAGED_SUFFIX)]
        try:
            pid = int(pid_text)
        except ValueError:
            continue
        if pid == os.getpid():
            continue
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            for part in ('', '-wal', '-shm'):
                with suppress(OSError):
                    Path(f'{path}{part}').unlink()
        except OSError:
            continue


def _copy_cache(source, staged):
    """Copy the cache database and its journal to *staged*."""
    staged.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ('', '-wal', '-shm'):
        with suppress(OSError):
            Path(f'{staged}{suffix}').unlink()
    needed = source.stat().st_size
    wal = Path(f'{source}-wal')
    if wal.exists():
        needed += wal.stat().st_size
    free = shutil.disk_usage(staged.parent).free
    if free < needed:
        raise OSError(
            f'{_format_size(free)} free, {_format_size(needed)} needed'
        )
    shutil.copyfile(source, staged)
    if wal.exists():
        shutil.copyfile(wal, f'{staged}-wal')
    _checkpoint_copy(staged)


def _checkpoint_copy(staged):
    """
    Fold the journal of a staged copy into the copy itself.

    The scan reads the copy without locking, and a reader in that mode
    ignores the journal: whatever is left in it has to reach the copy
    before the workers open it.
    """
    try:
        conn = sqlite3.connect(str(staged))
        try:
            conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as err:
        logger.warning(
            f'[rq:wfcache] Cannot checkpoint the staged cache: {err}'
        )


def stage_cache_for_scan():
    """
    Copy the waveform cache to the staging directory and use the copy.

    A scan reads the cache for nearly every pair, and each SQLite read
    lock on a shared filesystem costs far more than the read itself.
    When ``catalog_waveform_disk_cache_stage_dir`` is set, the scan works
    on a node-local copy of the cache and merges back the rows it writes
    (see :func:`merge_staged_cache`).

    :return: staging description, or ``None`` when nothing was staged
    :rtype: CacheStaging or None
    """
    stage_dir = config.get('catalog_waveform_disk_cache_stage_dir')
    canonical = get_waveform_cache_db_path()
    if not stage_dir or canonical is None:
        return None
    canonical_path = Path(canonical)
    staged_path = _staged_path(stage_dir)
    with suppress(OSError):
        if staged_path.resolve() == canonical_path.resolve():
            return None
    if not canonical_path.exists():
        logger.warning(
            f'[rq:wfcache] Cannot stage the waveform cache: '
            f'{canonical_path} does not exist'
        )
        return None
    since_ns = time.time_ns()
    _prune_stale_copies(stage_dir)
    try:
        _copy_cache(canonical_path, staged_path)
    except OSError as err:
        logger.warning(
            f'[rq:wfcache] Cannot stage the waveform cache in '
            f'{staged_path}: {err}. The scan will read {canonical_path} '
            'directly, which is much slower on a shared filesystem.'
        )
        return None
    config['catalog_waveform_disk_cache_path'] = str(staged_path)
    reset_waveform_cache_path()
    set_cache_staged(True)
    logger.info(
        f'[rq:wfcache] Waveform cache staged in {staged_path} '
        f'({_format_size(staged_path.stat().st_size)})'
    )
    return CacheStaging(str(staged_path), str(canonical_path), since_ns)


def _merge_table(src, dst, select_sql, insert_sql, since_ns):
    """Copy the rows selected by *select_sql* from src to dst."""
    rows = src.execute(select_sql, (int(since_ns),))
    copied = 0
    while True:
        batch = rows.fetchmany(MERGE_BATCH_ROWS)
        if not batch:
            break
        dst.executemany(insert_sql, [tuple(row) for row in batch])
        dst.commit()
        copied += len(batch)
    return copied


def merge_staged_cache(staging):
    """
    Merge back into the shared cache the rows written during the scan.

    Only the rows created after the cache was staged are copied, so the
    merge stays cheap however large the cache is.  The staged file is
    removed once the merge succeeds, and kept otherwise.

    :param staging: the description returned by :func:`stage_cache_for_scan`
    :type staging: CacheStaging
    """
    staged_path = Path(staging.staged_path)
    if not staged_path.exists():
        return
    try:
        src = sqlite3.connect(f'file:{staged_path}?mode=ro', uri=True)
        dst = sqlite3.connect(staging.canonical_path, timeout=30.0)
        try:
            dst.execute('PRAGMA busy_timeout=30000')
            n_waveforms = _merge_table(
                src, dst,
                '''
                SELECT evid, trace_id, start_time_ns, end_time_ns,
                    sampling_rate, npts, data_blob, created_at_ns,
                    accessed_at_ns
                FROM waveform_cache
                WHERE created_at_ns >= ?
                ''',
                '''
                INSERT OR IGNORE INTO waveform_cache (
                    evid, trace_id, start_time_ns, end_time_ns,
                    sampling_rate, npts, data_blob, created_at_ns,
                    accessed_at_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''',
                staging.since_ns,
            )
            n_failures = _merge_table(
                src, dst,
                '''
                SELECT evid, trace_id, start_time_ns, end_time_ns,
                    retry_count, max_retries, last_error, first_failure_ns,
                    last_failure_ns, next_retry_after_ns
                FROM waveform_failures
                WHERE last_failure_ns >= ?
                ''',
                '''
                INSERT OR REPLACE INTO waveform_failures (
                    evid, trace_id, start_time_ns, end_time_ns,
                    retry_count, max_retries, last_error, first_failure_ns,
                    last_failure_ns, next_retry_after_ns
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''',
                staging.since_ns,
            )
        finally:
            src.close()
            dst.close()
    except (OSError, sqlite3.Error) as err:
        logger.warning(
            f'[rq:wfcache] Unable to merge {staged_path} back into '
            f'{staging.canonical_path}: {err}. '
            'The staged cache is left in place.'
        )
        return
    logger.info(
        f'[rq:wfcache] Merged the staged cache back into '
        f'{staging.canonical_path}: {n_waveforms:n} waveforms, '
        f'{n_failures:n} failures'
    )
    for suffix in ('', '-wal', '-shm'):
        with suppress(OSError):
            Path(f'{staged_path}{suffix}').unlink()
