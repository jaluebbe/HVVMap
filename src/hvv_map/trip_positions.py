"""Vehicle positions from the trip table: every running trip is located with
trip_position.locate() and placed on its station or along the stored track
of its current segment."""

import json
import re
from collections import defaultdict
import traceback
import sqlite3
import time
from datetime import datetime

from hvv_map.departures import REDIS_ANCHOR_KEY, REDIS_BY_SERVICE_KEY, berlin_now
from hvv_map.departures_live import REDIS_LIVE_KEY
from hvv_map.departures_tree import parse_anchor
from hvv_map.geometry import cumulative_distances, point_at_distance
from hvv_map.gti_shapes import open_db as open_shapes_db
from hvv_map.gti_shapes import (
    get_osm_platform,
    get_osm_platform_segment,
    is_real_track,
    subline_hops,
)
from hvv_map.gtilive_geojson import _subline_coordinates
from hvv_map.lines import replacement_bus_mode
from hvv_map.redis_client import get_redis_client
from hvv_map.stations import StationInfo, by_id, load_stations
from hvv_map.trip_courses import REDIS_COURSES_KEY
from hvv_map.trip_position import (
    AT_STOP,
    BETWEEN,
    Position,
    apply_delay,
    locate,
    stops_from_row,
    timed_stops,
    timeline,
)
from hvv_map.trips import (
    COMBINED_DESTINATION,
    REDIS_VEHICLES_KEY,
    STATUS_CANCELLED,
    STATUS_MISSING,
    build_trip_table,
    destination_from_courses,
    remember_confirmed,
    remember_live_ids,
    remember_live_trips,
    remember_missing,
    remember_vehicles,
)

ICON_HEIGHT = 10
REDIS_POSITIONS_KEY = "hvv:positions_gtilive"
POSITIONS_TTL = 120
VEHICLES_TTL = 24 * 3600
POSITIONS_INTERVAL = 1.0  # seconds between recomputations
ERROR_LOG_INTERVAL = 60.0  # seconds before an identical error is logged again
RELOAD_INTERVAL = 10.0  # seconds between checks for new source data


def _track(start, end, stations, shapes_conn, cache, platforms=(None, None)):
    """(points, cumulative distances, straight) of a segment, memoized in
    `cache`; straight = no stored track, just the line between stations. The
    OSM track of the platform pair wins, e.g. a turnback over a crossover."""
    key = (start, end, *platforms)
    if key not in cache:
        own = (
            get_osm_platform_segment(
                shapes_conn, start, platforms[0], end, platforms[1]
            )
            if shapes_conn
            else None
        )
        if own:
            points = [tuple(c) for c in own]
            cache[key] = (points, cumulative_distances(points), False)
            return cache[key]
        coordinates = _subline_coordinates((start, end), stations, shapes_conn)
        points = [tuple(c) for c in coordinates]
        if len(points) < 2:
            cache[key] = None
        else:
            hops = subline_hops(shapes_conn, (start, end))
            real = any(is_real_track(segment) for _a, _b, segment in hops)
            cache[key] = (points, cumulative_distances(points), not real)
    return cache[key]


def _coordinates(
    position: Position,
    ids: list[str | None],
    stations: dict[str, StationInfo],
    shapes_conn: sqlite3.Connection | None,
    cache: dict,
    platforms: list[str | None] | None = None,
) -> tuple[tuple[float, float], bool] | None:
    """(point, straight): the platform's OSM stop point or the station at a
    stop, a point on the segment's track between stops. A stop missing from
    `stations` (e.g. a platform id) is placed at the end of the stored track
    leading to it. platforms: per stop, parallel to ids, if known."""
    platforms = platforms or [None] * len(ids)
    if position.state == AT_STOP:
        index = position.index
        stop = (
            get_osm_platform(shapes_conn, ids[index], platforms[index])
            if shapes_conn and ids[index]
            else None
        )
        if stop:
            return stop, False
        station = stations.get(ids[index] or "")
        if station:
            return (station.lon, station.lat), False
        if index > 0 and ids[index - 1] and ids[index]:
            track = _track(ids[index - 1], ids[index], stations, shapes_conn, cache)
            if track:
                return track[0][-1], track[2]
        if index + 1 < len(ids) and ids[index] and ids[index + 1]:
            track = _track(ids[index], ids[index + 1], stations, shapes_conn, cache)
            if track:
                return track[0][0], track[2]
        return None
    start, end = ids[position.index], ids[position.end_index]
    if not start or not end:
        return None
    pair = (platforms[position.index], platforms[position.end_index])
    track = _track(start, end, stations, shapes_conn, cache, pair)
    if track is None:
        return None
    points, distances, straight = track
    point = point_at_distance(points, distances, position.progress * distances[-1])
    return point, straight


