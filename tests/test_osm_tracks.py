import math
import sqlite3

import pytest

from hvv_map import gti_shapes, osm_tracks


@pytest.fixture(autouse=True)
def no_densify(monkeypatch):
    """Toy coordinates span degrees; keep their points as given."""
    monkeypatch.setattr(osm_tracks, "MAX_GAP_M", math.inf)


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


PLATFORM_DATA = {
    "tracks": [
        track("A", "Gleis 1", "B", "Gleis 1", [[0, 0], [1, 0]], 100),
        # turnback over the crossover into the other platform
        track("B", "Gleis 1", "A", "Gleis 2", [[1, 0], [0.5, 0.1], [0, 0.1]], 110),
        track("B", "Gleis 2", "C", "Gleis 1", [[1, 0], [2, 0]], 100, special=True),
    ],
    "platforms": [
        {"station_id": "A", "platform": "Gleis 1", "lon": 0.0, "lat": 0.0},
        {"station_id": "A", "platform": "Gleis 2", "lon": 0.0, "lat": 0.1},
    ],
    "issues": [],
}


def test_platform_tracks_and_stop_points():
    conn = gti_shapes.open_db(":memory:")
    osm_tracks.import_tracks(conn, PLATFORM_DATA)
    get = gti_shapes.get_osm_platform_segment
    assert get(conn, "B", "Gleis 1", "A", "2") == [[1, 0], [0.5, 0.1], [0, 0.1]]
    assert get(conn, "B", "Gleis 2", "C", "Gleis 1") == [[1, 0], [2, 0]]  # special
    assert get(conn, "B", None, "A", "Gleis 2") is None
    assert gti_shapes.get_osm_platform(conn, "A", "2") == (0.0, 0.1)
    assert gti_shapes.get_osm_platform(conn, "A", "Gleis 3") is None


def test_positions_follow_the_platform_pair():
    from hvv_map import trip_positions
    from hvv_map.stations import StationInfo
    from hvv_map.trip_position import AT_STOP, BETWEEN, Position

    conn = gti_shapes.open_db(":memory:")
    osm_tracks.import_tracks(conn, PLATFORM_DATA)
    stations = {
        s: StationInfo(id=s, name=s, city="", lon=x, lat=0.0)
        for s, x in (("A", 0.0), ("B", 1.0))
    }
    ids, plats = ["B", "A"], ["Gleis 1", "Gleis 2"]
    point, straight = trip_positions._coordinates(
        Position(BETWEEN, 0, 1.0), ids, stations, conn, {}, plats
    )
    assert point == (0, 0.1) and not straight
    # at the stop: the platform's stop point, not the station
    point, _ = trip_positions._coordinates(
        Position(AT_STOP, 1), ids, stations, conn, {}, plats
    )
    assert point == (0.0, 0.1)
    # unknown platform pair: station pair track as before
    point, _ = trip_positions._coordinates(
        Position(BETWEEN, 0, 0.5), ["A", "B"], stations, conn, {}, ["Gleis 2", "1"]
    )
    assert point == (0.5, 0)


def test_both_directions_take_separate_tracks():
    """The shortest track one way runs over the crossover onto the other
    direction's track; separate tracks win."""
    south, north = 0.0, 0.0001  # about 11 m apart
    data = {
        "tracks": [
            track("A", "Gleis 1", "B", "Gleis 1", [[0, south], [0.01, south]], 700),
            track(
                "A",
                "Gleis 2",
                "B",
                "Gleis 1",
                [[0, north], [0.009, north], [0.01, south]],
                690,
            ),
            track("B", "Gleis 2", "A", "Gleis 2", [[0.01, north], [0, north]], 700),
        ],
        "issues": [],
    }
    tracks = osm_tracks.station_pair_tracks(data)
    assert tracks[("A", "B")] == [[0, south], [0.01, south]]
    assert tracks[("B", "A")] == [[0.01, north], [0, north]]


def test_straight_track_gets_points(monkeypatch):
    monkeypatch.setattr(osm_tracks, "MAX_GAP_M", 200.0)
    coords = osm_tracks.densify([[10.0, 53.6], [10.0, 53.61]])  # about 1.1 km
    assert len(coords) == 7
    assert coords[0] == [10.0, 53.6] and coords[-1] == [10.0, 53.61]
    assert gti_shapes.is_real_track(coords)
