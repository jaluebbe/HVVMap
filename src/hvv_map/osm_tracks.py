"""Import the OSM tracks of the transitfeeds-de track build (tracks.json)
into gti_shapes.db; they win over the GTI segments wherever drawn or used
for positions.

- osm_segments: one regular track per station pair and direction (on double
  track one per direction, not a crossover variant), for lines and trips
  without platforms.
- osm_platform_segments: every track per platform pair, special routes
  (e.g. Moorkamp curve) included, for vehicle positions and the lines
  layer.
- osm_platforms: the stop point of each platform on its OSM track and the
  lines of its tracks, for vehicle positions and platform labels.

Which platform-pair tracks the lines layer draws: osm_active.py.

Tracks the build flags as reversal or detour are skipped. Each import
replaces the previous one.

    python -m hvv_map.osm_tracks /code/data/tracks.json
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
from pathlib import Path

from hvv_map import gti_archive, osm_active
from hvv_map.gti_shapes import open_db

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
        lines: dict[tuple[str, str], set[str]] = {}
        for t in usable_tracks(data):
            for end in ("from", "to"):
                key = (t[f"{end}_station_id"], t[f"{end}_platform"])
                lines.setdefault(key, set()).update(t.get("lines") or [])
        conn.execute("DELETE FROM osm_platforms")
        conn.executemany(
            "INSERT OR REPLACE INTO osm_platforms VALUES (?, ?, ?, ?, ?)",
            [
                (
                    p["station_id"],
                    p["platform"],
                    p["lon"],
                    p["lat"],
                    json.dumps(sorted(lines.get((p["station_id"], p["platform"]), ()))),
                )
                for p in data.get("platforms", [])
            ],
        )
    return len(tracks)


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
        print(f"{osm_active.refresh(conn, archive)} platform-pair tracks in use")


if __name__ == "__main__":
    main()
