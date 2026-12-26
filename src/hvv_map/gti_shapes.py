"""Real route geometry and scheduled per-stop timing for resolved gti-live
sublines, fetched via departureCourse - one call per distinct subline
(line_id + matched station-id sequence, see departures.match_sublines), not
per trip: a subline's shape and schedule are stable, only per-trip delay
varies. Once a subline is resolved here, no further departureCourse calls
are needed for it.

departureCourse's own station ids match listLines/hvv:stations directly
(e.g. "Master:81950"), so segment geometry is keyed on those - no
stopPointKey crosswalk needed.

Two tables in one SQLite file (data/gti_shapes.db by default):
- segments: per (from_station_id, to_station_id) LineString geometry, from
  one courseElement's path.track.
- subline_schedule: per subline_key, the per-stop time offset (seconds from
  the first stop's departure) - for later live ETA estimation.

Not part of the continuous fetcher loop - run manually or on its own
schedule, same as departures.py, and after it (needs hvv:departures:by_service
and hvv:departures:anchor_start).
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from hvv_map.course_log import KIND_TRACK, call_entry, log_calls
from hvv_map.geometry import haversine
from hvv_map.stations import load_stations

if TYPE_CHECKING:
    # Type-only: keeps gti_client's requests dependency out of this module's
    # import graph, since gtilive_geojson.py (imported by api.py) reads
    # segments/schedules from here.
    from hvv_map.gti_client import GtiClient

BERLIN_TZ = ZoneInfo("Europe/Berlin")

DEFAULT_DB_PATH = os.environ.get("GTI_SHAPES_DB_PATH", "gti_shapes.db")

# Read locally rather than imported from departures.py/redis_client.py: both
# pull in gti_client's requests dependency at module level, which the api
# image doesn't install (see api.py's own REDIS_BY_SERVICE_KEY constant).
REDIS_BY_SERVICE_KEY = "hvv:departures:by_service"
REDIS_ANCHOR_KEY = "hvv:departures:anchor_start"

Coordinates = list[list[float]]  # [[lon, lat], ...] - GeoJSON-ready


def subline_key(line_id: str, station_ids: tuple[str, ...]) -> str:
    return line_id + "|" + "|".join(station_ids)


def open_db(db_path: str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    if (
        db_path != ":memory:"
        and not os.path.isabs(db_path)
        and not os.path.exists(db_path)
    ):
        print(
            f"[hvv_map.gti_shapes] warning: {db_path!r} does not exist yet in "
            f"{os.getcwd()!r} - creating a NEW, EMPTY database there.",
            file=sys.stderr,
        )
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS segments ("
        "from_id TEXT, to_id TEXT, coordinates_json TEXT, last_seen INTEGER, "
        "PRIMARY KEY (from_id, to_id))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS subline_schedule ("
        "subline_key TEXT PRIMARY KEY, service_id TEXT, "
        "stop_offsets_json TEXT, resolved_at INTEGER)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS course_log ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER, called_at INTEGER, "
        "subline_key TEXT, line_name TEXT, service_id TEXT, station TEXT, "
        "dep_time TEXT, result TEXT, segments INTEGER, delays_json TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS osm_segments ("
        "from_id TEXT, to_id TEXT, coordinates_json TEXT, "
        "PRIMARY KEY (from_id, to_id))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS osm_active_tracks ("
        "from_id TEXT, to_id TEXT, from_platform TEXT, to_platform TEXT, line TEXT, "
        "PRIMARY KEY (from_id, to_id, from_platform, to_platform, line))"
    )
    conn.execute("DROP TABLE IF EXISTS osm_segments_in_use")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS osm_platform_segments ("
        "from_id TEXT, from_platform TEXT, to_id TEXT, to_platform TEXT, "
        "coordinates_json TEXT, "
        "PRIMARY KEY (from_id, from_platform, to_id, to_platform))"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS osm_platforms ("
        "station_id TEXT, platform TEXT, lon REAL, lat REAL, lines_json TEXT, "
        "PRIMARY KEY (station_id, platform))"
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(osm_platforms)")}
    if "lines_json" not in columns:
        conn.execute("ALTER TABLE osm_platforms ADD COLUMN lines_json TEXT")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS variant_sublines ("
        "variant_key TEXT PRIMARY KEY, subline_json TEXT, resolved_at INTEGER)"
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(course_log)")}
    if "meta_json" not in columns:
        conn.execute("ALTER TABLE course_log ADD COLUMN meta_json TEXT")
    return conn


def get_segment(
    conn: sqlite3.Connection, from_id: str, to_id: str
) -> Coordinates | None:
    row = conn.execute(
        "SELECT coordinates_json FROM segments WHERE from_id = ? AND to_id = ?",
        (from_id, to_id),
    ).fetchone()
    return json.loads(row[0]) if row else None


def get_osm_segment(
    conn: sqlite3.Connection, from_id: str, to_id: str
) -> Coordinates | None:
    """Track along the OSM tracks (osm_tracks.py); None without one or in a
    database from before the osm_segments table."""
    try:
        row = conn.execute(
            "SELECT coordinates_json FROM osm_segments WHERE from_id = ? AND to_id = ?",
            (from_id, to_id),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return json.loads(row[0]) if row else None


def platform_name(name: str | None) -> str:
    """GTI names a platform "Gleis 1", at a few stations also just "1"."""
    return f"Gleis {name}" if name and name.isdigit() else name or ""


def osm_platforms(conn: sqlite3.Connection) -> list[tuple]:
    """[(station_id, platform, lon, lat, lines)]; empty in a database from
    before the lines_json column."""
    try:
        rows = conn.execute(
            "SELECT station_id, platform, lon, lat, lines_json FROM osm_platforms"
            " ORDER BY station_id, platform"
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        (s, p, lon, lat, json.loads(lines or "[]")) for s, p, lon, lat, lines in rows
    ]


def get_osm_platform_segment(
    conn: sqlite3.Connection,
    from_id: str,
    from_platform: str | None,
    to_id: str,
    to_platform: str | None,
) -> Coordinates | None:
    """OSM track of one platform pair (osm_tracks.py), e.g. a turnback over
    the crossover a train actually takes; None if unknown."""
    if not from_platform or not to_platform:
        return None
    try:
        row = conn.execute(
            "SELECT coordinates_json FROM osm_platform_segments WHERE from_id = ?"
            " AND from_platform = ? AND to_id = ? AND to_platform = ?",
            (from_id, platform_name(from_platform), to_id, platform_name(to_platform)),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return json.loads(row[0]) if row else None


def get_osm_platform(
    conn: sqlite3.Connection, station_id: str, platform: str | None
) -> tuple[float, float] | None:
    """Stop point of a platform on its OSM track (lon, lat), if imported."""
    if not platform:
        return None
    try:
        row = conn.execute(
            "SELECT lon, lat FROM osm_platforms WHERE station_id = ? AND platform = ?",
            (station_id, platform_name(platform)),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return (row[0], row[1]) if row else None


def get_track(conn: sqlite3.Connection, from_id: str, to_id: str) -> Coordinates | None:
    """OSM track of a hop if imported, else the GTI segment."""
    return get_osm_segment(conn, from_id, to_id) or get_segment(conn, from_id, to_id)


EXTRA_COURSE_TRIES = 3  # further trips per subline while hops lack a segment


def subline_hops(
    conn: sqlite3.Connection | None, station_ids: tuple[str, ...]
) -> list[tuple[str, str, Coordinates | None]]:
    """(from_id, to_id, coordinates) per hop of a subline; coordinates is None
    where no track is stored. OSM tracks win over GTI segments. A hop without
    its own segment reuses the opposite direction's track (reversed) if
    known, else one that spans it when trips skip the declared intermediate
    stop(s) (e.g. a variant with an extra, rarely served pier), so
    from_id/to_id may then be further apart than neighbours (e.g. a
    replacement bus that skips most stops of the rail line)."""
    hops: list[tuple[str, str, Coordinates | None]] = []
    i = 0
    while i < len(station_ids) - 1:
        a, b = station_ids[i], station_ids[i + 1]
        segment = get_track(conn, a, b) if conn else None
        if segment is None and conn:
            opposite = get_track(conn, b, a)
            segment = opposite[::-1] if opposite else None
        end = i + 1
        if segment is None and conn:
            for j in range(i + 2, len(station_ids)):
                spanning = get_track(conn, a, station_ids[j])
                if spanning is None:
                    opposite = get_track(conn, station_ids[j], a)
                    spanning = opposite[::-1] if opposite else None
                if spanning is not None:
                    segment, b, end = spanning, station_ids[j], j
                    break
        hops.append((a, b, segment))
        i = end
    return hops


REAL_TRACK_MAX_HOP_M = 6000.0  # longer point gaps are straight links, not track


# GTI now and then returns a path over other stations (Saarlandstraße ->
# Barmbek via Borgweg and back: 4.9 km for 0.8 km). Real tracks stay below
# ~2.1x the straight distance (U4 Überseequartier - Jungfernstieg).
DETOUR_MAX_FACTOR = 3.0
DETOUR_MIN_EXTRA_M = 1000.0


def is_real_track(segment: Coordinates | None) -> bool:
    """True for a stored track: more than two points, no long straight gap,
    no detour far beyond the straight distance of its ends."""
    if not segment or len(segment) <= 2:
        return False
    hops = [haversine(a[0], a[1], b[0], b[1]) for a, b in zip(segment, segment[1:])]
    if max(hops) > REAL_TRACK_MAX_HOP_M:
        return False
    length = sum(hops)
    direct = haversine(segment[0][0], segment[0][1], segment[-1][0], segment[-1][1])
    return length <= DETOUR_MAX_FACTOR * direct or length - direct <= DETOUR_MIN_EXTRA_M


CLIP_MAX_OFFSET_M = 400.0  # station may lie this far from the track it is cut at


def _nearest_vertex(path: Coordinates, lon: float, lat: float) -> tuple[int, float]:
    return min(
        ((i, haversine(lon, lat, p[0], p[1])) for i, p in enumerate(path)),
        key=lambda item: item[1],
    )


def clip_track(
    path: Coordinates, start: tuple[float, float], end: tuple[float, float]
) -> Coordinates | None:
    """Part of `path` between the vertices nearest to start and end (in start
    to end direction), or None if a station is off the path or the part is no
    real track."""
    i, dist_i = _nearest_vertex(path, *start)
    j, dist_j = _nearest_vertex(path, *end)
    if i == j or max(dist_i, dist_j) > CLIP_MAX_OFFSET_M:
        return None
    part = path[i : j + 1] if i < j else path[j : i + 1][::-1]
    return part if is_real_track(part) else None


def clipped_hop_tracks(
    conn: sqlite3.Connection, station_ids: tuple[str, ...], stations: dict
) -> list[tuple[str, str, Coordinates]]:
    """Tracks for the hops of a subline that have no real one, cut from the
    shortest stored real track whose end stations enclose the hop (e.g. a
    leg Stade-Buxtehude for the hops Dollern-Agathenburg-Stade). `stations`
    maps id to an object with lon/lat."""
    hops = subline_hops(conn, station_ids)
    if all(is_real_track(segment) for _a, _b, segment in hops):
        return []
    position: dict[str, int] = {}
    for index, station_id in enumerate(station_ids):
        position.setdefault(station_id, index)
    marks = ",".join("?" * len(position))
    rows = conn.execute(
        "SELECT from_id, to_id, coordinates_json FROM segments "
        f"WHERE from_id IN ({marks}) AND to_id IN ({marks})",
        [*position, *position],
    ).fetchall()
    covers = []
    for from_id, to_id, coordinates_json in rows:
        low, high = sorted((position[from_id], position[to_id]))
        path = json.loads(coordinates_json)
        if low != high and is_real_track(path):
            covers.append((high - low, low, high, path))
    covers.sort(key=lambda item: item[0])
    result = []
    for a, b, segment in hops:
        if is_real_track(segment):
            continue
        from_station, to_station = stations.get(a), stations.get(b)
        if from_station is None or to_station is None:
            continue
        low, high = sorted((position[a], position[b]))
        for _span, cover_low, cover_high, path in covers:
            if cover_low <= low and high <= cover_high:
                clipped = clip_track(
                    path,
                    (from_station.lon, from_station.lat),
                    (to_station.lon, to_station.lat),
                )
                if clipped:
                    result.append((a, b, clipped))
                    break
    return result


def store_segment(
    conn: sqlite3.Connection, from_id: str, to_id: str, coordinates: Coordinates
) -> None:
    existing = get_segment(conn, from_id, to_id)
    if is_real_track(existing) and not is_real_track(coordinates):
        return  # keep a real track over a straight-line fallback
    conn.execute(
        "INSERT OR REPLACE INTO segments (from_id, to_id, coordinates_json, last_seen) "
        "VALUES (?, ?, ?, ?)",
        (from_id, to_id, json.dumps(coordinates), int(time.time())),
    )
    conn.commit()


def is_resolved(conn: sqlite3.Connection, key: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM subline_schedule WHERE subline_key = ?", (key,)
    ).fetchone()
    return row is not None


def load_schedule(conn: sqlite3.Connection, key: str) -> list[dict] | None:
    row = conn.execute(
        "SELECT stop_offsets_json FROM subline_schedule WHERE subline_key = ?", (key,)
    ).fetchone()
    return json.loads(row[0]) if row else None


def store_schedule(
    conn: sqlite3.Connection, key: str, service_id, stop_offsets: list[dict]
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO subline_schedule "
        "(subline_key, service_id, stop_offsets_json, resolved_at) VALUES (?, ?, ?, ?)",
        (key, str(service_id), json.dumps(stop_offsets), int(time.time())),
    )
    conn.commit()


def log_course(
    conn: sqlite3.Connection,
    run_id: int,
    key: str,
    line_name: str,
    service_id: str,
    info: dict,
    result: str,
    segments: int,
    redis_client=None,
    reason: str | None = None,
) -> None:
    """One row per departureCourse attempt (result "ok" or the error kind);
    calls actually made also go to the Redis course log."""
    if redis_client is not None and info.get("request"):
        log_calls(
            redis_client,
            [
                call_entry(
                    KIND_TRACK,
                    info["request"],
                    "ok" if result == "ok" else info.get("error") or "no course",
                    info["started"],
                    stops=len(info["legs"]) + 1 if info.get("legs") else 0,
                    reason=reason,
                    line=line_name,
                    ms=info.get("ms"),
                )
            ],
        )
    conn.execute(
        "INSERT INTO course_log (run_id, called_at, subline_key, line_name, "
        "service_id, station, dep_time, result, segments, delays_json, meta_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            int(time.time()),
            key,
            line_name,
            str(service_id),
            info.get("station"),
            info.get("dep_time"),
            result,
            segments,
            json.dumps(info.get("legs") or []),
            json.dumps(info.get("meta") or {}),
        ),
    )
    conn.commit()


def _max_delay(legs: list[dict]) -> int | None:
    values = [
        leg[key]
        for leg in legs
        for key in ("dep_delay", "arr_delay")
        if leg.get(key) is not None
    ]
    return max(values) if values else None


def read_course_log(conn: sqlite3.Connection | None, limit: int = 500) -> dict:
    """Overview for the courses debug page: the latest attempts and per-run
    totals. Empty if the log table doesn't exist yet."""
    empty = {"calls": [], "runs": []}
    if conn is None:
        return empty
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(course_log)")}
        meta_column = "meta_json" if "meta_json" in columns else "NULL"
        rows = conn.execute(
            "SELECT id, run_id, called_at, subline_key, line_name, service_id, "
            f"station, dep_time, result, segments, delays_json, {meta_column} "
            "FROM course_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        runs = conn.execute(
            "SELECT run_id, COUNT(*), SUM(result = 'ok'), MIN(called_at), "
            "MAX(called_at) FROM course_log GROUP BY run_id ORDER BY run_id DESC"
        ).fetchall()
    except sqlite3.OperationalError:
        return empty

    calls = []
    for row in rows:
        legs = json.loads(row[10] or "[]")
        calls.append(
            {
                "id": row[0],
                "run_id": row[1],
                "called_at": row[2],
                "subline_key": row[3],
                "line": row[4],
                "service_id": row[5],
                "station": row[6],
                "dep_time": row[7],
                "result": row[8],
                "segments": row[9],
                "max_delay_s": _max_delay(legs),
                "legs": legs,
                "meta": json.loads(row[11] or "{}"),
            }
        )
    return {
        "calls": calls,
        "runs": [
            {
                "run_id": r[0],
                "calls": r[1],
                "ok": r[2] or 0,
                "first": r[3],
                "last": r[4],
            }
            for r in runs
        ],
    }


