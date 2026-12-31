"""Short-window realtime departureList over every U-Bahn station and the
S/AKN/ferry/regional anchor stations: delays,
vehicle models and numbers, which the daily plan snapshot (departures.py)
cannot carry. Stored under hvv:departures:live, independent of that snapshot.
Modes in REFRESH_CATEGORIES are also refreshed alone in between
(refresh_mode); "anchors" then holds the start of their newer window.
"""

import json
import time
from datetime import datetime, timedelta

import redis
import requests

from hvv_map.departures import (
    ANCHOR_STATIONS_MAIN,
    ANCHOR_STATIONS_R,
    MAIN_SERVICE_TYPES,
    R_SERVICE_TYPES,
    REDIS_ANNOUNCEMENT_STATIONS_KEY,
    SEV_SERVICE_TYPES,
    U_CHUNK_STATIONS,
    U_SERVICE_TYPES,
    UBAHN_STATIONS,
    _is_wanted_departure,
    _store,
    berlin_now,
    chunked,
    merge_departures,
    to_wall_offsets,
)
from hvv_map.departures_tree import parse_anchor
from hvv_map import gti_archive
from hvv_map.gti_client import GtiClient
from hvv_map.gtilive_geojson import mode_for_line
from hvv_map.lines import WANTED_R_BAHN_LINES
from hvv_map.redis_client import get_redis_client
from hvv_map.vehicle_sightings import record_sightings

REDIS_LIVE_KEY = "hvv:departures:live"
LIVE_WINDOW_MINUTES = 5
LIVE_WINDOW_LONG_MINUTES = 20  # regional trains and replacement buses stop rarely
LIVE_MAX_LIST = 2000

LIVE_CATEGORIES = [
    (UBAHN_STATIONS, U_SERVICE_TYPES),
    (ANCHOR_STATIONS_MAIN, MAIN_SERVICE_TYPES),
    (ANCHOR_STATIONS_R, R_SERVICE_TYPES),
]
# Without these, U and S trips would look cancelled: a failure keeps the old snapshot.
CORE_SERVICE_TYPES = (U_SERVICE_TYPES, MAIN_SERVICE_TYPES)
# mode -> its category, for refreshes between the full snapshots
REFRESH_CATEGORIES = {"U": (UBAHN_STATIONS, U_SERVICE_TYPES)}


def _live_request(
    stations: set[str],
    service_types: list[str],
    start: datetime,
    minutes: int = LIVE_WINDOW_MINUTES,
):
    return {
        "maxList": LIVE_MAX_LIST,
        "maxTimeOffset": minutes,
        "useRealtime": True,
        "stations": [{"type": "STATION", "name": name} for name in sorted(stations)],
        "time": {
            "date": start.strftime("%Y-%m-%d"),
            "time": start.strftime("%H:%M:%S"),
        },
        "serviceTypes": service_types,
    }


LIVE_CHUNK_STATIONS = 20  # stations per request: big requests time out (504)
LIVE_RETRY_PAUSE = 2  # seconds before the one retry of a failed request


def _chunk_size(service_types: list[str]) -> int:
    """U stations are small: more of them fit in one request."""
    return U_CHUNK_STATIONS if service_types == U_SERVICE_TYPES else LIVE_CHUNK_STATIONS


def _send(
    client: GtiClient, request: dict, group: str | None = None
) -> tuple[dict | None, str, str]:
    """(response, error, sent_at): one retry after an HTTP error or a non-OK
    answer. Every attempt is archived (gti_archive)."""
    error, sent_at = "", ""
    for attempt in range(2):
        if attempt:
            time.sleep(LIVE_RETRY_PAUSE)
        sent_at, started = gti_archive.now_iso(), time.monotonic()
        response, status = None, 200
        try:
            response = client.send("departureList", request)
        except requests.RequestException as exc:
            error = str(exc)
            response_obj = getattr(exc, "response", None)
            status = getattr(response_obj, "status_code", None) or 0
        else:
            ok = response.get("returnCode") == "OK"
            error = "" if ok else str(response.get("returnCode"))
        gti_archive.record_query(
            endpoint="departureList",
            group_name=group,
            sent_at=sent_at,
            query_time=f"{request['time']['date']}T{request['time']['time']}",
            status=status,
            duration_s=round(time.monotonic() - started, 3),
            n_departures=len((response or {}).get("departures") or []),
            error=error or None,
            window_min=request.get("maxTimeOffset"),
        )
        if response is not None and not error:
            return response, "", sent_at
    return None, error, sent_at


