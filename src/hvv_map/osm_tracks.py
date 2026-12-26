"""Import the OSM tracks of the transitfeeds-de track build (tracks.json)
into gti_shapes.db; they win over the GTI segments wherever drawn or used
for positions.

- osm_segments: one regular track per station pair and direction (on double
  track one per direction, not a crossover variant), for lines and trips
  without platforms.
- osm_platform_segments: every track per platform pair, special routes
  (e.g. Moorkamp curve) included, for vehicle positions.
- osm_segments_in_use: per station pair and direction the platform pair
  most trips of the last days used (GTI courses in the archive), refreshed
  by the fetcher; wins over osm_segments, so the lines layer follows
  platform changes (e.g. a closed platform) and stays continuous through
  stations with more than two platforms.
- osm_platforms: the stop point of each platform on its OSM track.

Tracks the build flags as reversal or detour are skipped. Each import
replaces the previous one.

    python -m hvv_map.osm_tracks /code/data/tracks.json
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from hvv_map import gti_archive
from hvv_map.gti_shapes import open_db, platform_name
from hvv_map.trip_courses import parse_course

BAD_ISSUES = {"reversal", "detour"}


def _stop(station: str, platform: str) -> str:
    return f"{station}_{platform.replace('Gleis ', '')}"


def usable_tracks(data: dict) -> list[dict]:
    """Tracks of the build without reversal/detour issues."""
    bad = {i["trip"] for i in data.get("issues", []) if i["kind"] in BAD_ISSUES}
    return [
        t
        for t in data["tracks"]
        if len(t["coordinates"]) >= 2
        and f"{_stop(t['from_station_id'], t['from_platform'])}__"
        f"{_stop(t['to_station_id'], t['to_platform'])}"
        not in bad
    ]


# Of two direction combinations, separated tracks win if they lie this much
# further apart; otherwise the shorter pair wins.
SEPARATION_MARGIN_M = 1.0


def _xy(lon: float, lat: float) -> tuple[float, float]:
    return lon * 111320 * math.cos(math.radians(lat)), lat * 110540


def _point_line_distance(p, line) -> float:
    best = math.inf
    for a, b in zip(line, line[1:]):
        dx, dy = b[0] - a[0], b[1] - a[1]
        length2 = dx * dx + dy * dy
        t = 0.0 if not length2 else ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length2
        t = max(0.0, min(1.0, t))
        best = min(best, math.dist(p, (a[0] + t * dx, a[1] + t * dy)))
    return best


def _median_distance(points: list, line: list) -> float:
    d = sorted(_point_line_distance(p, line) for p in points)
    return d[len(d) // 2]


def separation(one: list, other: list) -> float:
    """How far apart two tracks lie (m): mean of the median distances of each
    track's points to the other track."""
    a = [_xy(*c) for c in one]
    b = [_xy(*c) for c in other]
    return (_median_distance(a, b) + _median_distance(b, a)) / 2


MAX_GAP_M = 200.0  # longer straight OSM pieces get extra points


def densify(coords: list) -> list:
    """Points every MAX_GAP_M on long straight pieces: a straight OSM track of
    two points would otherwise count as a straight-line fallback (see
    gti_shapes.is_real_track)."""
    out = [coords[0]]
    for a, b in zip(coords, coords[1:]):
        gap = math.dist(_xy(*a), _xy(*b))
        steps = math.ceil(gap / MAX_GAP_M)
        out.extend(
            [
                round(a[0] + (b[0] - a[0]) * k / steps, 7),
                round(a[1] + (b[1] - a[1]) * k / steps, 7),
            ]
            for k in range(1, steps)
        )
        out.append(b)
    return out


def station_pair_tracks(data: dict) -> dict[tuple[str, str], list]:
    """(from_id, to_id) -> coordinates, one regular track per direction. Where
    both directions exist, the two tracks lying furthest apart are taken
    (double track: one per direction, no crossover variant), else the
    shortest."""
    options: dict[tuple[str, str], list[dict]] = {}
    for t in usable_tracks(data):
        if not t.get("special"):
            options.setdefault((t["from_station_id"], t["to_station_id"]), []).append(t)
    chosen: dict[tuple[str, str], dict] = {}
    for (a, b), forward in options.items():
        if (a, b) in chosen:
            continue
        backward = options.get((b, a))
        if not backward:
            chosen[(a, b)] = min(forward, key=lambda t: t["length_m"])
            continue
        pairs = [(f, r) for f in forward for r in backward]
        widest = max(separation(f["coordinates"], r["coordinates"]) for f, r in pairs)
        f, r = min(
            (
                (f, r)
                for f, r in pairs
                if separation(f["coordinates"], r["coordinates"])
                >= widest - SEPARATION_MARGIN_M
            ),
            key=lambda fr: fr[0]["length_m"] + fr[1]["length_m"],
        )
        chosen[(a, b)], chosen[(b, a)] = f, r
    return {key: t["coordinates"] for key, t in chosen.items()}


