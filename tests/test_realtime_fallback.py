import json
from datetime import datetime, timezone

import pytest

import hvv_map.realtime_fallback as rf

NOW = datetime(2027, 1, 4, 10, 0).timestamp()


def write(tmp_path, monkeypatch, stops, sources=None):
    path = tmp_path / "realtime_stops.json"
    sources = sources or {name: {"ts": NOW - 60} for name in rf.MAX_AGE_S}
    path.write_text(json.dumps({"generated": NOW, "sources": sources, "stops": stops}))
    monkeypatch.setattr(rf, "REALTIME_FILE", str(path))
    rf._cache.update(mtime=None, data=None)


def entry(delay, cancelled=0):
    return {"delay": delay, "cancelled": cancelled, "platform": None}


def row(line="U1", mode="U", delays=(None, None, None)):
    times = ["2027-01-04T10:00", "2027-01-04T10:02", "2027-01-04T10:04"]
    return {
        "line": line,
        "mode": mode,
        "max_delay": None,
        "stops": [
            {
                "station_id": f"Master:{i}",
                "at": t,
                "delay": d,
                "cancelled": False,
                "match": None,
            }
            for i, (t, d) in enumerate(zip(times, delays))
        ],
    }


GIDS = {f"Master:{i}": f"de:02000:{i}" for i in range(3)}


def test_plan_only_row_takes_delfi_delays(tmp_path, monkeypatch):
    write(tmp_path, monkeypatch, {
        "U1|de:02000:0|2027-01-04T10:00": {"delfi": entry(60), "siri_vbn": entry(120)},
        "U1|de:02000:1|2027-01-04T10:02": {"delfi": entry(90)},
        "U1|de:02000:2|2027-01-04T10:04": {"delfi": entry(None, 1)},
    })  # fmt: skip
    r = row()
    rf.apply(r, GIDS, NOW)
    assert [s["delay"] for s in r["stops"]] == [60, 90, None]
    assert not any(s["cancelled"] for s in r["stops"])  # cancellations are never taken
    assert r["realtime_source"] == "DELFI" and r["max_delay"] == 90


def test_rows_with_gti_realtime_stay_unchanged(tmp_path, monkeypatch):
    write(tmp_path, monkeypatch, {
        "U1|de:02000:0|2027-01-04T10:00": {"delfi": entry(60)},
        "U1|de:02000:1|2027-01-04T10:02": {"delfi": entry(90)},
    })  # fmt: skip
    r = row(delays=(0, None, None))
    rf.apply(r, GIDS, NOW)
    assert [s["delay"] for s in r["stops"]] == [
        0,
        None,
        None,
    ] and "realtime_source" not in r


def test_one_matching_stop_is_not_enough(tmp_path, monkeypatch):
    write(
        tmp_path, monkeypatch, {"U1|de:02000:0|2027-01-04T10:00": {"delfi": entry(60)}}
    )
    r = row()
    rf.apply(r, GIDS, NOW)
    assert "realtime_source" not in r


def test_stale_source_is_skipped_for_the_next(tmp_path, monkeypatch):
    stops = {
        "S1|de:02000:0|2027-01-04T10:00": {"siri": entry(120), "delfi": entry(60)},
        "S1|de:02000:1|2027-01-04T10:02": {"siri": entry(120), "delfi": entry(60)},
    }
    write(
        tmp_path,
        monkeypatch,
        stops,
        {"siri": {"ts": NOW - 900}, "delfi": {"ts": NOW - 30}},
    )
    stops = [
        ("de:02000:0", datetime(2027, 1, 4, 10, 0)),
        ("de:02000:1", datetime(2027, 1, 4, 10, 2)),
    ]
    assert rf.lookup("S1", "S", stops, NOW) == ("delfi", {0: 60, 1: 60})


@pytest.mark.parametrize("mode, source", [("S", "siri"), ("U", "delfi")])
def test_source_order_per_mode(tmp_path, monkeypatch, mode, source):
    keys = ["X|de:02000:0|2027-01-04T10:00", "X|de:02000:1|2027-01-04T10:02"]
    write(
        tmp_path,
        monkeypatch,
        {k: {"siri": entry(120), "delfi": entry(60)} for k in keys},
    )
    stops = [
        ("de:02000:0", datetime(2027, 1, 4, 10, 0)),
        ("de:02000:1", datetime(2027, 1, 4, 10, 2)),
    ]
    assert rf.lookup("X", mode, stops, NOW)[0] == source


def test_without_file_nothing_happens(monkeypatch):
    monkeypatch.setattr(rf, "REALTIME_FILE", "")
    r = row()
    rf.apply(r, GIDS, NOW)
    assert "realtime_source" not in r