def _entries_by_key(by_service: dict) -> dict[str, list[tuple[str, dict]]]:
    """Every (service_id, entry) per distinct resolved subline key."""
    grouped: dict[str, list[tuple[str, dict]]] = {}
    for service_id, entry in by_service.items():
        subline = entry.get("subline")
        if not subline:
            continue
        key = subline_key(entry["line"].get("id", ""), tuple(s["id"] for s in subline))
        grouped.setdefault(key, []).append((service_id, entry))
    return grouped


def _spread(items: list, count: int) -> list:
    """Up to count items evenly spread over the list."""
    if len(items) <= count:
        return list(items)
    step = (len(items) - 1) / (count - 1) if count > 1 else 0
    return [items[round(i * step)] for i in range(count)]


def _has_missing_hops(conn: sqlite3.Connection, subline: list[dict]) -> bool:
    ids = tuple(s["id"] for s in subline)
    return any(segment is None for _, _, segment in subline_hops(conn, ids))


def _departure_query(entry: dict, anchor_start: datetime) -> tuple[str, str] | None:
    """(station name, ISO depTime) for the entry's first stop - what
    departureCourse needs as its own station/time - or None if that stop is
    missing a name or offset."""
    stops = entry.get("stops") or []
    if not stops:
        return None
    first = stops[0]
    # departureList's own station object uses "combinedName", not "name"
    # (that's StationLight's field, from listLines/hvv:stations).
    station_name = (first.get("station") or {}).get("combinedName")
    offset = first.get("timeOffset")
    if not station_name or offset is None:
        return None
    dep_time = anchor_start + timedelta(minutes=offset)
    return station_name, dep_time.strftime("%Y-%m-%dT%H:%M:%S.000%z")