def _numbers(vehicles: str | None) -> list[str]:
    """Unit numbers from a vehicles text like "DT5.1 (388), DT5.1 (340)"."""
    return re.findall(r"\((\d+)\)", vehicles or "")


def _dropped_units(row: dict) -> dict[str, dict]:
    """Units a live departure of the trip listed but its latest one no longer
    does (uncoupled on the way): unit -> the last stop that listed it."""
    listed = [
        s for s in row["stops"] if _numbers((s.get("match") or {}).get("vehicles"))
    ]
    if len(listed) < 2:
        return {}
    latest = set(_numbers(listed[-1]["match"]["vehicles"]))
    dropped = {}
    for stop in listed[:-1]:
        for unit in _numbers(stop["match"]["vehicles"]):
            if unit not in latest:
                dropped[unit] = stop
    return dropped


def _unit_numbers(row: dict) -> str:
    """U-Bahn unit numbers, e.g. "388 · 340", without uncoupled ones."""
    if row["mode"] != "U":
        return ""
    dropped = _dropped_units(row)
    return " · ".join(u for u in _numbers(row.get("vehicles")) if u not in dropped)


# Zugnummer + IN_PATH_OFFSET: the train runs in another train's path,
# swapped in or turned back (Hochbahn practice, per Jan).
IN_PATH_OFFSET = 7000


def _train_number_text(number: str) -> str:
    """ "Zugnr. 012326", noting the path it runs in for +7000 numbers."""
    if not number:
        return ""
    text = f"Zugnr. {number}"
    if int(number) % 10000 >= IN_PATH_OFFSET:
        text += f" (in der Lage von {int(number) - IN_PATH_OFFSET:06d})"
    return text


def _plan_only(row: dict) -> bool:
    """No realtime at any stop (delay, cancellation, extra) and no units: the
    position is the timetable's, not the train's."""
    if row.get("vehicles"):
        return False
    for stop in row["stops"]:
        match = stop.get("match") or {}
        if stop.get("delay") is not None or stop.get("cancelled"):
            return False
        if match.get("delay") is not None or match.get("extra"):
            return False
    return True


def _feature(
    row: dict,
    destination: str,
    position: Position,
    point,
    delay: int | None,
    straight: bool,
) -> dict:
    mode = row["mode"]
    if mode == "SEV":
        mode = replacement_bus_mode(row["line"])
    minutes = round((delay or 0) / 60)
    # second line: the U-Bahn units if known, else the vehicle model
    detail = (row.get("vehicles") if row["mode"] == "U" else None) or row.get("model")
    text = f"{destination}<br>{detail}" if detail else destination
    if row.get("train_number"):
        if row["mode"] == "U":
            text = f"{text}<br>{_train_number_text(row['train_number'])}"
        else:
            text = f"{text}<br>Zugnr. {row['train_number']}"
    plan_only = _plan_only(row)
    if plan_only:
        text = f"{text}<br>nach Fahrplan, ohne Echtzeit"
    elif minutes > 0:
        text = f"{text}<br>+{minutes} Minuten"
    if row.get("realtime_source"):
        text = f"{text}<br>Echtzeit über {row['realtime_source']}"
    icon = (
        f"https://cloud.geofox.de/icon/line?height={ICON_HEIGHT}"
        f"&lineKey={row['line_id']}&fileFormat=SVG"
    )
    if mode == "R":
        icon += "&outlined=true"
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": list(point)},
        "properties": {
            "journeyID": row["id"],
            "icon": icon,
            "iconHeight": ICON_HEIGHT,
            "line": row["line"],
            "label": destination.split("(")[0].strip(),
            "text": text,
            "progress": round(position.progress or 0, 3),
            "mode": mode,
            "delay": minutes,
            "straight": straight,
            "units": _unit_numbers(row),
            "planOnly": plan_only,
            "realtimeSource": row.get("realtime_source"),
        },
    }


