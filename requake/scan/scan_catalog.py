# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Catalog-based repeater scan for Requake.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""
import sys
import time
import logging
import contextlib
from concurrent.futures.process import BrokenProcessPool
from ..config import (
    config,
    rq_exit,
)
from ..config.utils import format_duration
from ..config.run_params import (
    parameters_digest,
    parameters_json,
    scan_parameters,
)
from ..database.catalogs import CatalogNotFoundError, resolve_catalog_id
from ..database.db import display_db_path
from ..database.scans import (
    SCAN_STATUS_COMPLETE,
    SCAN_STATUS_FAILED,
    ScanNotFoundError,
    create_scan,
    find_scan_by_hash,
    finish_scan,
    read_scan,
    reset_scan,
)
from ..catalog import fix_non_locatable_events, read_stored_catalog
from ..database.pairs import write_pair_records
from ..database.trace_metadata import store_trace_metadata_from_inventory
from ..wfcache import merge_staged_cache, stage_cache_for_scan
from ..waveforms import (
    load_inventory,
    NoMetadataError, MetadataMismatchError,
)
from .scan_catalog_pair_list import (
    PAIR_LIST_LEGACY_VERSION,
    build_pair_list,
    pair_list_size,
    load_pair_list,
    open_compact_pair_list,
    open_pair_list,
    pair_list_dir,
    read_cursor,
    remove_pair_list,
    write_pair_list,
)
from .scan_catalog_results import (
    hand_over_leftover,
    has_results,
    import_pending_results,
    pending_files,
    reconcile_results,
    remove_results,
)
from .scan_catalog_pairs import (
    build_valid_pair_indices,
    load_existing_pair_ids,
    log_pair_grouping_stats,
    mask_existing_pair_indices,
    spatial_order_indices,
)
from .scan_catalog_helpers import (
    log_memory_usage,
    resolve_scan_catalog_nprocs,
)
from .slurm_diagnostics import slurm_get_context, slurm_log_runtime_context
from .scan_catalog_workers import (
    process_valid_pair_indices,
)

logger = logging.getLogger('scan_catalog')


def _ask_scan_action(scan_row):
    """Ask the user what to do with an existing identical scan."""
    args = config.args
    scan_id = int(scan_row['scan_id'])
    if args.force:
        return 'replace'
    if args.force_continue:
        return 'continue'
    message = (
        f'[rq:scan] A scan with the same parameters already exists '
        f'as scan {scan_id} on catalog {int(scan_row["catalog_id"])}.'
    )
    choice_help = (
        '[rq:scan] You can replace it, continue it, or add a new scan.'
    )
    if not sys.stdin.isatty():
        logger.error(message)
        logger.error(
            '[rq:scan] Cannot prompt in non-interactive mode. '
            'Use --force to replace it, --resume to resume it, '
            'or --scan-id with a new scan id to add a new scan.'
        )
        rq_exit(1)
    logger.warning(message)
    logger.warning(choice_help)
    prompt = (
        'Choose action: [r]eplace, [c]ontinue, [n]ew, [a]bort '
        '(default: abort): '
    )
    choices = {
        'r': 'replace',
        'replace': 'replace',
        'c': 'continue',
        'continue': 'continue',
        'n': 'new',
        'new': 'new',
        'a': 'abort',
        'abort': 'abort',
    }
    while True:
        answer = input(prompt).strip().lower()
        if not answer:
            return 'abort'
        action = choices.get(answer)
        if action is not None:
            return action
        print('Invalid choice. Please type r, c, n, or a.')


def _order_catalog_spatially(catalog):
    """
    Reorder the catalog to improve waveform-cache locality.

    Events are visited along a Z-order curve instead of the origin-time
    order, so that the events around the one being processed stay in
    the per-worker in-memory cache.  The set of event pairs, and hence
    the scan result, is unchanged.
    """
    search_range = config.get('catalog_search_range', 0) or 0
    if float(search_range) <= 0:
        logger.info(
            '[rq:scan] Catalog left in origin-time order: '
            'catalog_search_range is not positive'
        )
        return
    if not bool(config.get('catalog_scan_spatial_order', True)):
        logger.info('[rq:scan] Spatial catalog ordering disabled')
        return
    t_start = time.monotonic()
    order = spatial_order_indices(catalog)
    if order is None:
        logger.info(
            '[rq:scan] Catalog left in origin-time order: '
            'coordinates are not usable for spatial ordering'
        )
        return
    catalog[:] = [catalog[idx] for idx in order]
    order_dt = time.monotonic() - t_start
    logger.info(
        f'[rq:scan] Catalog reordered along a spatial curve '
        f'in {format_duration(order_dt)}, to keep neighbouring events '
        f'together in the waveform cache'
    )