def _extract_course(course_response: dict) -> tuple[list[tuple], list[dict]] | None:
    """From one departureCourse response: [(from_id, to_id, coordinates), ...]
    per element with a real track, and the per-stop schedule (station id +
    offset in seconds from the first element's depTime). None if the
    response has no courseElements (e.g. an unresolved/expired query)."""
    elements = course_response.get("courseElements") or []
    if not elements:
        return None

    first_dep = datetime.fromisoformat(elements[0]["depTime"])
    segments = []
    stop_offsets = [
        {
            "id": elements[0]["fromStation"]["id"],
            "name": elements[0]["fromStation"]["name"],
            "offset": 0,
        }
    ]
    for element in elements:
        from_station, to_station = element["fromStation"], element["toStation"]
        track = (element.get("path") or {}).get("track") or []
        if track:
            coordinates = [[p["x"], p["y"]] for p in track]
        else:
            from_c, to_c = from_station["coordinate"], to_station["coordinate"]
            coordinates = [[from_c["x"], from_c["y"]], [to_c["x"], to_c["y"]]]
        segments.append((from_station["id"], to_station["id"], coordinates))

        arr_time = datetime.fromisoformat(element["arrTime"])
        stop_offsets.append(
            {
                "id": to_station["id"],
                "name": to_station["name"],
                "offset": round((arr_time - first_dep).total_seconds()),
            }
        )
    return segments, stop_offsets


