# -*- coding: utf8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Functions for computing P and S arrivals.

:copyright:
    2021-2026 Claudio Satriano <satriano@ipgp.fr>
:license:
    GNU General Public License v3.0 or later
    (https://www.gnu.org/licenses/gpl-3.0-standalone.html)
"""
import logging
from functools import lru_cache
from typing import NamedTuple
from obspy.geodetics import gps2dist_azimuth, locations2degrees
logger = logging.getLogger(__name__.rsplit('.', maxsplit=1)[-1])
_model = None
# Travel times depend only on the geometry, and a scan asks for the same
# events over and over: every miss costs a depth correction of the
# velocity model, which deep-copies it and can take tens of milliseconds.
ARRIVALS_CACHE_MAX_SIZE = 20_000


class _ArrivalTime(NamedTuple):
    """The part of an arrival that the callers of get_arrivals() use."""

    time: float


def _get_model():
    """Return the shared TauPy model, creating it on first use."""
    global _model
    if _model is None:
        # Lazy import: obspy.taup pulls in matplotlib, and building the
        # velocity model is expensive; do it only when arrivals are needed.
        # pylint: disable=import-outside-toplevel
        from obspy.taup import TauPyModel
        _model = TauPyModel(model='ak135')
    return _model


def get_arrivals(trace_lat, trace_lon, ev_lat, ev_lon, ev_depth):
    """
    Compute P and S arrivals for a given trace and event.

    Only the travel times are memoized: an arrival object drags along
    the whole ray path, and a worker of a scan asks for the same
    geometry over and over.

    :param trace_lat: trace latitude
    :param trace_lon: trace longitude
    :param ev_lat: event latitude
    :param ev_lon: event longitude
    :param ev_depth: event depth
    :return: P and S arrivals, distance (km), distance (deg)
    :rtype: tuple
    """
    p_time, s_time, distance, dist_deg = _travel_times(
        float(trace_lat), float(trace_lon),
        float(ev_lat), float(ev_lon), float(ev_depth),
    )
    return _ArrivalTime(p_time), _ArrivalTime(s_time), distance, dist_deg


@lru_cache(maxsize=ARRIVALS_CACHE_MAX_SIZE)
def _travel_times(trace_lat, trace_lon, ev_lat, ev_lon, ev_depth):
    """Return the travel times and distances for one geometry."""
    dist_deg = locations2degrees(trace_lat, trace_lon, ev_lat, ev_lon)
    distance, _, _ = gps2dist_azimuth(
        trace_lat, trace_lon, ev_lat, ev_lon)
    distance /= 1e3
    model = _get_model()
    p_arrivals = model.get_travel_times(
        source_depth_in_km=ev_depth,
        distance_in_degree=dist_deg,
        phase_list=['p', 'P'])
    s_arrivals = model.get_travel_times(
        source_depth_in_km=ev_depth,
        distance_in_degree=dist_deg,
        phase_list=['s', 'S'])
    return (
        float(p_arrivals[0].time), float(s_arrivals[0].time),
        distance, dist_deg,
    )