def _scan_is_complete(scan_id):
    """Return True when a scan already ran to completion."""
    try:
        row = read_scan(scan_id)
    except Exception:  # pylint: disable=broad-except
        return False
    return row is not None and row['status'] == SCAN_STATUS_COMPLETE


def _stored_pair_count(scan_id):
    """Return the number of pairs recorded as stored for a scan."""
    try:
        row = read_scan(scan_id)
    except Exception:  # pylint: disable=broad-except
        return None
    value = row['npairs_stored'] if row is not None else None
    return None if value is None else int(value)


def _pair_list_from_disk(catalog, scan_id, catalog_id, params_hash):
    """
    Return the pair list of a scan, building it when needed.

    The list is built once and kept on disk: a scan of a large catalog
    holds billions of pairs, which are slow to build and cannot stay in
    memory together with the workers.

    :return: pair array (a memory map when it comes from disk), number of
        pairs and whether the pairs came from disk
    :rtype: tuple
    """
    nevents = len(catalog)
    meta, pair_idx = load_pair_list(
        scan_id,
        catalog_id=catalog_id,
        params_hash=params_hash,
        nevents=nevents,
    )
    if meta is not None:
        npairs = int(meta['npairs'])
        logger.info(
            f'[rq:scan] Reusing the pair list of scan {scan_id}: '
            f'{npairs:n} pairs in {pair_list_size(meta) / 2 ** 30:.1f} GiB'
        )
        return pair_idx, npairs, True
    logger.info(
        '[rq:scan] Building valid event pairs...'
    )
    meta = build_pair_list(
        catalog,
        scan_id,
        catalog_id=catalog_id,
        params_hash=params_hash,
    )
    npairs = int(meta['npairs'])
    if meta.get('version') == PAIR_LIST_LEGACY_VERSION:
        return open_pair_list(scan_id, npairs), npairs, False
    return open_compact_pair_list(scan_id, npairs), npairs, False


def _mask_legacy_pairs(
    catalog, scan_id, catalog_id, params_hash, valid_pair_idx, nevents,
):
    """
    Drop the pairs already stored, for a scan without a pair list.

    Scans started before the pair list was written to disk have no
    cursor, so the pairs to skip are looked up in the database.  The
    remaining ones are stored on disk, so that the next restart resumes
    from a cursor instead of scanning the pair table.

    :return: pairs left to process, their number and the number of
        pairs dropped
    :rtype: tuple
    """
    logger.info(
        '[rq:scan] Continue-scan mode: loading existing pairs '
        'for pre-processing mask'
    )
    t_resume_filter_start = time.monotonic()
    existing_pair_ids = load_existing_pair_ids(catalog, scan_id)
    valid_pair_idx, skipped_npairs = mask_existing_pair_indices(
        valid_pair_idx,
        existing_pair_ids,
        nevents,
    )
    # Free the pair-ID set immediately after masking: it can be large
    # and would otherwise stay in scope for the whole processing phase.
    del existing_pair_ids
    resume_filter_dt = time.monotonic() - t_resume_filter_start
    logger.info(
        f'[rq:scan] Loading existing pair IDs and applying mask '
        f'completed in {format_duration(resume_filter_dt)}'
    )
    write_pair_list(
        valid_pair_idx, scan_id, catalog_id, params_hash, nevents,
    )
    del valid_pair_idx
    pair_idx, npairs, _ = _pair_list_from_disk(
        catalog, scan_id, catalog_id, params_hash,
    )
    return pair_idx, npairs, skipped_npairs


