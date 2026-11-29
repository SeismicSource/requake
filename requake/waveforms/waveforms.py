# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Functions for fetching and processing waveforms.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""
import logging
from pathlib import Path
import numpy as np
from obspy import read
from obspy import Stream, UTCDateTime
from obspy.geodetics import gps2dist_azimuth, locations2degrees
from obspy.clients.fdsn.header import FDSNException, FDSNNoDataException
from scipy.stats import median_abs_deviation
from ..config import config, rq_exit
from ..wfcache import (
    clear_waveform_failure,
    read_cache_meta,
    read_waveform_from_cache,
    register_waveform_failure,
    should_skip_waveform_download,
    write_waveform_to_cache,
)
from .station_metadata import get_traceid_coords, MetadataMismatchError
from .arrivals import get_arrivals
logger = logging.getLogger(__name__.rsplit('.', maxsplit=1)[-1])


WAVEFORM_CACHE_STATS = {
    'disk_cache_hits': 0,
    'disk_cache_misses': 0,
    'disk_cache_writes': 0,
    'disk_cache_read_errors': 0,
    'disk_cache_write_errors': 0,
}


class NoWaveformError(Exception):
    """Exception raised for missing waveform data."""


def _error_message(err):
    """Return a robust one-line message for any exception."""
    try:
        message = str(err)
    except Exception as str_err:  # pylint: disable=broad-except
        err_type = type(err).__name__
        str_err_type = type(str_err).__name__
        return (
            f'Unable to format {err_type} message '
            f'({str_err_type} raised while converting to string).'
        )
    return message.replace('\n', ' ')


def _increment_waveform_cache_stat(stat_name):
    """Increment a waveform cache statistic."""
    WAVEFORM_CACHE_STATS[stat_name] += 1


def get_waveform_cache_stats():
    """Return global waveform disk-cache statistics."""
    return dict(WAVEFORM_CACHE_STATS)


def _read_waveform_from_disk_cache(evid, traceid, starttime, endtime):
    """Read a waveform window from persistent cache when available."""
    import time as _time
    t_start = _time.monotonic()
    try:
        tr = read_waveform_from_cache(evid, traceid, starttime, endtime)
    except Exception as err:  # pylint: disable=broad-except
        _increment_waveform_cache_stat('disk_cache_read_errors')
        logger.warning(
            'Ignoring unreadable waveform cache row '
            f'for {evid}/{traceid}: {err}'
        )
        return None
    dt = _time.monotonic() - t_start
    if dt > 5.0:
        logger.warning(
            '[rq:perf] Slow disk cache read: evid=%s traceid=%s '
            'dt=%.1fs hit=%s',
            evid, traceid, dt, tr is not None,
        )
    if tr is None:
        _increment_waveform_cache_stat('disk_cache_misses')
        return None
    _increment_waveform_cache_stat('disk_cache_hits')
    return tr


def _write_waveform_to_disk_cache(evid, traceid, starttime, endtime, tr):
    """Persist a waveform window to disk cache."""
    try:
        written = write_waveform_to_cache(
            evid, traceid, starttime, endtime, tr
        )
    except Exception as err:  # pylint: disable=broad-except
        _increment_waveform_cache_stat('disk_cache_write_errors')
        logger.warning(
            'Unable to write waveform cache row '
            f'for {evid}/{traceid}: {err}'
        )
        return False
    if written:
        _increment_waveform_cache_stat('disk_cache_writes')
    return written