def _diverted_first(stops: list[dict]) -> list[dict]:
    """Stops with served stops that come before the first cancelled one in
    time moved in front of it: GTI appends a diversion stop after the
    cancelled rest of the course (Hbf, then Berliner Tor instead of
    Hammerbrook … Neugraben)."""
    first = next((i for i, s in enumerate(stops) if s.get("cancelled")), None)
    limit = stops[first].get("at") if first is not None else None
    if not limit:
        return stops
    limit = datetime.fromisoformat(limit)
    moved = [
        s
        for s in stops[first + 1 :]
        if not s.get("cancelled")
        and s.get("at")
        and datetime.fromisoformat(s["at"]) < limit
    ]
    if not moved:
        return stops
    rest = [s for s in stops[first:] if not any(s is m for m in moved)]
    return stops[:first] + moved + rest


def _served(stops: list[dict]) -> list[dict]:
    """Stops from the first to the last one the train serves; cancelled stops
    before and after are cut, the train does not run there. After the first
    cancelled stop, a stop counts as served only if known to be (live or
    course): GTI flags only the departures it lists, e.g. a short turn."""
    stops = _diverted_first(stops)
    first = next((i for i, s in enumerate(stops) if s.get("cancelled")), len(stops))
    kept = [
        i
        for i, stop in enumerate(stops)
        if not stop.get("cancelled") and (i < first or stop.get("known", True))
    ]
    return stops[kept[0] : kept[-1] + 1] if kept else []


# A train in another's path departs where it takes over at most this long
# after the other one's planned time there.
SWAP_S = 300


def _stop_time(stop: dict) -> datetime | None:
    return datetime.fromisoformat(stop["at"]) if stop.get("at") else None


def _swapped_rows(rows: list[dict]) -> list[dict]:
    """Rows ending where a train in their path (Zugnummer +7000) starts, if
    cancelled after that stop: GTI lists a train swapped in Farmsen one stop
    further (341625 to Trabrennbahn, 348625 from Farmsen Gleis 4)."""
    by_number = {
        r["train_number"]: r
        for r in rows
        if r.get("mode") == "U" and r.get("train_number")
    }
    out = []
    for row in rows:
        number = (row.get("train_number") or "") if row.get("mode") == "U" else ""
        other = None
        if (
            number.isdigit()
            and len(number) == 6
            and int(number) % 10000 < IN_PATH_OFFSET
        ):
            other = by_number.get(f"{int(number) + IN_PATH_OFFSET:06d}")
        if other and other["stops"]:
            origin = other["stops"][0]
            start = _stop_time(origin)
            for i, stop in enumerate(row["stops"][1:-1], 1):
                at = _stop_time(stop)
                if (
                    stop["station_id"] == origin["station_id"]
                    and start
                    and at
                    and 0 <= (start - at).total_seconds() <= SWAP_S
                    and any(s.get("cancelled") for s in row["stops"][i + 1 :])
                ):
                    row = {**row, "stops": row["stops"][: i + 1], "alias_courses": []}
                    break
        out.append(row)
    return out


def _served_row(row: dict) -> dict | None:
    """The row and its wing courses cut to their served stops, ending at the
    last served stop instead of the announced destination; None if no stop
    is served."""
    stops = _served(row["stops"])
    if not stops:
        return None
    aliases = []
    for alias in row["alias_courses"]:
        served = _served(alias["stops"])
        if served:
            cut = served[-1] is not alias["stops"][-1]
            destination = served[-1]["name"] if cut else alias["destination"]
            aliases.append({**alias, "stops": served, "destination": destination})
    cut = stops[-1] is not row["stops"][-1]
    return {
        **row,
        "stops": stops,
        "alias_courses": aliases,
        "destination": stops[-1]["station"] if cut else row["destination"],
        "destination_announced": (
            stops[-1]["station"] if cut else row.get("destination_announced")
        ),
    }