def _process_pairs(
    catalog, scan_id, continue_scan=False, slurm_context=None,
    catalog_id=None, params_hash=None,
):
    """Process event pairs.

    :return: number of analyzed pairs and number of skipped pairs
    :rtype: tuple
    """
    if continue_scan and _scan_is_complete(scan_id):
        logger.info(
            f'[rq:scan] Scan {scan_id} is already complete: nothing to do'
        )
        return 0, 0
    if not continue_scan:
        write_pair_records([], scan_id, append=False)
    # Ensure inventory is loaded in the parent process before parent-side
    # writes, so trace_metadata rows keep full interval metadata in
    # parallel mode as in serial mode.
    try:
        load_inventory()
    except (NoMetadataError, MetadataMismatchError) as msg:
        logger.error(msg)
        rq_exit(1)
    # Write trace metadata immediately after tables are created so that
    # the DB is populated even when no pairs are found (e.g. all
    # waveform fetches fail).  Uses the inventory already in config.
    trace_ids = (
        [config.args.traceid]
        if getattr(config.args, 'traceid', None) is not None
        else list(config.catalog_trace_id)
    )
    store_trace_metadata_from_inventory(trace_ids, scan_id)
    nevents = len(catalog)
    initial_npairs = nevents * (nevents - 1) // 2
    on_disk = pair_list_dir(scan_id) is not None
    t_grouping_start = time.monotonic()
    reused = False
    if on_disk:
        valid_pair_idx, candidate_npairs, reused = _pair_list_from_disk(
            catalog, scan_id, catalog_id, params_hash,
        )
    else:
        logger.info('[rq:scan] Building valid event pairs...')
        valid_pair_idx = build_valid_pair_indices(catalog)
        candidate_npairs = len(valid_pair_idx)
    grouping_dt = time.monotonic() - t_grouping_start
    logger.info(
        f'[rq:scan] Valid-pair spatial grouping '
        f'completed in {format_duration(grouping_dt)}'
    )
    leftover = continue_scan and (
        has_results(scan_id) or pending_files(scan_id)
    )
    if leftover and _import_in_background():
        # A restart should not sit on the results of the previous run:
        # the importer loads them while this run analyzes new pairs.
        hand_over_leftover(scan_id)
    elif leftover:
        # A previous run left results on disk: they are already counted
        # by the cursor, so they have to reach the database before the
        # scan decides what is left to do.
        import_pending_results(scan_id, catalog)
    skipped_npairs = 0
    stored_npairs = _stored_pair_count(scan_id) if continue_scan else None
    needs_mask = continue_scan and not reused and on_disk
    complete = stored_npairs is not None and (
        stored_npairs >= candidate_npairs
    )
    if needs_mask and not complete:
        valid_pair_idx, candidate_npairs, skipped_npairs = (
            _mask_legacy_pairs(
                catalog, scan_id, catalog_id, params_hash,
                valid_pair_idx, nevents,
            )
        )
    start_index = 0
    if continue_scan and on_disk:
        reconcile_results(scan_id)
        start_index = read_cursor(scan_id)
    start_index = min(start_index, candidate_npairs)
    if start_index:
        logger.info(
            f'[rq:scan] Resuming at pair {start_index:n} of '
            f'{candidate_npairs:n}: the pairs before it are already '
            'in the database'
        )
    npairs = candidate_npairs - start_index
    total_valid_pairs = skipped_npairs + candidate_npairs
    nprocs = resolve_scan_catalog_nprocs(npairs, slurm_context or {})
    ratio = (
        candidate_npairs / initial_npairs if initial_npairs > 0 else 0.0
    )
    logger.info(f'[rq:scan] Initial pairs: {initial_npairs:n}')
    logger.info(f'[rq:scan] Candidate pairs: {candidate_npairs:n}')
    logger.info(f'[rq:scan] Final pairs: {npairs:n}')
    logger.info(f'[rq:scan] Pair ratio: {ratio:.6f} ({ratio:.2%})')
    log_pair_grouping_stats(valid_pair_idx)
    log_memory_usage(prefix='[parent before processing]')
    logger.info(
        f'[rq:scan] Processing {npairs:n} event pairs '
        f'({skipped_npairs + start_index:n}/{total_valid_pairs:n} '
        'already processed)'
    )
    analyzed_npairs = process_valid_pair_indices(
        catalog,
        valid_pair_idx,
        npairs,
        initial_processed=skipped_npairs + start_index,
        total_pairs=total_valid_pairs,
        nprocs=nprocs,
        slurm_context=slurm_context,
        scan_id=scan_id,
        start_index=start_index,
    )
    if skipped_npairs:
        logger.info(
            f'[rq:scan] Skipped {skipped_npairs:n} event pairs '
            f'already present in the database'
        )
    log_memory_usage(prefix='[parent after processing]')
    return analyzed_npairs, skipped_npairs


def _import_in_background():
    """Return whether the results are loaded while the scan runs."""
    return bool(config.get('catalog_scan_import_in_background', True))