def fetch_live_departures(
    client: GtiClient,
    start: datetime,
    sev_stations: set[str] | None = None,
    categories: list[tuple] | None = None,
) -> dict:
    """Realtime departures in chunked requests per category (see _chunk_size),
    at 1 req/s: {"departures", "anchor", "failed_requests", "errors",
    "complete"} with timeOffsets relative to the anchor (= start).
    sev_stations (stations of active announcements) adds a replacement-bus
    category. "complete" is False if a request of a CORE_SERVICE_TYPES
    category failed. categories defaults to LIVE_CATEGORIES."""
    categories = list(LIVE_CATEGORIES if categories is None else categories)
    if sev_stations:
        categories.append((sev_stations, SEV_SERVICE_TYPES))
    responses, errors, complete, first = [], [], True, True
    for stations, service_types in categories:
        core = service_types in CORE_SERVICE_TYPES
        minutes = LIVE_WINDOW_MINUTES if core else LIVE_WINDOW_LONG_MINUTES
        chunks = chunked(stations, _chunk_size(service_types))
        for number, chunk in enumerate(chunks, start=1):
            if not first:
                time.sleep(1)  # 1 req/s rate limit across all GTI endpoints
            first = False
            group = f"{'/'.join(service_types)} {number}/{len(chunks)}"
            response, error, sent_at = _send(
                client, _live_request(chunk, service_types, start, minutes), group
            )
            if response is None:
                errors.append(
                    f"{'/'.join(service_types)} {number}/{len(chunks)}: {error}"
                )
                complete = complete and not core
                continue
            if service_types == SEV_SERVICE_TYPES:
                response["departures"] = [
                    d for d in response.get("departures", []) if _is_wanted_departure(d)
                ]
            elif service_types == R_SERVICE_TYPES:
                response["departures"] = [
                    d
                    for d in response.get("departures", [])
                    if d.get("line", {}).get("name") in WANTED_R_BAHN_LINES
                ]
            gti_archive.record_departures(
                response, response.get("departures") or [], sent_at
            )
            responses.append(response)
    gti_archive.purge_if_due()
    return {
        "departures": to_wall_offsets(merge_departures(*responses), start),
        "anchor": {
            "date": start.strftime("%Y-%m-%d"),
            "time": start.strftime("%H:%M:%S"),
        },
        "failed_requests": len(errors),
        "errors": errors,
        "complete": complete,
    }


def run_live_snapshot(client: GtiClient, redis_client) -> dict:
    """Fetch one realtime snapshot starting now; stored in Redis only if
    complete (see fetch_live_departures), else the old one stays."""
    start = berlin_now().replace(second=0, microsecond=0)
    payload = redis_client.get(REDIS_ANNOUNCEMENT_STATIONS_KEY)
    sev_stations = set(json.loads(payload)["data"]) if payload else set()
    data = fetch_live_departures(client, start, sev_stations)
    if not data.get("complete", True):
        return data
    _store(redis_client, REDIS_LIVE_KEY, data)
    _record_sightings(redis_client, data)
    return data


def _record_sightings(redis_client, data: dict) -> None:
    try:
        record_sightings(redis_client, data)
    except redis.RedisError as error:
        print(f"[departures_live] vehicle sightings: {error}", flush=True)


def replace_mode(live: dict, fresh: dict, mode: str) -> dict:
    """`live` with the departures of `mode` taken from `fresh`. All timeOffsets
    stay relative to live["anchor"]; anchors[mode] is the start of the fresh
    window."""
    shift = parse_anchor(fresh["anchor"]) - parse_anchor(live["anchor"])
    minutes = round(shift / timedelta(minutes=1))
    moved = [
        dep
        if dep.get("timeOffset") is None
        else {**dep, "timeOffset": dep["timeOffset"] + minutes}
        for dep in fresh["departures"]
    ]
    kept = [
        dep
        for dep in live["departures"]
        if mode_for_line(dep.get("line") or {}) != mode
    ]
    return {
        **live,
        "departures": merge_departures({"departures": moved}, {"departures": kept}),
        "anchors": {**live.get("anchors", {}), mode: fresh["anchor"]},
    }


def refresh_mode(client: GtiClient, redis_client, mode: str) -> dict | None:
    """Refetch one mode of REFRESH_CATEGORIES into the stored snapshot; an
    incomplete result is dropped. None without a stored snapshot."""
    raw = redis_client.get(REDIS_LIVE_KEY)
    if not raw:
        return None
    start = berlin_now().replace(second=0, microsecond=0)
    data = fetch_live_departures(client, start, categories=[REFRESH_CATEGORIES[mode]])
    if not data["complete"]:
        return data
    _store(
        redis_client, REDIS_LIVE_KEY, replace_mode(json.loads(raw)["data"], data, mode)
    )
    _record_sightings(redis_client, data)
    return data


def main() -> None:
    """CLI: one realtime snapshot into Redis."""
    data = run_live_snapshot(GtiClient(), get_redis_client())
    print(
        f"{len(data['departures'])} live departures, "
        f"{data['failed_requests']} failed requests"
    )
