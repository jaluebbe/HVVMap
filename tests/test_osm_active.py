import json
from datetime import datetime, timedelta

from hvv_map import gti_archive, gti_shapes, osm_active, osm_tracks
from hvv_map.gtilive_geojson import build_lines_geojson

AT = datetime(2026, 12, 26, 12, 0, tzinfo=gti_archive.BERLIN)


def track(a, pa, b, pb, coords):
    return {
        "from_station_id": a,
        "from_platform": pa,
        "to_station_id": b,
        "to_platform": pb,
        "coordinates": coords,
        "length_m": 100,
        "special": False,
        "lines": ["U1"],
    }


DATA = {
    "tracks": [
        track("A", "Gleis 1", "B", "Gleis 1", [[0, 0], [0.5, 0], [1, 0]]),
        track("A", "Gleis 2", "B", "Gleis 1", [[0, 1], [0.5, 0.5], [1, 0]]),
        track("A", "Gleis 3", "B", "Gleis 1", [[0, 2], [0.5, 1], [1, 0]]),
    ],
    "issues": [],
}


def setup(monkeypatch):
    monkeypatch.setattr(osm_tracks, "MAX_GAP_M", float("inf"), raising=False)
    conn = gti_shapes.open_db(":memory:")
    osm_tracks.import_tracks(conn, DATA)
    return conn, gti_archive.connect(":memory:")


def add_trip(archive, service_id, minutes_ago, platform, realtime=None, prefix=None):
    """U1 trip A -> B leaving A minutes_ago before AT."""
    day = AT.date().isoformat()
    for station, offset, plat, rt in (
        ("A", 0, platform, realtime),
        ("B", 2, "1", None),
    ):
        dep = AT.replace(minute=0) - timedelta(minutes=minutes_ago - offset)
        archive.execute(
            "INSERT INTO departures (operating_day, line_key, service_id,"
            " station_id, line_name, dep_time, platform, realtime_platform,"
            " raw, raw_hash, first_seen_at, last_seen_at, last_changed_at)"
            " VALUES (?, 'U1', ?, ?, 'U1', ?, ?, ?, '', '', '', '', '')",
            (day, service_id, station, gti_archive.iso(dep), plat, rt),
        )
    archive.execute(
        "INSERT INTO courses (operating_day, line_key, service_id, vehicle_prefix,"
        " request, response, response_hash, first_fetched_at, last_updated_at,"
        " last_changed_at) VALUES (?, 'U1', ?, ?, '{}', '{}', '', '', '', '')",
        (day, service_id, prefix),
    )


def test_recent_tracks_win_over_older_ones(monkeypatch):
    conn, archive = setup(monkeypatch)
    add_trip(archive, 1, 240, "Gleis 1")  # 4 h ago
    add_trip(archive, 2, 30, "2")
    assert osm_active.refresh(conn, archive, AT) == 1
    assert [t[:2] for t in osm_active.active_tracks(conn)[("A", "B", "U1")]] == [
        ("Gleis 2", "Gleis 1")
    ]


def test_older_tracks_count_without_recent_ones(monkeypatch):
    conn, archive = setup(monkeypatch)
    add_trip(archive, 1, 240, "Gleis 1")
    add_trip(archive, 2, 200, "Gleis 2")
    add_trip(archive, 3, 400, "Gleis 3")  # beyond IDLE_TRACKS
    osm_active.refresh(conn, archive, AT)
    assert [t[:2] for t in osm_active.active_tracks(conn)[("A", "B", "U1")]] == [
        ("Gleis 1", "Gleis 1"),
        ("Gleis 2", "Gleis 1"),
    ]


def test_realtime_platform_only_with_vehicles(monkeypatch):
    conn, archive = setup(monkeypatch)
    add_trip(archive, 1, 30, "Gleis 1", realtime="Gleis 3")
    add_trip(archive, 2, 20, "Gleis 1", realtime="Gleis 2", prefix="1")
    osm_active.refresh(conn, archive, AT)
    assert [t[:2] for t in osm_active.active_tracks(conn)[("A", "B", "U1")]] == [
        ("Gleis 1", "Gleis 1"),
        ("Gleis 2", "Gleis 1"),
    ]


def test_lines_layer_draws_each_active_track(monkeypatch):
    conn, archive = setup(monkeypatch)
    add_trip(archive, 1, 30, "Gleis 1")
    add_trip(archive, 2, 20, "Gleis 2")
    osm_active.refresh(conn, archive, AT)
    entry = {
        "line": {"id": "U1", "name": "U1", "type": {"shortInfo": "U"}},
        "subline": [{"id": "A"}, {"id": "B"}],
    }
    features = build_lines_geojson({"1": entry, "2": entry}, {}, conn)["features"]
    assert sorted(f["geometry"]["coordinates"][0] for f in features) == [[0, 0], [0, 1]]
    assert all(not f["properties"]["straight"] for f in features)
    # no active tracks: the default station-pair track
    conn.execute("DELETE FROM osm_active_tracks")
    features = build_lines_geojson({"1": entry}, {}, conn)["features"]
    assert len(features) == 1
    assert json.dumps(features[0]["geometry"]["coordinates"]) in {
        json.dumps(t["coordinates"]) for t in DATA["tracks"]
    }