def get_waveform_from_client(traceid, starttime, endtime):
    """
    Get a waveform from a FDSN or SDS client.

    The FDSN dataselect client is created lazily on first use to avoid
    unnecessary network I/O when waveforms come from the disk cache.

    :param traceid: trace id
    :type traceid: str
    :param starttime: start time
    :type starttime: obspy.UTCDateTime
    :param endtime: end time
    :type endtime: obspy.UTCDateTime

    :return: waveform trace
    :rtype: obspy.Trace
    """
    client = config.dataselect_client
    if client is None and config.event_data_path is None:
        # Lazy-init FDSN dataselect client
        from obspy.clients.fdsn import Client as FDSNClient
        client = FDSNClient(config.fdsn_dataselect_url)
        config.dataselect_client = client
        logger.info(
            'Connected to FDSN dataselect server: '
            f'{config.fdsn_dataselect_url}'
        )
    if client is None:
        raise NoWaveformError(
            'No dataselect_client defined in the config file')
    net, sta, loc, chan = traceid.split('.')
    try:
        st = client.get_waveforms(
            network=net, station=sta, location=loc, channel=chan,
            starttime=starttime, endtime=endtime
        )
    except FDSNNoDataException as err:
        msg = _error_message(err)
        raise NoWaveformError(
            f'No waveform data for trace id: {traceid} '
            f'between {starttime} and {endtime}\n'
            f'Error message: {msg}'
        ) from err
    # ObsPy FDSN client raises an AttributeError when a timeout occurs
    # (this is a bug in ObsPy)
    except AttributeError as err:
        msg = _error_message(err)
        raise NoWaveformError(
            f'Timeout occurred while trying '
            f'to get waveform data for trace id: {traceid} '
            f'between {starttime} and {endtime}\n'
            f'Error message: {msg}'
        ) from err
    except FDSNException as err:
        msg = _error_message(err)
        raise NoWaveformError(
            f'Unable to get waveform data for trace id: {traceid} '
            f'between {starttime} and {endtime}\n'
            f'Error message: {msg}'
        ) from err
    # webservices sometimes return longer traces: trim to be sure
    st.trim(starttime=starttime, endtime=endtime)
    st.merge(fill_value='interpolate')
    if not st:
        raise NoWaveformError(
            f'No waveform data for trace id: {traceid} '
            f'between {starttime} and {endtime}'
        )
    return st[0]


def _get_arrivals_and_distance(
        trace_lat, trace_lon, ev_lat, ev_lon, ev_depth, orig_time):
    """
    Get arrivals and distance for a given trace and event.

    :param trace_lat: latitude of the trace
    :type trace_lat: float
    :param trace_lon: longitude of the trace
    :type trace_lon: float
    :param ev_lat: latitude of the event
    :type ev_lat: float
    :param ev_lon: longitude of the event
    :type ev_lon: float
    :param ev_depth: depth of the event
    :type ev_depth: float
    :param orig_time: origin time of the event
    :type orig_time: obspy.UTCDateTime

    :return: P and S arrivals and distance
    :rtype: tuple of obspy.taup.Arrival, obspy.taup.Arrival, float, float
    """
    try:
        p_arrival, s_arrival, distance, dist_deg = get_arrivals(
            trace_lat, trace_lon, ev_lat, ev_lon, ev_depth)
    except Exception as err:  # pylint: disable=broad-except
        # Here we catch a broad exception because get_arrivals can raise
        # different types of exceptions
        raise ValueError(err) from err
    p_arrival_time = orig_time + p_arrival.time  # pylint: disable=no-member
    s_arrival_time = orig_time + s_arrival.time  # pylint: disable=no-member
    return p_arrival_time, s_arrival_time, distance, dist_deg