def _select_scan_action(catalog_id, params_hash):
    """Return the scan id to use and whether to continue an existing scan."""
    args = config.args
    requested = getattr(args, 'scan_id', None)
    if requested is not None:
        try:
            read_scan(requested)
        except ScanNotFoundError as msg:
            logger.error(f'[rq:scan] {msg}')
            rq_exit(1)
        action = 'replace' if args.force else 'continue'
        return int(requested), action
    existing = find_scan_by_hash(params_hash, catalog_id=catalog_id)
    if existing is None:
        return None, 'new'
    return int(existing['scan_id']), _ask_scan_action(existing)


def scan_catalog():
    """Perform cross-correlation on catalog events."""
    slurm_context = slurm_get_context()
    slurm_log_runtime_context(slurm_context)
    try:
        catalog_id = resolve_catalog_id(
            getattr(config.args, 'catalog_id', None)
        )
    except CatalogNotFoundError as msg:
        logger.error(f'[rq:scan] {msg}')
        rq_exit(1)
    try:
        catalog = read_stored_catalog(catalog_id=catalog_id)
    except (ValueError, FileNotFoundError) as msg:
        logger.error(f'[rq:scan] {msg}')
        rq_exit(1)
    try:
        t_fix_start = time.monotonic()
        fix_non_locatable_events(catalog)
        fix_dt = time.monotonic() - t_fix_start
        if fix_dt > 1.0:
            logger.info(
                f'[rq:scan] Fixed non-locatable events in '
                f'{format_duration(fix_dt)}'
            )
    except MetadataMismatchError as msg:
        logger.error(f'[rq:scan] {msg}')
        rq_exit(1)
    nevents = len(catalog)
    if nevents < 2:
        logger.error(
            '[rq:scan] Not enough events in catalog. '
            'You need at least 2 events to run the scan.')
        rq_exit(1)
    logger.info(
        f'[rq:scan] {nevents:n} events read from catalog {catalog_id} '
        f'in db file {display_db_path()}'
    )
    _order_catalog_spatially(catalog)
    params = scan_parameters()
    params_hash = parameters_digest(params)
    scan_id, action = _select_scan_action(catalog_id, params_hash)
    if action == 'abort':
        logger.info('[rq:scan] Scan aborted by user')
        rq_exit(0)
    continue_scan = action == 'continue'
    if action == 'replace':
        reset_scan(
            scan_id,
            params_hash,
            parameters_json(params),
            nevents=nevents,
            label=getattr(config.args, 'label', None),
        )
        # A replacement scans every pair again, so the list it starts
        # from must be the full one and not the remainder of a resume.
        remove_pair_list(scan_id)
        remove_results(scan_id)
        logger.info(f'[rq:scan] Replacing scan {scan_id}')
    elif continue_scan:
        logger.info(f'[rq:scan] Continuing scan {scan_id}')
    else:
        scan_id = create_scan(
            catalog_id,
            params_hash,
            parameters_json(params),
            label=getattr(config.args, 'label', None),
            nevents=nevents,
        )
        logger.info(f'[rq:scan] Scan stored as scan {scan_id}')
    npairs = None
    skipped_npairs = None
    status = SCAN_STATUS_FAILED
    staging = stage_cache_for_scan()
    try:
        npairs, skipped_npairs = _process_pairs(
            catalog,
            scan_id,
            continue_scan=continue_scan,
            slurm_context=slurm_context,
            catalog_id=catalog_id,
            params_hash=params_hash,
        )
        status = SCAN_STATUS_COMPLETE
    except BrokenProcessPool as err:
        logger.error(
            '[rq:scan] Parallel scan stopped because a worker process '
            'terminated unexpectedly.'
        )
        logger.debug(f'Broken process pool details: {err}')
        rq_exit(1, abort=True)
    finally:
        with contextlib.suppress(Exception):
            stored = None if npairs is None else npairs + skipped_npairs
            finish_scan(
                scan_id,
                npairs_stored=stored,
                npairs_analyzed=npairs,
                status=status,
            )
        if staging is not None:
            with contextlib.suppress(Exception):
                merge_staged_cache(staging)
        if status == SCAN_STATUS_COMPLETE and not config.get(
            'catalog_scan_keep_pair_list', False
        ):
            # The scan is done: nothing will resume it, and the list of
            # pairs of a large catalog takes tens of gigabytes.
            remove_pair_list(scan_id)
        if status == SCAN_STATUS_COMPLETE:
            remove_results(scan_id)
    logger.info(f'[rq:scan] Processed {npairs:n} event pairs')
    logger.info(
        f'[rq:scan] Done! Scan {scan_id} written to: {display_db_path()}'
    )
