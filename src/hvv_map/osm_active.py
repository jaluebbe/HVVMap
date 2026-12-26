"""OSM platform-pair tracks trains currently run on, for the lines layer.

From the archived departures and courses (gti_archive), per trip each hop
between consecutive served stops with the platforms used. Of a line's tracks
between two stations those used in the last IDLE_SINGLE count; if none,
those used in the last IDLE_TRACKS. Without either the lines layer keeps the
default station-pair track (osm_segments). The fetcher refreshes the table
osm_active_tracks in gti_shapes.db.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta

from hvv_map.gti_archive import BERLIN, iso, parse_gti_datetime
from hvv_map.gti_shapes import platform_name

IDLE_TRACKS = timedelta(hours=5)
IDLE_SINGLE = timedelta(hours=2)

Key = tuple[str, str, str, str, str]  # from, to, from platform, to platform, line


def used_platforms(course, deps) -> dict[str, str]:
    """Station -> platform a trip used. The realtime platform counts only
    with a vehicle prefix or vehicles: GTI also lists copies of trips
    without either, on platforms no train uses."""
    planned, realtime = {}, {}
    response = json.loads(course["response"] or "{}") if course else {}
    for e in response.get("courseElements") or []:
        for end in ("from", "to"):
            station = (e.get(f"{end}Station") or {}).get("id")
            planned[station] = e.get(f"{end}Platform")
            realtime[station] = e.get(f"{end}RealtimePlatform")
    for d in deps:
        station = d["station_id"]
        planned[station] = d["platform"] or planned.get(station)
        realtime[station] = d["realtime_platform"] or realtime.get(station)
    real = course and (
        course["vehicle_prefix"] or json.loads(course["vehicles"] or "[]")
    )
    first, second = (realtime, planned) if real else (planned, realtime)
    return {s: platform_name(first[s] or second[s]) for s in planned}


def runs(archive: sqlite3.Connection, at: datetime, stations: set[str]) -> dict:
    """Key -> last departure (ISO) of the trips that ran between two of the
    given stations in the last IDLE_TRACKS, through skipped stops, plus the
    course start and terminus GTI did not list."""
    if not stations:
        return {}
    rows = archive.execute(
        "SELECT d.operating_day, d.line_key, d.service_id, d.station_id,"
        " d.line_name, d.platform, d.realtime_platform, d.dep_time,"
        " d.cancelled, c.first_stop_id, c.first_dep_time, c.last_stop_id"
        " FROM departures d"
        " LEFT JOIN courses c ON c.operating_day = d.operating_day"
        " AND c.line_key = d.line_key AND c.service_id = d.service_id"
        f" WHERE d.station_id IN ({','.join('?' * len(stations))})"
        " AND d.dep_time BETWEEN ? AND ? ORDER BY d.dep_time",
        (*sorted(stations), iso(at - IDLE_TRACKS), iso(at)),
    ).fetchall()
    trips = defaultdict(list)
    for r in rows:
        trips[(r["operating_day"], r["line_key"], r["service_id"])].append(r)
    now = iso(at)
    out: dict[Key, str] = {}

    def run(a, b, pa, pb, line, time):
        if a != b and a in stations and b in stations and pa and pb:
            key = (a, b, pa, pb, line or "")
            out[key] = max(out.get(key, time), time)

    for trip, deps in trips.items():
        course = archive.execute(
            "SELECT vehicle_prefix, vehicles, response FROM courses"
            " WHERE operating_day = ? AND line_key = ? AND service_id = ?",
            trip,
        ).fetchone()
        platforms = used_platforms(course, deps)
        served = [i for i, d in enumerate(deps) if not d["cancelled"]]
        for i, j in zip(served, served[1:]):
            if deps[i]["dep_time"] > now:
                break
            for a, b in zip(deps[i:j], deps[i + 1 : j + 1]):
                run(
                    a["station_id"],
                    b["station_id"],
                    platforms[a["station_id"]],
                    platforms[b["station_id"]],
                    a["line_name"],
                    a["dep_time"],
                )
        first, start = deps[0], deps[0]["first_stop_id"]
        listed = {d["station_id"] for d in deps}
        if start and start not in listed and not first["cancelled"]:
            began = iso(parse_gti_datetime(first["first_dep_time"]))
            if began <= now:
                run(
                    start,
                    first["station_id"],
                    platforms.get(start, ""),
                    platforms[first["station_id"]],
                    first["line_name"],
                    began,
                )
        last, end = deps[-1], deps[-1]["last_stop_id"]
        if served and served[-1] == len(deps) - 1 and end:
            if last["dep_time"] <= now and last["station_id"] != end:
                run(
                    last["station_id"],
                    end,
                    platforms[last["station_id"]],
                    platforms.get(end, ""),
                    last["line_name"],
                    last["dep_time"],
                )
    return out


def active_keys(tracks: set[tuple], used: dict, since: str) -> set[Key]:
    """Of each line's stored tracks between two stations those used from
    since on, else those used at all."""
    by_section = defaultdict(dict)
    for (a, b, pa, pb, line), last in used.items():
        if (a, pa, b, pb) in tracks:
            by_section[(a, b, line)][(pa, pb)] = last
    keys = set()
    for (a, b, line), known in by_section.items():
        recent = [k for k, last in known.items() if last >= since]
        for pa, pb in recent or known:
            keys.add((a, b, pa, pb, line))
    return keys


def refresh(
    conn: sqlite3.Connection, archive: sqlite3.Connection, at: datetime | None = None
) -> int:
    """Rebuild osm_active_tracks; number of active tracks."""
    at = at or datetime.now(BERLIN).replace(microsecond=0)
    tracks = set(
        conn.execute(
            "SELECT from_id, from_platform, to_id, to_platform"
            " FROM osm_platform_segments"
        )
    )
    stations = {t[0] for t in tracks} | {t[2] for t in tracks}
    archive.row_factory = sqlite3.Row
    keys = active_keys(tracks, runs(archive, at, stations), iso(at - IDLE_SINGLE))
    with conn:
        conn.execute("DELETE FROM osm_active_tracks")
        conn.executemany(
            "INSERT INTO osm_active_tracks VALUES (?, ?, ?, ?, ?)", sorted(keys)
        )
    return len(keys)


def active_tracks(conn: sqlite3.Connection) -> dict[tuple[str, str, str], list]:
    """(from_id, to_id, line) -> [(from platform, to platform, coordinates)];
    empty in a database from before these tables."""
    try:
        rows = conn.execute(
            "SELECT a.from_id, a.to_id, a.line, a.from_platform, a.to_platform,"
            " s.coordinates_json FROM osm_active_tracks a"
            " JOIN osm_platform_segments s ON s.from_id = a.from_id"
            " AND s.from_platform = a.from_platform AND s.to_id = a.to_id"
            " AND s.to_platform = a.to_platform"
            " ORDER BY a.from_id, a.to_id, a.from_platform, a.to_platform"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    out = defaultdict(list)
    for a, b, line, pa, pb, coords in rows:
        out[(a, b, line)].append((pa, pb, json.loads(coords)))
    return dict(out)