def _get_event_waveform_from_client(
    evid, traceid, p_arrival_time, orig_time=None
):
    """
    Get a waveform for a given event and trace id via a waveform client.

    :param evid: event id
    :type evid: str
    :param traceid: trace id
    :type traceid: str
    :param p_arrival_time: P arrival time
    :type p_arrival_time: obspy.UTCDateTime
    :param orig_time: event origin time (needed for standardized windows)
    :type orig_time: obspy.UTCDateTime or None

    :return: waveform trace
    :rtype: obspy.Trace

    :raises NoWaveformError: if no waveform data is available
    """
    # When standardized offsets have been persisted by a prefetch run,
    # use them to produce cache keys identical to those written by the
    # prefetcher.  Otherwise fall back to per-event arrival computation.
    if orig_time is not None:
        tp_min_s = read_cache_meta(f'tp_min_{traceid}')
        tp_max_s = read_cache_meta(f'tp_max_{traceid}')
    else:
        tp_min_s = tp_max_s = None
    pre_p = config.cc_pre_P
    trace_length = config.cc_trace_length
    if tp_min_s is not None and tp_max_s is not None:
        # Standardized offsets (from wfcache_prefetch) are raw P-arrival
        # travel times.  Apply the same padding used by _build_prefetch_request
        # so that cache keys match the windows stored during prefetch.
        t0 = orig_time + float(tp_min_s) - pre_p
        t1 = orig_time + float(tp_max_s) + trace_length
    else:
        t0 = p_arrival_time - pre_p
        t1 = t0 + trace_length
    # Three-tier decision for each waveform request:
    # 1. Positive cache hit  → return immediately.
    # 2. Negative cache hit  → skip (backoff / retry-limit logic).
    # 3. require_prefetch    → silent skip: when enabled, absence
    #    from both caches means the prefetch already tried and
    #    failed, so a live request would be wasted.
    # 4. Otherwise            → live HTTP fetch.
    tr = _read_waveform_from_disk_cache(evid, traceid, t0, t1)
    if tr is not None:
        return tr
    skip_download, skip_reason = should_skip_waveform_download(
        evid,
        traceid,
        t0,
        t1,
    )
    if skip_download:
        raise NoWaveformError(
            f'Skipping download for event {evid} and trace_id {traceid}: '
            f'{skip_reason}'
        )
    # If user configured to require prefetch, silenty skip with an empty
    # NoWaveformError.
    require_prefetch = bool(
        getattr(config, 'catalog_waveform_require_prefetch', False)
    )
    if require_prefetch:
        raise NoWaveformError()
    logger.warning(
        '[rq:perf] Live FDSN fetch: evid=%s traceid=%s '
        't0=%s t1=%s',
        evid, traceid, t0, t1,
    )
    try:
        tr = get_waveform_from_client(traceid, t0, t1)
    except NoWaveformError as err:
        try:
            register_waveform_failure(
                evid,
                traceid,
                t0,
                t1,
                _error_message(err),
            )
        except Exception as cache_err:  # pylint: disable=broad-except
            logger.warning(
                'Unable to update waveform failure cache: '
                f'{_error_message(cache_err)}'
            )
        msg = _error_message(err)
        raise NoWaveformError(
            f'Unable to get waveform data for event {evid} '
            f'and trace_id {traceid}. '
            'Skipping event.\n'
            f'Error message: {msg}'
        ) from err
    try:
        clear_waveform_failure(evid, traceid, t0, t1)
    except Exception as cache_err:  # pylint: disable=broad-except
        logger.warning(
            'Unable to clear waveform failure cache: '
            f'{_error_message(cache_err)}'
        )
    _write_waveform_to_disk_cache(evid, traceid, t0, t1, tr)
    return tr


def _get_event_waveform_from_event_data_path(evid, traceid):
    """
    Get a waveform for an event by selecting a pre-cut local trace.

    :param evid: event id
    :type evid: str
    :param traceid: trace id
    :type traceid: str

    :return: waveform trace
    :rtype: obspy.Trace

    :raises NoWaveformError: if no waveform data is available
    """
    event_data_path = config.event_data_path
    if event_data_path is None:
        raise NoWaveformError('No event_data_path defined in the config file.')
    event_data_path = Path(event_data_path)
    if not event_data_path.exists():
        raise NoWaveformError(
            f'Event data path "{event_data_path}" does not exist.'
        )
    event_dir = next(
        (subdir for subdir in event_data_path.iterdir()
            if evid in subdir.name),
        None)
    if event_dir is None:
        raise NoWaveformError(
            f'No waveform data for event {evid} in "{event_data_path}."'
        )
    net, sta, loc, chan = traceid.split('.')
    # replace '@@' with an empty network code
    net = net if net != '@@' else ''
    # if station name contains an underscore or a dot, replace it with a jolly
    # character (question mark)
    sta = sta.replace('_', '?').replace('.', '?')
    # an empty channel means all channels, replace with a wildcard
    if chan == '':
        chan = '*'
    st = read(event_dir / '*').select(
        network=net, station=sta, location=loc, channel=chan)
    if not st:
        raise NoWaveformError(
            f'No waveform data for trace id: {traceid} in "{event_dir}."'
        )
    return st[0]