_LEG_KEYS = {
    "fromStation", "toStation", "path", "depTime", "arrTime", "depDelay", "arrDelay"
}  # fmt: skip


def _course_legs(course_response: dict) -> list[dict]:
    """Per course element the stations, times and delays (seconds) as the API
    gives them, None where absent (not every operator reports delays);
    "extra" carries every other field (platforms, model, ...)."""
    return [
        {
            "from": (e.get("fromStation") or {}).get("name"),
            "to": (e.get("toStation") or {}).get("name"),
            "dep_time": e.get("depTime"),
            "arr_time": e.get("arrTime"),
            "dep_delay": e.get("depDelay"),
            "arr_delay": e.get("arrDelay"),
            "extra": {k: v for k, v in e.items() if k not in _LEG_KEYS},
        }
        for e in course_response.get("courseElements") or []
    ]


def _course_meta(course_response: dict) -> dict:
    """Top-level response fields besides the course elements themselves."""
    return {k: v for k, v in course_response.items() if k != "courseElements"}


def _concat_coordinates(coordinate_lists: list[Coordinates]) -> Coordinates:
    """Join consecutive segments' coordinates into one path, dropping the
    duplicate point at each junction."""
    result = list(coordinate_lists[0])
    for coordinates in coordinate_lists[1:]:
        result.extend(coordinates[1:] if coordinates[0] == result[-1] else coordinates)
    return result