def _alias_stops(alias: dict) -> list[dict]:
    return [
        {
            "name": s["name"],
            "arr": datetime.fromisoformat(s["arr"]) if s.get("arr") else None,
            "dep": datetime.fromisoformat(s["dep"]) if s.get("dep") else None,
            "delay": s.get("delay"),
        }
        for s in alias["stops"]
    ]


def _is_shared(alias: dict, position: Position) -> bool:
    """The position lies in a section the alias course shares with the trip."""
    names = [s["name"] for s in alias["stops"]]
    until = names.index(alias["shared_until"]) if alias["shared_until"] else -1
    joined = names.index(alias["shared_from"]) if alias["shared_from"] else len(names)

    def shared(index):
        return index <= until or index >= joined

    ends = (
        [position.index, position.end_index] if position.end_index else [position.index]
    )
    return all(shared(i) for i in ends)


def _label_destination(row: dict, now: datetime, ferry: bool) -> str:
    """While a coupled train runs as one, the announced destinations of both
    parts that their courses contain (e.g. "Poppenbüttel / Hamburg Airport");
    if none is left, the courses' last stops."""
    if not row.get("course_id") or row.get("course_failed"):
        return row["destination"]
    for alias in row["alias_courses"]:
        position = locate(_alias_stops(alias), now, ferry)
        if (
            position
            and position.state in (AT_STOP, BETWEEN)
            and _is_shared(alias, position)
        ):
            last = len(row["stops"]) - 1
            own = [
                {"name": s["station"], "dep": s["at"] if i < last else None}
                for i, s in enumerate(row["stops"])
            ]
            return destination_from_courses(
                [alias.get("destination_announced"), row.get("destination_announced")],
                [own, alias["stops"]],
                now,
            )
    return row["destination"]


def _drawn_by_others(trips: list[dict], now: datetime) -> tuple[set, set]:
    """(rows to skip, wing ids not to draw): one train part is drawn once.
    Skipped are a trip without a current live departure whose course belongs
    to another trip's live id, and a trip whose live id is another trip's own
    serviceId (one vehicle, two plan trips). A trip whose live id is another
    trip's wing part is skipped while the coupled train runs as one; after
    the split it draws that part instead of the other trip's wing. Of trips
    sharing one course, only the one whose serviceId it is (else a
    confirmed one) is drawn."""
    wings = {
        alias["service_id"]: (row, alias)
        for row in trips
        for alias in row["alias_courses"]
    }
    primaries = {sid: row for row in trips for sid in row.get("primary_ids") or []}
    owners = defaultdict(list)
    for row in trips:
        for sid in row.get("primary_ids") or []:
            owners[sid].append(row)
    skip, hidden = set(), set()
    for row in trips:
        ids = row.get("primary_ids") or []
        if not ids:
            course_id = row.get("course_id")
            other = primaries.get(course_id) or (wings.get(course_id) or (None,))[0]
            if other is not None and other is not row:
                skip.add(id(row))
            continue
        if any(
            other is not row and other["service_id"] == sid
            for sid in ids
            for other in owners[sid]
        ):
            # the live id is another trip's own serviceId: that trip draws it
            skip.add(id(row))
            continue
        for service_id in ids:
            owner, alias = wings.get(service_id) or (None, None)
            if owner is None or owner is row:
                continue
            position = locate(_alias_stops(alias), now, owner["mode"] == "FERRY")
            if (
                position
                and position.state in (AT_STOP, BETWEEN)
                and _is_shared(alias, position)
            ):
                skip.add(id(row))
            else:
                hidden.add(service_id)
    by_course = defaultdict(list)
    for row in trips:
        if row.get("course_id") and row["status"] not in (
            STATUS_CANCELLED,
            STATUS_MISSING,
        ):
            by_course[row["course_id"]].append(row)
    for course_id, rows in by_course.items():
        keep = (
            next((r for r in rows if r.get("service_id") == course_id), None)
            or next((r for r in rows if r.get("primary_ids")), None)
            or rows[0]
        )
        skip.update(id(r) for r in rows if r is not keep)
    return skip, hidden


def _spot(feature: dict) -> tuple:
    lon, lat = feature["geometry"]["coordinates"]
    return feature["properties"]["line"], round(lon, 4), round(lat, 4)