def _trim_to_cc_window(trace, pre_margin=0.0, post_margin=0.0):
    """
    Trim a trace to the cross-correlation window around its P arrival.

    The window starts ``cc_pre_P`` seconds before the theoretical P
    arrival and lasts ``cc_trace_length`` seconds, as defined in the
    scan configuration. Waveform caches can store longer windows, shared
    by several events, so the trace is trimmed here to make the
    cross-correlation and the plots use the same window as the scan.

    :param trace: trace to trim
    :type trace: obspy.Trace
    :param pre_margin: extra seconds of data kept before the window
        start. When the data do not extend that far back, the missing
        samples are filled with the trace mean, so that the P arrival
        keeps the same position in every trace.
    :type pre_margin: float
    :param post_margin: extra seconds of data kept after the window
        end, so that the family plots can show more signal when
        de-zoomed
    :type post_margin: float

    :return: trimmed trace
    :rtype: obspy.Trace

    :raises NoWaveformError: if the trace has no data in the window
    """
    cc_start = trace.stats.P_arrival_time - config.cc_pre_P
    t0 = cc_start - pre_margin
    t1 = cc_start + config.cc_trace_length + post_margin
    tr = trace.copy().trim(t0, t1)
    if tr.stats.npts == 0:
        raise NoWaveformError(
            f'No waveform data for trace id: {trace.id} '
            f'between {t0} and {t1}'
        )
    # remember the cross-correlation window, which stays fixed when the
    # trace is shifted during the alignment and can be narrower than
    # the trace when margins are kept for the plots
    tr.stats.cc_window_start = cc_start
    tr.stats.cc_window_end = cc_start + config.cc_trace_length
    if pre_margin and tr.stats.starttime > t0:
        # The data do not reach the requested window start: pad the
        # trace with its mean, which does not ring when filtered
        pad = int(round(
            (tr.stats.starttime - t0) * tr.stats.sampling_rate))
        if pad > 0:
            fill = float(np.mean(trace.data))
            tr.data = np.concatenate(
                (np.full(pad, fill, dtype=float), tr.data))
            tr.stats.starttime = tr.stats.starttime - pad * tr.stats.delta
    return tr


def get_event_waveform(ev, pre_margin=0.0, post_margin=0.0):
    """
    Get waveform for an event using the configured or requested trace id.

    :param ev: an event
    :type ev: RequakeEvent
    :param pre_margin: extra seconds of data kept before the
        cross-correlation window, used by the family plots
    :type pre_margin: float
    :param post_margin: extra seconds of data kept after the
        cross-correlation window, used by the family plots
    :type post_margin: float

    :return: waveform trace
    :rtype: obspy.Trace

    :raises NoWaveformError: if no waveform data is available
    """
    # Early exit: if this (evid, trace_id) pair has already exhausted
    # its retry budget in the persistent negative cache, skip
    # immediately without any I/O.
    from ..wfcache import has_exhausted_failure
    if ev.trace_id and has_exhausted_failure(ev.evid, ev.trace_id):
        raise NoWaveformError(
            f'Skipping event {ev.evid} / {ev.trace_id} '
            '- persistent negative cache'
        )
    evid = ev.evid
    ev_lat = ev.lat
    ev_lon = ev.lon
    # avoid negative depths
    ev_depth = max(ev.depth, 0)
    orig_time = ev.orig_time
    mag = ev.mag
    mag_type = ev.mag_type
    traceid = (
        ev.trace_id if config.args.traceid is None
        else config.args.traceid
    )
    try:
        traceid_coords = get_traceid_coords(orig_time)
    except MetadataMismatchError as err:
        msg = _error_message(err)
        raise NoWaveformError(
            f'Unable to get waveform data for event {evid} '
            f'and trace_id {traceid}. '
            'Skipping event.\n'
            f'Error message: {msg}'
        ) from err
    try:
        coords = traceid_coords[traceid]
    except KeyError as err:
        msg = _error_message(err)
        raise NoWaveformError(
            f'No metadata for trace_id {traceid} '
            'in the metadata file. Skipping event.\n'
            f'Error message: {msg}'
        ) from err
    trace_lat = coords['latitude']
    trace_lon = coords['longitude']
    try:
        p_arrival_time, s_arrival_time, distance, dist_deg =\
            _get_arrivals_and_distance(
                trace_lat, trace_lon, ev_lat, ev_lon, ev_depth, orig_time)
    except ValueError as err:
        msg = _error_message(err)
        raise NoWaveformError(
            f'Unable to compute arrival times for event {evid} '
            f'and trace_id {traceid}. '
            'Skipping event.\n'
            f'Error message: {msg}'
        ) from err
    waveform_errors = []
    try:
        tr = _get_event_waveform_from_event_data_path(evid, traceid)
    except NoWaveformError as err1:
        waveform_errors.append(str(err1))
        try:
            tr = _get_event_waveform_from_client(
                evid, traceid, p_arrival_time, orig_time)
        except NoWaveformError as err2:
            waveform_errors.append(str(err2))
            msg = ' '.join(waveform_errors)
            raise NoWaveformError(
                f'Unable to get waveform data for event {evid} '
                f'and trace_id {traceid}. '
                'Skipping event.\n'
                f'Error messages: {msg}'
            ) from err2
    tr_stats = {
        'evid': evid,
        'ev_lat': ev_lat,
        'ev_lon': ev_lon,
        'ev_depth': ev_depth,
        'orig_time': orig_time,
        'mag': mag,
        'mag_type': mag_type,
        'coords': coords,
        'dist_deg': dist_deg,
        'distance': distance,
        'P_arrival_time': p_arrival_time,
        'S_arrival_time': s_arrival_time
    }
    tr.stats.update(tr_stats)
    return _trim_to_cc_window(tr, pre_margin, post_margin)


