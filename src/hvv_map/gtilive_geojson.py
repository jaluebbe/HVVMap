"""Build the gti-live stops/lines GeoJSON layers straight from departureList
data (see departures.py) and the stored sublines.
"""

import sqlite3

from hvv_map.gti_shapes import is_real_track, osm_platforms, subline_hops
from hvv_map.lines import LINE_COLORS, replacement_bus_mode
from hvv_map.osm_active import active_tracks
from hvv_map.stations import StationInfo

# departureList's line.type.shortInfo values, mapped to our map mode keys.
_SHORT_INFO_MODE = {
    "U": "U",
    "S": "S",
    "A": "AKN",
    "Schiff": "FERRY",
    "RB": "R",
    "RE": "R",
}


def mode_for_line(line: dict) -> str:
    """Map a departureList line to our map mode key. Replacement buses
    (shortInfo "Bus") are resolved by name instead, like elsewhere."""
    short_info = (line.get("type") or {}).get("shortInfo", "")
    if short_info == "Bus":
        return replacement_bus_mode(line.get("name", ""))
    return _SHORT_INFO_MODE.get(short_info, "")


def build_stops_geojson(
    by_service: dict, stations: dict[str, StationInfo], shapes_conn=None
) -> dict:
    """One Point feature per station on a resolved subline match (see
    departures.match_sublines), with the modes and line names seen there.
    With shapes_conn also one feature (kind "platform") per OSM platform
    stop point of such a station, labelled with the GTI platform name."""
    modes_by_station: dict[str, set[str]] = {}
    lines_by_station: dict[str, set[str]] = {}
    mode_by_line: dict[str, str] = {}
    for entry in by_service.values():
        subline = entry.get("subline")
        mode = mode_for_line(entry["line"])
        if not subline or not mode:
            continue
        mode_by_line[entry["line"]["name"]] = mode
        for stop in subline:
            modes_by_station.setdefault(stop["id"], set()).add(mode)
            lines_by_station.setdefault(stop["id"], set()).add(entry["line"]["name"])

    features = []
    for station_id, modes in modes_by_station.items():
        station = stations.get(station_id)
        if station is None:
            continue
        features.append(
            {
                "type": "Feature",
                "geometry": {
                    "type": "Point",
                    "coordinates": [station.lon, station.lat],
                },
                "properties": {
                    "id": station.id,
                    # combined_name, not name: listStations sometimes splits
                    # a station's full name into name/city (e.g. name="Hbf",
                    # city="Lübeck") - combined_name is the recombined,
                    # human-readable form ("Lübeck Hbf").
                    "name": station.combined_name,
                    "modes": sorted(modes),
                    "lines": sorted(lines_by_station[station_id]),
                    "text": station.combined_name,
                },
            }
        )
    if shapes_conn is not None:
        features += _platform_features(shapes_conn, modes_by_station, mode_by_line)
    return {"type": "FeatureCollection", "features": features}


def _platform_features(shapes_conn, modes_by_station, mode_by_line) -> list[dict]:
    features, seen = [], set()
    for station_id, platform, lon, lat, lines in osm_platforms(shapes_conn):
        served = [n for n in lines if n in mode_by_line]
        modes = {mode_by_line[n] for n in served}
        modes &= modes_by_station.get(station_id, set())
        label = platform.replace("Gleis ", "Gl. ")
        point = (round(lon, 6), round(lat, 6))
        if not modes or (point, label) in seen:
            continue
        seen.add((point, label))
        features.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [lon, lat]},
                "properties": {
                    "kind": "platform",
                    "label": label,
                    "modes": sorted(modes),
                    "lines": served,
                },
            }
        )
    return features