def _forward_span(order: list[str], a: str, b: str) -> tuple[int, int] | None:
    """Positions (i, j), i < j, of a and the first b after it in order; None
    if b never follows a."""
    for i, station_id in enumerate(order):
        if station_id == a:
            for j in range(i + 1, len(order)):
                if order[j] == b:
                    return i, j
    return None


def _course_order(segments: list[tuple[str, str, Coordinates]]) -> list[str]:
    return [segments[0][0]] + [seg[1] for seg in segments]


def _runs_against(subline: list[dict], order: list[str]) -> bool:
    """True if the course station order serves a declared pair of the subline
    only the other way round, i.e. GTI answered with a trip of the other
    direction."""
    present = set(order)
    return any(
        a["id"] in present
        and b["id"] in present
        and _forward_span(order, a["id"], b["id"]) is None
        for a, b in zip(subline, subline[1:])
    )


def repair_wrong_direction(conn: sqlite3.Connection) -> tuple[int, int]:
    """Drop schedules taken from a trip of the other direction, plus the
    segments of their declared pairs that are just the opposite track
    reversed; both are fetched again. Also drops the schedules of sublines
    drawn with a reversed opposite track for want of their own, as a resolved
    subline is not queried again for those. Returns (schedules, segments)
    dropped."""
    rows = conn.execute(
        "SELECT subline_key, stop_offsets_json FROM subline_schedule"
    ).fetchall()
    schedules = segments = 0
    for key, offsets_json in rows:
        ids = key.split("|")[1:]
        order = [stop["id"] for stop in json.loads(offsets_json)]
        subline = [{"id": station_id} for station_id in ids]
        if not _runs_against(subline, order):
            continue
        conn.execute("DELETE FROM subline_schedule WHERE subline_key = ?", (key,))
        schedules += 1
        for a, b in zip(ids, ids[1:]):
            own, opposite = get_segment(conn, a, b), get_segment(conn, b, a)
            if own is not None and opposite is not None and own == opposite[::-1]:
                conn.execute(
                    "DELETE FROM segments WHERE from_id = ? AND to_id = ?", (a, b)
                )
                segments += 1
    stored = set(conn.execute("SELECT from_id, to_id FROM segments").fetchall())
    for key, _offsets_json in rows:
        ids = key.split("|")[1:]
        if any((a, b) not in stored and (b, a) in stored for a, b in zip(ids, ids[1:])):
            deleted = conn.execute(
                "DELETE FROM subline_schedule WHERE subline_key = ?", (key,)
            ).rowcount
            schedules += deleted
    conn.commit()
    return schedules, segments