def process_waveforms(tr_or_st):
    """
    Demean and filter a waveform trace or stream.

    :param tr_or_st: waveform stream or trace
    :type tr_or_st: obspy.Stream or obspy.Trace

    :return: processed waveform stream or trace
    :rtype: obspy.Stream or obspy.Trace
    """
    tr_or_st = tr_or_st.copy()
    tr_or_st.detrend(type='demean')
    tr_or_st.taper(max_percentage=0.05, type='cosine')
    freq_min = (
        config.args.freq_band[0] if getattr(config.args, 'freq_band', None)
        else config.cc_freq_min
    )
    freq_max = (
        config.args.freq_band[1] if getattr(config.args, 'freq_band', None)
        else config.cc_freq_max
    )
    tr_or_st.filter(
        type='bandpass',
        freqmin=freq_min,
        freqmax=freq_max)
    if isinstance(tr_or_st, Stream):
        for tr in tr_or_st:
            tr.stats.freq_min = freq_min
            tr.stats.freq_max = freq_max
    else:
        tr_or_st.stats.freq_min = freq_min
        tr_or_st.stats.freq_max = freq_max
    return tr_or_st


def cc_waveform_pair(tr1, tr2, mode='events', processed=False):
    """
    Perform cross-correlation.

    :param tr1: first trace
    :param tr2: second trace
    :param mode: ``'events'``, ``'scan'`` or any other value used by the
        callers
    :param processed: when ``True``, the traces are already demeaned and
        filtered, and are not processed again
    """
    # Lazy import: importing obspy.signal pulls in matplotlib through
    # obspy.signal.spectral_estimation, which is unneeded for commands
    # that do not cross-correlate waveforms (e.g. print_families).
    # pylint: disable=import-outside-toplevel
    from obspy.signal.cross_correlation import correlate, xcorr_max
    dt1 = tr1.stats.delta
    dt2 = tr2.stats.delta
    if dt1 != dt2:
        if mode == 'events':
            evid1 = tr1.stats.evid
            evid2 = tr2.stats.evid
            logger.warning(
                f'{evid1} {evid2} - '
                'The two traces have a different sampling interval. '
                'Skipping pair.'
            )
        elif mode == 'scan':
            logger.error(
                'The two traces have a different sampling interval.')
            rq_exit(1)
    if not processed:
        tr1 = process_waveforms(tr1)
        tr2 = process_waveforms(tr2)
    shift = int(config.cc_max_shift / dt1)
    cc = correlate(tr1, tr2, shift)
    abs_max = bool(config.cc_allow_negative)
    lag, cc_max = xcorr_max(cc, abs_max)
    lag_sec = lag * dt1
    if mode != 'scan':
        return lag, lag_sec, cc_max
    # compute median absolute deviation for the non-zero portion of cc
    cc_mad = median_abs_deviation(cc[np.abs(cc) > 1e-5])
    return lag, lag_sec, cc_max, cc_mad


def _cc_window_copy(trace):
    """
    Return a copy of a trace restricted to its cross-correlation window.

    The window is stored in the ``cc_window_start`` and ``cc_window_end``
    stats when the trace is trimmed. It stays fixed when the trace is
    shifted during the alignment, and it can be narrower than the trace
    when extra data are kept for the plots.

    :param trace: trace to copy
    :type trace: obspy.Trace
    :return: copy of the trace, restricted to the window
    :rtype: obspy.Trace
    """
    t0 = trace.stats.get('cc_window_start')
    t1 = trace.stats.get('cc_window_end')
    if t0 is None or t1 is None:
        return _trim_to_cc_window(trace)
    return trace.copy().trim(t0, t1)