def import_tracks(conn: sqlite3.Connection, data: dict) -> int:
    tracks = station_pair_tracks(data)
    with conn:
        conn.execute("DELETE FROM osm_segments")
        conn.executemany(
            "INSERT INTO osm_segments (from_id, to_id, coordinates_json)"
            " VALUES (?, ?, ?)",
            [(a, b, json.dumps(densify(c))) for (a, b), c in tracks.items()],
        )
        conn.execute("DELETE FROM osm_platform_segments")
        conn.executemany(
            "INSERT OR REPLACE INTO osm_platform_segments VALUES (?, ?, ?, ?, ?)",
            [
                (
                    t["from_station_id"],
                    t["from_platform"],
                    t["to_station_id"],
                    t["to_platform"],
                    json.dumps(densify(t["coordinates"])),
                )
                for t in usable_tracks(data)
            ],
        )
        conn.execute("DELETE FROM osm_platforms")
        conn.executemany(
            "INSERT OR REPLACE INTO osm_platforms VALUES (?, ?, ?, ?)",
            [
                (p["station_id"], p["platform"], p["lon"], p["lat"])
                for p in data.get("platforms", [])
            ],
        )
    return len(tracks)


USAGE_DAYS = 2  # operating days of courses counted
MIN_TRIPS = 3  # fewer trips over a platform pair: keep the default track


def platform_usage(archive: sqlite3.Connection, stations: set[str]) -> Counter:
    """Trips per (from_id, from_platform, to_id, to_platform) between
    neighbouring stops of the archived courses of the last USAGE_DAYS."""
    since = (date.today() - timedelta(days=USAGE_DAYS - 1)).isoformat()
    usage: Counter = Counter()
    rows = archive.execute(
        "SELECT response FROM courses WHERE operating_day >= ?", (since,)
    )
    for (response,) in rows:
        try:
            stops = parse_course(json.loads(response)) or []
        except (ValueError, TypeError, AttributeError):
            continue
        for a, b in zip(stops, stops[1:]):
            if (
                a["id"] in stations
                and b["id"] in stations
                and a["platform"]
                and b["platform"]
                and not a["cancelled"]
                and not b["cancelled"]
            ):
                usage[
                    (
                        a["id"],
                        platform_name(a["platform"]),
                        b["id"],
                        platform_name(b["platform"]),
                    )
                ] += 1
    return usage


def refresh_in_use(conn: sqlite3.Connection, archive: sqlite3.Connection) -> int:
    """Rebuild osm_segments_in_use from the archive; number of station pairs."""
    tracks = {
        (a, pa, b, pb): coords
        for a, pa, b, pb, coords in conn.execute(
            "SELECT from_id, from_platform, to_id, to_platform, coordinates_json"
            " FROM osm_platform_segments WHERE from_id != to_id"
        )
    }
    stations = {k[0] for k in tracks} | {k[2] for k in tracks}
    best: dict[tuple[str, str], tuple[int, str]] = {}
    for key, trips in platform_usage(archive, stations).items():
        if key in tracks and trips >= MIN_TRIPS:
            pair = (key[0], key[2])
            if pair not in best or trips > best[pair][0]:
                best[pair] = (trips, tracks[key])
    with conn:
        conn.execute("DELETE FROM osm_segments_in_use")
        conn.executemany(
            "INSERT INTO osm_segments_in_use VALUES (?, ?, ?, ?)",
            [(a, b, coords, trips) for (a, b), (trips, coords) in best.items()],
        )
    return len(best)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "tracks", type=Path, help="tracks.json of the transitfeeds-de build"
    )
    args = parser.parse_args(argv)
    data = json.loads(args.tracks.read_text(encoding="utf-8"))
    conn = open_db()
    count = import_tracks(conn, data)
    print(
        f"{count} station pairs, {len(usable_tracks(data))} platform pairs, "
        f"{len(data.get('platforms', []))} platforms imported "
        f"(OSM base {data.get('osm_base')})"
    )
    archive = gti_archive.connection()
    if archive is not None:
        print(f"{refresh_in_use(conn, archive)} station pairs by platforms in use")


if __name__ == "__main__":
    main()