def _declared_segment_bridges(
    subline: list[dict], segments: list[tuple[str, str, Coordinates]]
) -> list[tuple[str, str, Coordinates]]:
    """Some sublines declare two stations as directly adjacent (per
    listLines' stationSequence) while the real, observed course actually
    stops at one or more extra stations in between (e.g. a variant listed as
    skipping a stop that every real trip still serves). Without this, the
    declared pair would never get a stored segment - gtilive_geojson's
    _subline_coordinates() falls back to a straight line for it even though
    the real geometry is already known, just filed under the intermediate
    stations' own pairs. Bridges each declared-adjacent pair by concatenating
    the real segments that span it in travel direction."""
    if not segments:
        return []
    order = _course_order(segments)
    bridges = []
    for a, b in zip(subline, subline[1:]):
        span = _forward_span(order, a["id"], b["id"])
        if span is None:
            continue
        i, j = span
        coordinates = _concat_coordinates([seg[2] for seg in segments[i:j]])
        bridges.append((a["id"], b["id"], coordinates))
    return bridges


def _load_anchor_start(redis_client) -> datetime | None:
    payload = redis_client.get(REDIS_ANCHOR_KEY)
    if not payload:
        return None
    data = json.loads(payload)["data"]
    naive = datetime.strptime(f"{data['date']} {data['time']}", "%Y-%m-%d %H:%M:%S")
    return naive.replace(tzinfo=BERLIN_TZ)


def _load_by_service(redis_client) -> dict:
    payload = redis_client.get(REDIS_BY_SERVICE_KEY)
    return json.loads(payload)["data"] if payload else {}


def _query_course(
    client: GtiClient, service_id: str, entry: dict, anchor_start: datetime
) -> tuple[tuple | None, str, str, dict]:
    """departureCourse for one trip: (extracted course or None, error kind
    "no_query"/"api" or "", detail for the first-failure log, log info)."""
    query = _departure_query(entry, anchor_start)
    if query is None:
        detail = f"stops[0]={entry.get('stops', [None])[:1]!r}"
        return None, "no_query", detail, {}
    station_name, iso_time = query
    info = {"station": station_name, "dep_time": iso_time}
    request = {
        "station": {"type": "STATION", "name": station_name},
        "time": iso_time,
        # departureCourse wants "dlid" (e.g. "de:hvv:U1:"), not "id"
        # (the icon lineKey, e.g. "HHA-U:U1_HHA-U") - the latter is
        # only for matching against the sublines cache elsewhere.
        "lineId": entry["line"].get("dlid", ""),
        "serviceId": int(service_id),
        "showPath": True,
    }
    import requests  # lazy: the api image does not install it

    info["request"] = request
    info["started"] = time.time()
    try:
        response = client.send("departureCourse", request)
    except requests.RequestException as error:
        info["ms"] = int((time.time() - info["started"]) * 1000)
        status = getattr(getattr(error, "response", None), "status_code", None)
        info["error"] = f"HTTP {status}" if status else type(error).__name__
        time.sleep(1)
        return None, "api", f"request={request!r} error={error}", info
    info["ms"] = int((time.time() - info["started"]) * 1000)
    time.sleep(1)  # 1 req/s rate limit across all GTI endpoints
    info["legs"] = _course_legs(response)
    info["meta"] = _course_meta(response)
    extracted = _extract_course(response)
    if extracted is None:
        return None, "api", f"request={request!r} response={response!r}", info
    return extracted, "", "", info


