import sqlite3

from hvv_map import gti_shapes, osm_tracks


def track(a, pa, b, pb, coords, length, special=False):
    return {
        "from_station_id": a,
        "from_platform": pa,
        "to_station_id": b,
        "to_platform": pb,
        "coordinates": coords,
        "length_m": length,
        "special": special,
        "lines": ["U1"],
    }


DATA = {
    "tracks": [
        track("A", "Gleis 1", "B", "Gleis 1", [[0, 0], [1, 0]], 100),
        track("A", "Gleis 2", "B", "Gleis 1", [[0, 0], [0.5, 1], [1, 0]], 140),
        track("B", "Gleis 2", "C", "Gleis 2", [[1, 0], [2, 0]], 100),
        track("C", "Gleis 1", "D", "Gleis 1", [[2, 0], [3, 0]], 100, special=True),
    ],
    "issues": [{"trip": "B_2__C_2", "kind": "reversal", "value": 170}],
}


def test_shortest_regular_track_per_station_pair():
    tracks = osm_tracks.station_pair_tracks(DATA)
    assert tracks == {("A", "B"): [[0, 0], [1, 0]]}


def test_import_replaces_and_wins_over_gti():
    conn = gti_shapes.open_db(":memory:")
    gti_shapes.store_segment(conn, "A", "B", [[0, 0], [0.4, 0.1], [1, 0]])
    gti_shapes.store_segment(conn, "B", "C", [[1, 0], [1.5, 0.1], [2, 0]])
    conn.execute("INSERT INTO osm_segments VALUES ('X', 'Y', '[[0, 0], [1, 1]]')")
    assert osm_tracks.import_tracks(conn, DATA) == 1
    assert gti_shapes.get_osm_segment(conn, "X", "Y") is None
    hops = gti_shapes.subline_hops(conn, ("A", "B", "C"))
    assert hops == [
        ("A", "B", [[0, 0], [1, 0]]),
        ("B", "C", [[1, 0], [1.5, 0.1], [2, 0]]),
    ]
    # reversed OSM track for the opposite direction without own segment
    assert gti_shapes.subline_hops(conn, ("B", "A"))[0][2] == [[1, 0], [0, 0]]
    # the GTI segment itself is untouched
    assert gti_shapes.get_segment(conn, "A", "B") == [[0, 0], [0.4, 0.1], [1, 0]]


def test_database_without_osm_table():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE segments (from_id TEXT, to_id TEXT, coordinates_json TEXT, "
        "last_seen INTEGER)"
    )
    conn.execute("INSERT INTO segments VALUES ('A', 'B', '[[0, 0], [1, 0]]', 0)")
    assert gti_shapes.get_track(conn, "A", "B") == [[0, 0], [1, 0]]