def _subline_coordinates(
    station_ids: tuple[str, ...],
    stations: dict[str, StationInfo],
    shapes_conn: sqlite3.Connection | None,
) -> list[list[float]]:
    """Real per-segment track geometry from gti_shapes.py where a segment
    has been resolved via departureCourse, straight station-to-station line
    otherwise (or everywhere, if shapes_conn is None - no resolved data
    available yet). Built hop by hop rather than needing every station's own
    coordinate upfront: a resolved segment carries its own coordinates, so a
    declared station missing from hvv:stations (e.g. a retired platform id
    listLines' stationSequence still references, but listStations no longer
    does) only drops that one hop, not the whole line - see
    build_lines_geojson."""
    coordinates: list[list[float]] = []
    for from_id, to_id, segment in subline_hops(shapes_conn, station_ids):
        if segment is None:
            from_station = stations.get(from_id)
            to_station = stations.get(to_id)
            if from_station is None or to_station is None:
                continue  # no resolved segment and no coordinate either - skip this hop
            segment = [
                [from_station.lon, from_station.lat],
                [to_station.lon, to_station.lat],
            ]
        if coordinates and segment[0] == coordinates[-1]:
            coordinates.extend(segment[1:])
        else:
            coordinates.extend(segment)
    return coordinates


def _hop_runs(
    station_ids: tuple[str, ...], shapes_conn, active: frozenset = frozenset()
) -> list[tuple[bool | str, tuple]]:
    """Consecutive hops grouped by whether each has a real track:
    [(is_real, station ids of the run), ...]. A stored segment of just two
    points, or one with a long gap, is a straight-line fallback (typical for
    replacement buses or incomplete departureCourse tracks), so it counts as
    straight. A hop in `active` ((from, to) with platform-pair tracks in use)
    is a run of its own, kind "active". A hop may span skipped stops (see
    subline_hops)."""
    runs: list[tuple[bool | str, list[str]]] = []
    for a, b, segment in subline_hops(shapes_conn, station_ids):
        kind = "active" if (a, b) in active else is_real_track(segment)
        if runs and runs[-1][0] == kind and kind != "active":
            runs[-1][1].append(b)
        else:
            runs.append((kind, [a, b]))
    return [(kind, tuple(ids)) for kind, ids in runs]


def build_lines_geojson(
    by_service: dict,
    stations: dict[str, StationInfo],
    shapes_conn: sqlite3.Connection | None = None,
) -> dict:
    """LineStrings per distinct resolved subline (station-id sequence),
    deduplicated across repeat trips on the same route, split into runs of
    hops with a stored track and runs without (properties.straight, drawn as
    a straight station-to-station line); a hop with platform-pair tracks in
    use (osm_active.py) gets one feature per track instead - see _hop_runs() and
    _subline_coordinates(). A run is skipped only if
    that leaves fewer than two usable points - a single missing station
    doesn't drop the whole line, since a resolved segment carries its own
    coordinates regardless of hvv:stations."""
    by_station_ids: dict[tuple, dict] = {}
    for entry in by_service.values():
        subline = entry.get("subline")
        mode = mode_for_line(entry["line"])
        if not subline or len(subline) < 2 or not mode:
            continue
        line_id = entry["line"].get("id", "")
        station_ids = tuple(stop["id"] for stop in subline)
        key = (line_id, station_ids)
        info = by_station_ids.setdefault(key, {"line_names": set(), "modes": set()})
        info["line_names"].add(entry["line"].get("name", ""))
        info["modes"].add(mode)

    tracks = active_tracks(shapes_conn) if shapes_conn else {}
    drawn: set[tuple] = set()
    features = []
    for (_line_id, station_ids), info in by_station_ids.items():
        line_names = sorted(info["line_names"])
        color = LINE_COLORS.get(line_names[0], "888888")
        active = frozenset((a, b) for a, b, line in tracks if line in line_names)
        for real, run_ids in _hop_runs(station_ids, shapes_conn, active):
            if real == "active":
                a, b = run_ids
                for line in line_names:
                    for pa, pb, coordinates in tracks.get((a, b, line), []):
                        if (a, b, pa, pb, line) in drawn:
                            continue
                        drawn.add((a, b, pa, pb, line))
                        features.append(
                            _line_feature(coordinates, [line], info, color, True)
                        )
                continue
            coordinates = _subline_coordinates(run_ids, stations, shapes_conn)
            if len(coordinates) < 2:
                continue
            features.append(_line_feature(coordinates, line_names, info, color, real))
    return {"type": "FeatureCollection", "features": features}


def _line_feature(coordinates, line_names, info, color, real) -> dict:
    return {
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": coordinates},
        "properties": {
            "lines": line_names,
            "modes": sorted(info["modes"]),
            "color": f"#{color}",
            "straight": not real,
        },
    }