def update_gti_shapes(
    client: GtiClient, redis_client, conn: sqlite3.Connection
) -> dict:
    """For every resolved subline not yet in subline_schedule, query
    departureCourse once, and persist its segment geometry plus scheduled
    stop offsets. While a subline still has hops without a stored segment
    (trips of a variant may skip declared stops), up to EXTRA_COURSE_TRIES
    further trips are queried, also for already resolved sublines.
    Rate-limited to 1 req/s across all calls made. Returns a
    {"resolved": n, "skipped": n, "failed": n} summary."""
    by_service = _load_by_service(redis_client)
    anchor_start = _load_anchor_start(redis_client)
    if anchor_start is None:
        print("no hvv:departures:anchor_start cached - run hvvmap-departures first")
        return {"resolved": 0, "skipped": 0, "failed": 0}

    summary = {"resolved": 0, "skipped": 0, "failed": 0, "no_query": 0}
    run_id = int(time.time())
    for key, trips in _entries_by_key(by_service).items():
        resolved = is_resolved(conn, key)
        subline = trips[0][1].get("subline") or []
        if resolved and not _has_missing_hops(conn, subline):
            summary["skipped"] += 1
            continue
        if resolved:
            candidates = _spread(trips, EXTRA_COURSE_TRIES + 1)
        else:
            candidates = trips[:1] + _spread(trips[1:], EXTRA_COURSE_TRIES)
        error, detail = "", ""
        for service_id, entry in candidates:
            extracted, error, detail, info = _query_course(
                client, service_id, entry, anchor_start
            )
            if extracted is not None and _runs_against(
                subline, _course_order(extracted[0])
            ):
                extracted, error = None, "wrong_direction"
                info["error"] = "wrong direction"
            log_course(
                conn,
                run_id,
                key,
                entry["line"].get("name", ""),
                service_id,
                info,
                "ok" if extracted else error,
                len(extracted[0]) if extracted else 0,
                redis_client,
                "new subline" if not resolved else "missing hops",
            )
            if extracted is None:
                continue
            segments, stop_offsets = extracted
            for from_id, to_id, coordinates in segments:
                store_segment(conn, from_id, to_id, coordinates)
            for from_id, to_id, coordinates in _declared_segment_bridges(
                subline, segments
            ):
                store_segment(conn, from_id, to_id, coordinates)
            if not resolved:
                store_schedule(conn, key, service_id, stop_offsets)
                resolved = True
                summary["resolved"] += 1
            if not _has_missing_hops(conn, subline):
                break
        if not resolved:
            if summary["failed"] == 0:
                print(f"first failure ({key}, {error}): {detail}")
            summary["failed"] += 1
            if error == "no_query":
                summary["no_query"] += 1
    return summary


DERIVED_MAX_PER_RUN = 20  # departureCourse calls for service variants per run


def variant_key(entry: dict) -> str:
    """Services of one line and destination that were observed at the same
    stations in the same order are taken to run the same variant."""
    ids: list[str] = []
    for stop in entry.get("stops") or []:
        station_id = (stop.get("station") or {}).get("id")
        if station_id and (not ids or ids[-1] != station_id):
            ids.append(station_id)
    return "|".join([entry["line"].get("id", ""), str(entry.get("destination")), *ids])


def _needs_course(entry: dict) -> bool:
    """No matched subline, or a replacement bus: its anchors alone cannot tell
    a direct run from one that serves every stop of the rail line."""
    return (
        not entry.get("subline")
        or (entry["line"].get("type") or {}).get("shortInfo") == "Bus"
    )