def align_pair(tr1, tr2):
    """Align tr2 respect to tr1 using cross-correlation."""
    # compute the lag on the cross-correlation window only, so that any
    # extra data kept for the plots does not change the result
    lag, lag_sec, cc_max = cc_waveform_pair(
        _cc_window_copy(tr1), _cc_window_copy(tr2))
    # make sure lag is an integer
    lag = int(round(lag))
    # apply lag to trace #2
    if lag:
        # Fill the samples left empty by the shift with the trace mean,
        # not with zeros: raw waveforms often carry a large offset, and
        # a step down to zero would ring when the trace is filtered.
        data2 = np.full_like(tr2.data, tr2.data.mean(), dtype=float)
        if lag > 0:
            # if lag is positive, trace #2 is delayed
            data2[lag:] = tr2.data[:-lag]
        else:
            # if lag is negative, trace #2 is advanced
            data2[:lag] = tr2.data[-lag:]
        tr2.data = data2
    tr2.stats.P_arrival_time += lag_sec
    tr2.stats.S_arrival_time += lag_sec
    return lag, lag_sec, cc_max


def align_traces(st):
    """
    Align traces in a stream using cross-correlation.

    :param st: stream of traces
    :type st: obspy.Stream
    """
    # first, align all traces to the first one
    tr0 = st[0]
    for tr in st[1:]:
        _, _, cc_max = align_pair(tr0, tr)
    # then, align all traces to the stacked trace; repeat twice
    for _ in range(2):
        tr_stack = _stack_traces(st)
        for tr in st:
            _, _, cc_max = align_pair(tr_stack, tr)
            tr.stats.cc_mean = cc_max


def _stack_traces(st):
    """
    Stack traces in stream.

    :param st: stream of traces
    :type st: obspy.Stream

    :return: stacked trace
    :rtype: obspy.Trace
    """
    tr_stack = st[0].copy()
    tr_stack.data = tr_stack.data.astype(np.float64, copy=False)
    tr_stack.data *= 0.
    p_arrival = 0.
    s_arrival = 0.
    for tr in st:
        tr.detrend('demean')
        data = tr.data.astype(np.float64, copy=False)
        if config.normalize_traces_before_averaging:
            data /= abs(tr.max())
        # make sure that the two traces have the same length
        if len(data) < len(tr_stack.data):
            data = np.pad(data, (0, len(tr_stack.data) - len(data)))
        elif len(data) > len(tr_stack.data):
            data = data[:len(tr_stack.data)]
        tr_stack.data += data
        p_arrival += tr.stats.P_arrival_time - tr.stats.starttime
        s_arrival += tr.stats.S_arrival_time - tr.stats.starttime
    tr_stack.data /= len(st)
    p_arrival /= len(st)
    s_arrival /= len(st)
    offsets = [
        tr.stats.cc_window_start - tr.stats.starttime
        for tr in st if 'cc_window_start' in tr.stats]
    window_start = (
        float(np.mean(offsets)) if offsets
        else p_arrival - config.cc_pre_P)
    tr_stack.stats.starttime = UTCDateTime('1900/01/01T00:00:00')
    tr_stack.stats.P_arrival_time = tr_stack.stats.starttime + p_arrival
    tr_stack.stats.S_arrival_time = tr_stack.stats.starttime + s_arrival
    tr_stack.stats.cc_window_start = (
        tr_stack.stats.starttime + window_start)
    tr_stack.stats.cc_window_end = (
        tr_stack.stats.cc_window_start + config.cc_trace_length)
    tr_stack.stats.cc_mean = 0
    tr_stack.stats.cc_npairs = 0
    return tr_stack


def build_template(st, family):
    """
    Build a template by averaging traces.

    Assumes that the stream is realigned.
    """
    tr_template = _stack_traces(st)
    tr_template.stats.evid = f'average{family.number:02d}'
    tr_template.stats.ev_lat = family.lat
    tr_template.stats.ev_lon = family.lon
    tr_template.stats.ev_depth = family.depth
    tr_template.stats.orig_time = UTCDateTime('1900/01/01T00:00:00')
    tr_template.stats.mag = 0
    tr_template.stats.mag_type = ''
    trace_lat = tr_template.stats.coords['latitude']
    trace_lon = tr_template.stats.coords['longitude']
    dist_deg = locations2degrees(
        trace_lat, trace_lon, family.lat, family.lon)
    distance, _, _ = gps2dist_azimuth(
        trace_lat, trace_lon, family.lat, family.lon)
    distance /= 1e3
    tr_template.stats.dist_deg = dist_deg
    tr_template.stats.distance = distance
    st.append(tr_template)
