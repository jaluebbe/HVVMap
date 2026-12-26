"""Import the OSM tracks of the transitfeeds-de track build (tracks.json)
into gti_shapes.db; they win over the GTI segments wherever drawn or used
for positions.

- osm_segments: one track per station pair, the shortest regular one (the
  through track, not a crossover variant), for lines and trips without
  platforms.
- osm_platform_segments: every track per platform pair, special routes
  (e.g. Moorkamp curve) included, for vehicle positions.
- osm_platforms: the stop point of each platform on its OSM track.

Tracks the build flags as reversal or detour are skipped. Each import
replaces the previous one.

    python -m hvv_map.osm_tracks /code/data/tracks.json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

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


def station_pair_tracks(data: dict) -> dict[tuple[str, str], list]:
    """(from_id, to_id) -> coordinates of the shortest usable track."""
    best: dict[tuple[str, str], dict] = {}
    for t in usable_tracks(data):
        if t.get("special"):
            continue
        key = (t["from_station_id"], t["to_station_id"])
        if key not in best or t["length_m"] < best[key]["length_m"]:
            best[key] = t
    return {key: t["coordinates"] for key, t in best.items()}


def import_tracks(conn: sqlite3.Connection, data: dict) -> int:
    tracks = station_pair_tracks(data)
    with conn:
        conn.execute("DELETE FROM osm_segments")
        conn.executemany(
            "INSERT INTO osm_segments (from_id, to_id, coordinates_json)"
            " VALUES (?, ?, ?)",
            [(a, b, json.dumps(c)) for (a, b), c in tracks.items()],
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
                    json.dumps(t["coordinates"]),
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


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "tracks", type=Path, help="tracks.json of the transitfeeds-de build"
    )
    args = parser.parse_args(argv)
    data = json.loads(args.tracks.read_text(encoding="utf-8"))
    count = import_tracks(open_db(), data)
    print(
        f"{count} station pairs, {len(usable_tracks(data))} platform pairs, "
        f"{len(data.get('platforms', []))} platforms imported "
        f"(OSM base {data.get('osm_base')})"
    )


if __name__ == "__main__":
    main()
