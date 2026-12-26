"""Import the OSM tracks of the transitfeeds-de track build (tracks.json)
into gti_shapes.db (table osm_segments), one track per station pair; they
win over the GTI segments wherever drawn or used for positions.

The build has one track per platform pair; per station pair the shortest
regular one is kept (the through track, not a crossover variant). Special
routes (e.g. Moorkamp curve) and tracks the build flags as reversal or
detour are skipped. Each import replaces the previous one.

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


def station_pair_tracks(data: dict) -> dict[tuple[str, str], list]:
    """(from_id, to_id) -> coordinates of the shortest usable track."""
    bad = {i["trip"] for i in data.get("issues", []) if i["kind"] in BAD_ISSUES}
    best: dict[tuple[str, str], dict] = {}
    for t in data["tracks"]:
        a = _stop(t["from_station_id"], t["from_platform"])
        b = _stop(t["to_station_id"], t["to_platform"])
        if t.get("special") or f"{a}__{b}" in bad or len(t["coordinates"]) < 2:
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
    return len(tracks)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "tracks", type=Path, help="tracks.json of the transitfeeds-de build"
    )
    args = parser.parse_args(argv)
    data = json.loads(args.tracks.read_text(encoding="utf-8"))
    count = import_tracks(open_db(), data)
    print(f"{count} station pairs imported (OSM base {data.get('osm_base')})")


if __name__ == "__main__":
    main()
