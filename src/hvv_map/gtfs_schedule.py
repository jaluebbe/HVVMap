"""Parse a static GTFS feed (routes, stops, trips, stop times and shapes of
the modes shown) into an in-memory schedule, for gtfs_tracks.

Two feeds: the DELFI Hamburg extract of transitfeeds-de (zip as stored) and
the HVV feed (unzipped directory). Rail routes get their mode from the line
name in both; the HVV feed's replacement buses and ferries from fixed IDs."""

import csv
import io
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from hvv_map.gtfs_lines import FERRY_AGENCY
from hvv_map.lines import replacement_bus_mode

csv.field_size_limit(10_000_000)

# Replacement buses (route_type=3, normally excluded) shown grouped with the
# line they replace. route_id -> forced mode. Confirmed against the live GTI
# API's listLines, ported from the earlier hvv_gtfs.py experiment.
SPECIAL_BUS_ROUTES = {
    "13881_3": "U",
    "8956_3": "U",  # U1-DIREKT, U1-ERSATZ
    "14131_3": "AKN",
    "13071_3": "AKN",
    "11796_3": "AKN",  # A1-SEV, A2-SEV, A3-Bus
    "14476_3": "S",  # S5-SEV
    "11710_3": "R",  # RB61-SEV
    "14841_3": "R",  # RB71-SEV
    "11334_3": "R",  # RE80-SEV
}


def _is_rail(route_type: str) -> bool:
    """Basic or extended GTFS rail type (DELFI: 106 regional, 109 suburban,
    400-405 urban; HVV: 2, 109, 402); buses are left out, as replacement
    buses can carry the rail line's name."""
    return route_type in ("0", "1", "2") or (
        route_type.isdigit()
        and (100 <= int(route_type) <= 117 or 400 <= int(route_type) <= 405)
    )


def _mode_for_route(route: dict) -> str:
    if route["route_id"] in SPECIAL_BUS_ROUTES:
        return SPECIAL_BUS_ROUTES[route["route_id"]]
    if route["route_type"] == "1200":
        return "FERRY" if route.get("agency_id") == FERRY_AGENCY else ""
    if _is_rail(route["route_type"]):
        return replacement_bus_mode(route["route_short_name"])
    return ""


def _is_route_of_interest(row: dict) -> bool:
    return bool(_mode_for_route(row))


def _parse_gtfs_time_to_seconds(value: str) -> int:
    hours, minutes, seconds = value.split(":")
    return int(hours) * 3600 + int(minutes) * 60 + int(seconds)


@dataclass
class Schedule:
    routes: dict  # route_id -> row
    stops: dict  # stop_id -> row
    trips: dict  # trip_id -> row
    trip_stop_times: dict  # trip_id -> [(seq, stop_id, arrival_s, departure_s), ...]
    shapes: dict = field(
        default_factory=dict
    )  # shape_id -> [(lon, lat), ...], only for used trips


@contextmanager
def _table(source: Path, name: str):
    """Text stream of a GTFS table in a directory or zip; None if missing."""
    if source.is_dir():
        path = source / name
        if not path.is_file():
            yield None
            return
        with open(path, encoding="utf-8-sig") as f:
            yield f
        return
    with zipfile.ZipFile(source) as z:
        member = next((n for n in z.namelist() if n.rsplit("/", 1)[-1] == name), None)
        if member is None:
            yield None
            return
        with z.open(member) as raw:
            yield io.TextIOWrapper(raw, encoding="utf-8-sig")


def load_schedule(source: str | Path) -> Schedule:
    """Schedule from a GTFS directory or zip."""
    source = Path(source)

    routes = {}
    with _table(source, "routes.txt") as f:
        for row in csv.DictReader(f):
            if _is_route_of_interest(row):
                routes[row["route_id"]] = row

    stops = {}
    with _table(source, "stops.txt") as f:
        for row in csv.DictReader(f):
            stops[row["stop_id"]] = row

    trips = {}
    with _table(source, "trips.txt") as f:
        for row in csv.DictReader(f):
            if row["route_id"] in routes:
                trips[row["trip_id"]] = row

    trip_stop_times: dict = {}
    with _table(source, "stop_times.txt") as f:
        for row in csv.DictReader(f):
            trip_id = row["trip_id"]
            if trip_id not in trips:
                continue
            trip_stop_times.setdefault(trip_id, []).append(
                (
                    int(row["stop_sequence"]),
                    row["stop_id"],
                    _parse_gtfs_time_to_seconds(row["arrival_time"]),
                    _parse_gtfs_time_to_seconds(row["departure_time"]),
                )
            )
    for rows in trip_stop_times.values():
        rows.sort(key=lambda r: r[0])

    # Only the shapes actually used by a trip of interest are kept - the
    # full feed's shapes.txt also covers the regional bus network and can be
    # very large, so unrelated rows are skipped while streaming instead of
    # loaded and discarded afterwards.
    needed_shape_ids = {
        trip["shape_id"] for trip in trips.values() if trip.get("shape_id")
    }
    shapes: dict = {}
    raw_points: dict = {}
    with _table(source, "shapes.txt") as f:
        if f is not None and needed_shape_ids:
            for row in csv.DictReader(f):
                shape_id = row["shape_id"]
                if shape_id not in needed_shape_ids:
                    continue
                raw_points.setdefault(shape_id, []).append(
                    (
                        int(row["shape_pt_sequence"]),
                        float(row["shape_pt_lon"]),
                        float(row["shape_pt_lat"]),
                    )
                )
        for shape_id, points in raw_points.items():
            points.sort(key=lambda p: p[0])
            shapes[shape_id] = [(lon, lat) for _, lon, lat in points]

    return Schedule(
        routes=routes,
        stops=stops,
        trips=trips,
        trip_stop_times=trip_stop_times,
        shapes=shapes,
    )


def mode_for_trip(schedule: Schedule, trip: dict) -> str:
    return _mode_for_route(schedule.routes[trip["route_id"]])