def _numbered_parts(parts: list[dict], meta: dict[int, tuple]) -> bool:
    numbers = [meta[id(f)][4] for f in parts]
    return all(numbers) and len(set(numbers)) == len(parts)


def _set_delay(feature: dict, minutes: int) -> None:
    props = feature["properties"]
    lines = [t for t in props["text"].split("<br>") if not t.endswith(" Minuten")]
    if minutes > 0:
        lines.append(f"+{minutes} Minuten")
    props["text"], props["delay"] = "<br>".join(lines), minutes


def _align_coupled(features: list[dict], meta: dict[int, tuple]) -> None:
    """Coupled parts with their own train numbers (S1 41233 and 48233) run
    as one: same spot and delay, that of a confirmed part (the larger), so
    _one_per_train draws them once."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for f in features:
        if id(f) in meta and meta[id(f)][4]:
            groups[meta[id(f)][5]].append(f)
    for parts in groups.values():
        if len(parts) < 2 or not _numbered_parts(parts, meta):
            continue
        confirmed = [f for f in parts if meta[id(f)][2]] or parts
        lead = max(confirmed, key=lambda f: f["properties"]["delay"])
        for f in parts:
            f["geometry"]["coordinates"] = list(lead["geometry"]["coordinates"])
            f["properties"]["progress"] = lead["properties"]["progress"]
            _set_delay(f, lead["properties"]["delay"])


def _one_per_train(features: list[dict], meta: dict[int, tuple]) -> list[dict]:
    """Main features of one line and direction at the same spot are one
    train. Confirmed trips win over trips without a current live departure
    (coupled parts after joining, when GTI lists only one of them); several
    confirmed trips are a coupled train (e.g. RE7 to Kiel and Flensburg) and
    get one feature with all destinations; of unconfirmed ones only the trip
    on its own course stays. A trip at its terminus is another train than
    one starting there (e.g. U3 at Barmbek). A coupled part with its own
    train number counts for destinations and numbers even without a live
    departure (S1 to the airport, see _align_coupled). meta: feature ->
    (direction id, destination, confirmed, on own course, train number,
    coupling key)."""
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for f in features:
        if id(f) in meta:
            terminus = bool(f["properties"].get("terminus"))
            groups[(_spot(f), meta[id(f)][0], terminus)].append(f)
    dropped = set()
    for parts in groups.values():
        if len(parts) < 2:
            continue
        confirmed = [f for f in parts if meta[id(f)][2]]
        if not confirmed:
            keep = next((f for f in parts if meta[id(f)][3]), parts[0])
            dropped.update(id(f) for f in parts if f is not keep)
            continue
        dropped.update(id(f) for f in parts if not meta[id(f)][2])
        keys = {meta[id(f)][5] for f in confirmed}
        partners = [
            f
            for f in parts
            if not meta[id(f)][2] and meta[id(f)][4] and meta[id(f)][5] in keys
        ]
        members = confirmed + partners
        first = confirmed[0]
        props = first["properties"]
        destinations = list(dict.fromkeys(meta[id(f)][1] for f in members))
        if len(destinations) > 1:
            combined = COMBINED_DESTINATION.join(destinations)
            props["text"] = props["text"].replace(meta[id(first)][1], combined, 1)
            props["label"] = COMBINED_DESTINATION.join(
                d.split("(")[0].strip() for d in destinations
            )
        if _numbered_parts(members, meta) and len(members) > 1:
            numbers = sorted((meta[id(f)][4] for f in members), key=int)
            own = f"Zugnr. {meta[id(first)][4]}"
            props["text"] = props["text"].replace(own, f"Zugnr. {'/'.join(numbers)}", 1)
        dropped.update(id(f) for f in confirmed[1:])
    return [f for f in features if id(f) not in dropped]


# Single-track sections on the U1 to Großhansdorf: a train cannot enter one
# while a train in the other direction is in it.
SINGLE_TRACK = (
    ("Buchenkamp", "Ahrensburg West"),
    ("Ahrensburg West", "Ahrensburg Ost", "Schmalenbeck"),
    ("Schmalenbeck", "Kiekut", "Großhansdorf"),
)


def _in_section(names: list[str], position: Position) -> tuple | None:
    """(section, direction, entry stop index) the train occupies, else None.
    A stop inside a section still occupies it."""
    if position.state == BETWEEN:
        i, j = position.index, position.end_index
    elif position.state == AT_STOP and 0 < position.index < len(names) - 1:
        i, j = position.index - 1, position.index + 1
    else:
        return None
    for sec in SINGLE_TRACK:
        if names[i] not in sec or names[j] not in sec:
            continue
        way = 1 if sec.index(names[j]) > sec.index(names[i]) else -1
        entry = sec[0] if way > 0 else sec[-1]
        # Entry: the last stop at or before i named like the section's start.
        index = next((k for k in range(i, -1, -1) if names[k] == entry), None)
        if index is not None and all(n in sec for n in names[index : j + 1]):
            return sec, way, index
    return None


def _single_track(
    features: list[dict], occupants: dict[int, tuple], stations: dict
) -> None:
    """Of two trains in opposite directions in one single-track section, the
    later to enter waits at its entry station. Realtime per minute shows a
    moved crossing only late. occupants: feature -> (section, direction,
    entry departure, entry station id)."""
    by_sec: dict[tuple, list] = defaultdict(list)
    for f in features:
        if id(f) in occupants:
            sec, way, dep, sid = occupants[id(f)]
            by_sec[sec].append((dep, way, sid, f))
    for trains in by_sec.values():
        if len({way for _, way, _, _ in trains}) < 2:
            continue
        trains.sort(key=lambda t: t[0])
        first = trains[0][1]
        for _, way, sid, f in trains:
            station = stations.get(sid or "")
            if way == first or not station:
                continue
            f["geometry"]["coordinates"] = [station.lon, station.lat]
            f["properties"]["progress"] = 0
            f["properties"]["straight"] = False


# Modes whose platforms are one track each: two trains on the same platform
# or track section cannot pass each other.
BLOCK_MODES = {"S", "U", "AKN"}


def _block(row: dict, position: Position, times: list) -> tuple | None:
    """(track key, entered, hold position) of a rail trip at an intermediate
    stop or between two stops with known platforms, else None. The hold
    position is the stop before, where a following train waits."""
    if row["mode"] not in BLOCK_MODES:
        return None
    stops, i = row["stops"], position.index
    if position.state == AT_STOP:
        if not 0 < i < len(stops) - 1 or not stops[i].get("platform"):
            return None
        here = stops[i]
        key = ("at", row["mode"], here["station_id"], here["platform"])
        return key, times[i][0], Position(AT_STOP, i - 1)
    a, b = stops[i], stops[i + 1]
    if not a.get("platform") or not b.get("platform"):
        return None
    key = (
        "between",
        row["mode"],
        a["station_id"],
        a["platform"],
        b["station_id"],
        b["platform"],
    )
    return key, times[i][1], Position(AT_STOP, i)


def _block_following(
    features: list[dict],
    blocks: dict[int, tuple],
    meta: dict[int, tuple],
    stations: dict,
    shapes_conn,
    cache: dict,
) -> None:
    """A train cannot catch up with the one ahead on the same track: of
    trains at one platform, or on one section with the later one not behind,
    the later one (to enter, or with the smaller delay) waits at its previous
    stop. Realtime per minute shows a knock-on delay only late. blocks:
    feature -> (track key, entered, hold position, stop ids)."""
    by_key: dict[tuple, list[dict]] = defaultdict(list)
    for f in features:
        if id(f) in blocks:
            by_key[blocks[id(f)][0]].append(f)
    for trains in by_key.values():
        if len(trains) < 2:
            continue
        trains.sort(key=lambda f: (blocks[id(f)][1], -f["properties"]["delay"]))
        ahead = trains[0]
        for f in trains[1:]:
            if meta[id(f)][5] == meta[id(ahead)][5]:
                continue  # coupled parts drawn on their own
            between = blocks[id(f)][0][0] == "between"
            if (
                between
                and f["properties"]["progress"] < ahead["properties"]["progress"]
            ):
                ahead = f
                continue
            _, _, hold, ids, plats = blocks[id(f)]
            placed = _coordinates(hold, ids, stations, shapes_conn, cache, plats)
            if not placed:
                continue
            f["geometry"]["coordinates"] = list(placed[0])
            f["properties"]["progress"] = 0
            f["properties"]["straight"] = False


def build_positions(
    table: dict,
    now: datetime,
    stations: dict[str, StationInfo],
    shapes_conn: sqlite3.Connection | None = None,
    cache: dict | None = None,
) -> dict:
    """GeoJSON FeatureCollection of the trips running at `now`. A split train
    yields one feature for the shared part and one for the other branch.
    `cache` keeps segment tracks between calls on the same data."""
    cache = {} if cache is None else cache
    features = []
    rows = [r for r in map(_served_row, _swapped_rows(table["trips"])) if r]
    skip, hidden = _drawn_by_others(rows, now)
    meta: dict[int, tuple] = {}  # see _one_per_train
    occupants: dict[int, tuple] = {}  # see _single_track
    blocks: dict[int, tuple] = {}  # see _block_following
    for row in rows:
        # a cancelled trip still runs its served part (partial cancellation)
        if row["status"] == STATUS_MISSING or id(row) in skip:
            continue
        ferry = row["mode"] == "FERRY"
        stops = stops_from_row(row)
        position = locate(stops, now, ferry)
        if position and position.state in (AT_STOP, BETWEEN):
            ids = [s["station_id"] for s in row["stops"]]
            plats = [s.get("platform") for s in row["stops"]]
            placed = _coordinates(position, ids, stations, shapes_conn, cache, plats)
            if placed:
                point, straight = placed
                delay = row["stops"][position.index]["delay"]
                destination = _label_destination(row, now, ferry)
                feature = _feature(row, destination, position, point, delay, straight)
                if position.state == AT_STOP and position.index == len(stops) - 1:
                    feature["properties"]["terminus"] = True
                here = row["stops"][position.index]
                after = row["stops"][position.index + 1 : position.index + 2]
                meta[id(feature)] = (
                    row.get("direction_id"),
                    destination,
                    bool(row.get("primary_ids")),
                    row.get("course_id") == row.get("service_id"),
                    row.get("train_number") or "",
                    # coupled parts: same line, stop, planned time and next stop
                    (
                        row["line"],
                        here["station"],
                        here.get("dep") or here.get("arr"),
                        after[0]["station"] if after else None,
                    ),
                )
                features.append(feature)
                times = timeline(apply_delay(timed_stops(stops)), ferry)
                if block := _block(row, position, times):
                    blocks[id(feature)] = (*block, ids, plats)
                names = [s["station"] for s in row["stops"]]
                if found := _in_section(names, position):
                    sec, way, entry = found
                    occupants[id(feature)] = (sec, way, times[entry][1], ids[entry])
        for alias in row["alias_courses"]:
            if alias["service_id"] in hidden:
                continue
            position = locate(_alias_stops(alias), now, ferry)
            if (
                not position
                or position.state not in (AT_STOP, BETWEEN)
                or _is_shared(alias, position)
            ):
                continue
            ids = [s["id"] for s in alias["stops"]]
            placed = _coordinates(position, ids, stations, shapes_conn, cache)
            if placed:
                point, straight = placed
                delay = alias["stops"][position.index]["delay"]
                features.append(
                    _feature(
                        {**row, "id": alias["service_id"]},
                        alias["destination"],
                        position,
                        point,
                        delay,
                        straight,
                    )
                )
    _align_coupled(features, meta)
    features = _one_feature_per_unit(_one_per_train(features, meta), rows)
    _block_following(features, blocks, meta, stations, shapes_conn, cache)
    _single_track(features, occupants, stations)
    return {"type": "FeatureCollection", "features": features}


def _one_feature_per_unit(features: list[dict], rows: list[dict]) -> list[dict]:
    """A unit on two trips belongs to the one that started later (e.g. turned
    back early as an extra trip); a trip left without units of its own then
    is no train any more."""
    starts = {r["id"]: r.get("route_start") or "" for r in rows}
    owner: dict[str, dict] = {}
    for feature in features:
        start = starts.get(feature["properties"]["journeyID"], "")
        for unit in _units_of(feature):
            other = owner.get(unit)
            if other is None or start > starts.get(
                other["properties"]["journeyID"], ""
            ):
                owner[unit] = feature
    kept = []
    for feature in features:
        units = _units_of(feature)
        own = [u for u in units if owner[u] is feature]
        if units and not own:
            continue
        feature["properties"]["units"] = " · ".join(own)
        kept.append(feature)
    return kept


def _units_of(feature: dict) -> list[str]:
    return [u for u in (feature["properties"].get("units") or "").split(" · ") if u]


class PositionsState:
    """Trip table and segment tracks, rebuilt only when the source data in
    Redis has changed (checked every RELOAD_INTERVAL)."""

    def __init__(self):
        self.raw: tuple | None = None
        self.checked = float("-inf")
        self.table: dict | None = None
        self.stations: dict[str, StationInfo] = {}
        self.tracks: dict = {}
        self.memory: dict | None = None  # trip vehicles, see trips.remember_vehicles


def _refresh(redis_client, state: PositionsState) -> bool:
    """Bring `state` up to date; False without source data."""
    if time.time() - state.checked < RELOAD_INTERVAL and state.table is not None:
        return True
    state.checked = time.time()
    keys = (REDIS_BY_SERVICE_KEY, REDIS_ANCHOR_KEY, REDIS_LIVE_KEY, REDIS_COURSES_KEY)
    raw = tuple(redis_client.get(key) for key in keys)
    plan, anchor, live, courses = raw
    if not (plan and anchor and live):
        return False
    if raw != state.raw:
        if state.memory is None:
            stored = redis_client.get(REDIS_VEHICLES_KEY)
            state.memory = json.loads(stored)["data"] if stored else {}
        state.table = build_trip_table(
            json.loads(plan)["data"],
            parse_anchor(json.loads(anchor)["data"]),
            json.loads(live)["data"],
            json.loads(courses)["data"] if courses else {},
            state.memory,
        )
        now_ts = time.time()
        changed = remember_vehicles(state.memory, state.table, now_ts)
        changed = remember_live_trips(state.memory, state.table, now_ts) or changed
        changed = remember_missing(state.memory, state.table, now_ts) or changed
        changed = remember_live_ids(state.memory, state.table, now_ts) or changed
        changed = remember_confirmed(state.memory, state.table, now_ts) or changed
        if changed:
            redis_client.set(
                REDIS_VEHICLES_KEY,
                json.dumps({"fetched_at": int(time.time()), "data": state.memory}),
                ex=VEHICLES_TTL,
            )
        state.stations = by_id(load_stations(redis_client))
        state.tracks = {}
        state.raw = raw
    return True


def run_positions(
    redis_client,
    shapes_conn: sqlite3.Connection | None,
    now: datetime | None = None,
    state: PositionsState | None = None,
) -> int:
    """Compute from the data in Redis and store under REDIS_POSITIONS_KEY;
    returns the number of vehicles. Pass the same `state` on repeated calls."""
    state = state or PositionsState()
    if not _refresh(redis_client, state):
        return 0
    collection = build_positions(
        state.table, now or berlin_now(), state.stations, shapes_conn, state.tracks
    )
    redis_client.set(
        REDIS_POSITIONS_KEY,
        json.dumps({"fetched_at": int(time.time()), "data": collection}),
        ex=POSITIONS_TTL,
    )
    return len(collection["features"])


def run_loop(interval: float = POSITIONS_INTERVAL) -> None:
    """Endless recomputation; opens its own connections (thread-safe use)."""
    redis_client = get_redis_client()
    shapes_conn = open_shapes_db()
    state = PositionsState()
    last_error = ("", 0.0)
    while True:
        started = time.time()
        try:
            run_positions(redis_client, shapes_conn, state=state)
        except Exception:  # keep the loop alive across bad data
            message = traceback.format_exc()
            if (
                message != last_error[0]
                or started - last_error[1] >= ERROR_LOG_INTERVAL
            ):
                print(f"[hvvmap-trip-positions] {message}", flush=True)
                last_error = (message, started)
        time.sleep(max(0.0, interval - (time.time() - started)))


def main() -> None:
    """Compute once and print the number of vehicles."""
    conn = open_shapes_db()
    try:
        print(run_positions(get_redis_client(), conn))
    finally:
        conn.close()