def store_variant_subline(
    conn: sqlite3.Connection, key: str, subline: list[dict]
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO variant_sublines (variant_key, subline_json, "
        "resolved_at) VALUES (?, ?, ?)",
        (key, json.dumps(subline), int(time.time())),
    )
    conn.commit()


def apply_derived_sublines(conn: sqlite3.Connection | None, by_service: dict) -> dict:
    """Replace the subline of services without one, and of replacement buses,
    by the station sequence of their variant's own departureCourse (see
    derive_unresolved_sublines)."""
    if conn is None:
        return by_service
    try:
        rows = dict(
            conn.execute("SELECT variant_key, subline_json FROM variant_sublines")
        )
    except sqlite3.OperationalError:
        return by_service
    for entry in by_service.values():
        if not _needs_course(entry):
            continue
        subline_json = rows.get(variant_key(entry))
        if subline_json:
            entry["subline"] = json.loads(subline_json)
    return by_service


def derive_unresolved_sublines(
    client: GtiClient,
    by_service: dict,
    anchor_start: datetime,
    conn: sqlite3.Connection,
    redis_client=None,
) -> dict:
    """One departureCourse per variant (see variant_key) of the services that
    need one, for stations and track. At most DERIVED_MAX_PER_RUN calls;
    failed variants are tried again next run."""
    summary = {"derived": 0, "failed": 0, "remaining": 0}
    done = {row[0] for row in conn.execute("SELECT variant_key FROM variant_sublines")}
    run_id = int(time.time())
    seen: set[str] = set()
    for service_id, entry in by_service.items():
        key = variant_key(entry)
        if not _needs_course(entry) or key in done or key in seen:
            continue
        seen.add(key)
        if summary["derived"] + summary["failed"] >= DERIVED_MAX_PER_RUN:
            summary["remaining"] += 1
            continue
        extracted, error, _, info = _query_course(
            client, service_id, entry, anchor_start
        )
        log_course(
            conn,
            run_id,
            "derived",
            entry["line"].get("name", ""),
            service_id,
            info,
            "ok" if extracted else error,
            len(extracted[0]) if extracted else 0,
            redis_client,
            "variant",
        )
        if extracted is None:
            summary["failed"] += 1
            continue
        segments, stop_offsets = extracted
        for from_id, to_id, coordinates in segments:
            store_segment(conn, from_id, to_id, coordinates)
        store_variant_subline(
            conn,
            key,
            [{"id": stop["id"], "name": stop["name"]} for stop in stop_offsets],
        )
        summary["derived"] += 1
    return summary


def store_clipped_tracks(
    conn: sqlite3.Connection, by_service: dict, stations: dict
) -> int:
    """Store tracks cut from longer stored ones (see clipped_hop_tracks) for
    every distinct subline; returns the number of hops filled."""
    sublines = {
        tuple(stop["id"] for stop in entry["subline"])
        for entry in apply_derived_sublines(conn, by_service).values()
        if entry.get("subline")
    }
    filled = 0
    for station_ids in sorted(sublines):
        for a, b, coordinates in clipped_hop_tracks(conn, station_ids, stations):
            store_segment(conn, a, b, coordinates)
            filled += 1
    return filled


def run_update(
    client: GtiClient, redis_client, conn: sqlite3.Connection
) -> tuple[dict, dict | None]:
    """Resolve new sublines and derive variant sublines; returns both
    summaries (the second is None without a cached anchor)."""
    from hvv_map.gtfs_tracks import fill_from_gtfs

    summary = update_gti_shapes(client, redis_client, conn)
    anchor_start = _load_anchor_start(redis_client)
    if anchor_start is None:
        return summary, None
    by_service = _load_by_service(redis_client)
    derived = derive_unresolved_sublines(
        client, by_service, anchor_start, conn, redis_client
    )
    stations = {s.id: s for s in load_stations(redis_client)}
    derived["clipped"] = store_clipped_tracks(conn, by_service, stations)
    derived["gtfs"] = fill_from_gtfs(conn, by_service, stations)
    return summary, derived


def main() -> None:
    """CLI: resolve every not-yet-resolved gti-live subline via
    departureCourse."""
    from hvv_map.gti_client import GtiClient
    from hvv_map.redis_client import get_redis_client

    if "--repair-wrong-direction" in sys.argv[1:]:
        schedules, segments = repair_wrong_direction(open_db())
        print(f"dropped {schedules} schedules and {segments} reversed segments")
        return
    summary, derived = run_update(GtiClient(), get_redis_client(), open_db())
    print(
        f"{summary['resolved']} newly resolved, {summary['skipped']} already "
        f"resolved, {summary['failed']} failed ({summary['no_query']} of those "
        "had no usable station/time before any API call was made)"
    )
    if derived:
        print(
            f"{derived['derived']} service variants got a subline from their "
            f"course, {derived['failed']} failed, {derived['remaining']} still waiting"
        )
        print(f"{derived['clipped']} hops filled from longer stored tracks")
        print(f"{derived['gtfs']} hops filled from GTFS shapes")


if __name__ == "__main__":
    main()