def test_local_epoch_ignores_the_host_time_zone(monkeypatch):
    import time

    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        wall = datetime(2027, 1, 4, 10, 0)  # Berlin, UTC+1
        assert (
            rf.local_epoch(wall)
            == datetime(2027, 1, 4, 9, 0, tzinfo=timezone.utc).timestamp()
        )
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()


def test_regional_delays_replace_gti_where_the_source_has_them(tmp_path, monkeypatch):
    write(tmp_path, monkeypatch, {
        "RE7|de:02000:0|2027-01-04T10:00": {"delfi": entry(180)},
        "RE7|de:02000:1|2027-01-04T10:02": {"delfi": entry(240)},
    })  # fmt: skip
    r = row(line="RE7", mode="R", delays=(60, 60, 60))
    rf.apply(r, GIDS, NOW)
    assert [s["delay"] for s in r["stops"]] == [180, 240, 60]
    assert r["realtime_source"] == "DELFI" and r["max_delay"] == 240


def test_primary_live_needs_a_fresh_source(tmp_path, monkeypatch):
    write(tmp_path, monkeypatch, {}, {"delfi": {"ts": NOW - 60}})
    assert rf.primary_live("R", NOW) and not rf.primary_live("U", NOW)
    write(
        tmp_path,
        monkeypatch,
        {},
        {"delfi": {"ts": NOW - 900}, "siri": {"ts": NOW - 900}},
    )
    assert not rf.primary_live("R", NOW)


def s_row(n=5):
    times = [f"2027-01-04T10:{2 * i:02d}" for i in range(n)]
    return {
        "line": "S3",
        "mode": "S",
        "max_delay": None,
        "stops": [
            {
                "station_id": f"Master:{i}",
                "at": t,
                "delay": None,
                "cancelled": False,
                "match": None,
            }
            for i, t in enumerate(times)
        ],
    }


S_GIDS = {f"Master:{i}": f"de:02000:{i}" for i in range(5)}


def s_key(i):
    return f"S3|de:02000:{i}|2027-01-04T10:{2 * i:02d}"


def test_s_bahn_takes_siri_cancellation_runs(tmp_path, monkeypatch):
    write(tmp_path, monkeypatch, {
        s_key(0): {"siri": entry(0)},
        s_key(2): {"siri": entry(None, 1)},
        s_key(3): {"siri": entry(None, 1)},
        s_key(4): {"siri": entry(None, 1)},
    })  # fmt: skip
    r = s_row()
    rf.apply(r, S_GIDS, NOW)
    assert [s["cancelled"] for s in r["stops"]] == [False, False, True, True, True]
    assert r["realtime_source"] == "SIRI"


def test_single_skipped_stop_is_not_taken(tmp_path, monkeypatch):
    write(tmp_path, monkeypatch, {
        s_key(1): {"siri": entry(0)},
        s_key(2): {"siri": entry(None, 1)},
        s_key(3): {"siri": entry(0)},
        s_key(4): {"siri": entry(None, 1)},
    })  # fmt: skip
    r = s_row()
    rf.apply(r, S_GIDS, NOW)
    assert not any(s["cancelled"] for s in r["stops"])


def test_cancellations_need_fresh_siri(tmp_path, monkeypatch):
    stops = {s_key(i): {"siri": entry(None, 1)} for i in range(3)}
    write(tmp_path, monkeypatch, stops, {"siri": {"ts": NOW - 3600}})
    r = s_row()
    rf.apply(r, S_GIDS, NOW)
    assert not any(s["cancelled"] for s in r["stops"])


def test_only_longer_runs_override_gti_realtime(tmp_path, monkeypatch):
    write(tmp_path, monkeypatch, {s_key(i): {"siri": entry(None, 1)} for i in range(2)})
    r = s_row()
    r["stops"][4]["delay"] = 0
    rf.apply(r, S_GIDS, NOW)
    assert not any(s["cancelled"] for s in r["stops"])
    write(tmp_path, monkeypatch, {s_key(i): {"siri": entry(None, 1)} for i in range(3)})
    r = s_row()
    r["stops"][2]["delay"] = 0
    rf.apply(r, S_GIDS, NOW)
    assert [s["cancelled"] for s in r["stops"]] == [True, True, True, False, False]
    assert r["stops"][2]["delay"] is None


def test_delfi_cancellations_are_not_taken_for_s_bahn(tmp_path, monkeypatch):
    write(
        tmp_path, monkeypatch, {s_key(i): {"delfi": entry(None, 1)} for i in range(3)}
    )
    r = s_row()
    rf.apply(r, S_GIDS, NOW)
    assert not any(s["cancelled"] for s in r["stops"])
