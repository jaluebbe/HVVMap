import json
from datetime import datetime

import hvv_map.departures_live as live
from hvv_map.departures_live import fetch_live_departures

START = datetime(2026, 10, 17, 0, 20, 0)


class _FakeClient:
    def __init__(self, fail_on=()):
        self.requests = []
        self.fail_on = set(fail_on)

    def send(self, endpoint, request):
        index = len(self.requests)
        self.requests.append((endpoint, request))
        if index in self.fail_on:
            return {"returnCode": "ERROR_TEXT"}
        return {
            "returnCode": "OK",
            "departures": [
                {
                    "station": {"id": request["stations"][0]["name"]},
                    "serviceId": index,
                    "timeOffset": 1,
                    "line": {"name": "RE8" if index else "U1"},
                },
                {
                    "station": {"id": "x"},
                    "serviceId": 100 + index,
                    "timeOffset": 2,
                    "line": {"name": "ICE 1"},
                },
            ],
        }


def test_fetch_live_departures_splits_each_category_into_small_requests(monkeypatch):
    monkeypatch.setattr(live.time, "sleep", lambda _: None)
    client = _FakeClient()

    data = fetch_live_departures(client, START)

    expected = []
    for stations, types in live.LIVE_CATEGORIES:
        chunks = -(-len(stations) // live._chunk_size(types))
        expected += [types] * chunks
    assert [r["serviceTypes"] for _, r in client.requests] == expected
    for endpoint, request in client.requests:
        assert endpoint == "departureList"
        assert request["useRealtime"] is True
        size = live._chunk_size(request["serviceTypes"])
        assert 0 < len(request["stations"]) <= size
        assert request["maxTimeOffset"] == (
            live.LIVE_WINDOW_MINUTES
            if request["serviceTypes"] in live.CORE_SERVICE_TYPES
            else live.LIVE_WINDOW_LONG_MINUTES
        )
        assert request["time"] == {"date": "2026-10-17", "time": "00:20:00"}
    for stations, types in live.LIVE_CATEGORIES:
        sent = [r for _, r in client.requests if r["serviceTypes"] == types]
        assert {s["name"] for r in sent for s in r["stations"]} == stations
    assert data["anchor"] == {"date": "2026-10-17", "time": "00:20:00"}
    assert data["failed_requests"] == 0 and data["complete"]


def test_regional_departures_are_filtered_to_wanted_lines(monkeypatch):
    monkeypatch.setattr(live.time, "sleep", lambda _: None)
    monkeypatch.setattr(live, "WANTED_R_BAHN_LINES", {"RE8"})

    client = _FakeClient()
    data = fetch_live_departures(client, START)

    names = {d["line"]["name"] for d in data["departures"]}
    assert "RE8" in names and "ICE 1" in names  # main category is unfiltered
    ids = {d["serviceId"] for d in data["departures"]}
    for index, (_, request) in enumerate(client.requests):
        regional = request["serviceTypes"] == live.R_SERVICE_TYPES
        assert (100 + index in ids) is not regional


def test_failed_request_is_retried_once(monkeypatch):
    monkeypatch.setattr(live.time, "sleep", lambda _: None)

    data = fetch_live_departures(_FakeClient(fail_on={0}), START)

    assert data["failed_requests"] == 0 and data["complete"]


def test_all_ubahn_stations_take_four_requests():
    assert len(live.chunked(live.UBAHN_STATIONS, live.U_CHUNK_STATIONS)) == 4


def test_chunks_are_filled_evenly():
    chunks = live.chunked({f"s{i:02d}" for i in range(47)}, 20)
    assert [len(c) for c in chunks] == [15, 16, 16]
    assert sorted(set().union(*chunks)) == sorted(f"s{i:02d}" for i in range(47))
    assert live.chunked(set(), 20) == []


def test_failed_ubahn_request_makes_the_snapshot_incomplete(monkeypatch):
    monkeypatch.setattr(live.time, "sleep", lambda _: None)

    data = fetch_live_departures(_FakeClient(fail_on={0, 1}), START)

    assert data["failed_requests"] == 1 and not data["complete"]
    assert data["errors"][0].startswith("UBAHN 1/4")


def test_failed_main_request_makes_the_snapshot_incomplete(monkeypatch):
    monkeypatch.setattr(live.time, "sleep", lambda _: None)

    # the U category takes the first four requests
    data = fetch_live_departures(_FakeClient(fail_on={4, 5}), START)

    assert data["failed_requests"] == 1 and not data["complete"]
    assert data["errors"][0].startswith("SBAHN/AKN/FAEHRE 1/")


def test_failed_regional_request_keeps_the_rest(monkeypatch):
    import requests

    monkeypatch.setattr(live.time, "sleep", lambda _: None)

    class _Timeout(_FakeClient):
        def send(self, endpoint, request):
            if request["serviceTypes"] == live.R_SERVICE_TYPES:
                self.requests.append((endpoint, request))
                raise requests.HTTPError("504 Server Error: Gateway Timeout")
            return super().send(endpoint, request)

    data = fetch_live_departures(_Timeout(), START)

    assert data["complete"] and data["departures"]
    assert data["failed_requests"] == -(
        -len(live.ANCHOR_STATIONS_R) // live.LIVE_CHUNK_STATIONS
    )
    assert "504" in data["errors"][0]


class _NoRedis:
    def get(self, key):
        return None


def test_run_live_snapshot_stores_result(monkeypatch):
    stored = {}
    monkeypatch.setattr(
        live,
        "fetch_live_departures",
        lambda client, start, sev: {"departures": [1]},
    )
    monkeypatch.setattr(live, "_store", lambda r, key, data: stored.update({key: data}))
    assert live.run_live_snapshot(object(), _NoRedis()) == {"departures": [1]}
    assert stored == {live.REDIS_LIVE_KEY: {"departures": [1]}}


def test_incomplete_snapshot_is_not_stored(monkeypatch):
    stored = {}
    monkeypatch.setattr(
        live,
        "fetch_live_departures",
        lambda client, start, sev: {"departures": [1], "complete": False},
    )
    monkeypatch.setattr(live, "_store", lambda r, key, data: stored.update({key: data}))
    live.run_live_snapshot(object(), _NoRedis())
    assert stored == {}


def test_announcement_stations_add_a_filtered_replacement_bus_category(monkeypatch):
    monkeypatch.setattr(live.time, "sleep", lambda _: None)
    client = _FakeClient()

    data = fetch_live_departures(client, START, {"Ohlsdorf"})

    stations, types = client.requests[-1][1]["stations"], client.requests[-1][1]
    assert stations == [{"type": "STATION", "name": "Ohlsdorf"}]
    assert types["serviceTypes"] == live.SEV_SERVICE_TYPES
    ids = {d["serviceId"] for d in data["departures"]}
    assert len(client.requests) - 1 in ids  # RE8 of the SEV request passes
    assert 100 + len(client.requests) - 1 not in ids  # "ICE 1" is dropped


def _line(short_info, name):
    return {"name": name, "type": {"shortInfo": short_info}}


def _stored():
    return {
        "departures": [
            {"station": {"id": "a"}, "serviceId": 1, "timeOffset": 1, "line": U1},
            {"station": {"id": "b"}, "serviceId": 2, "timeOffset": 3, "line": S1},
        ],
        "anchor": {"date": "2026-10-16", "time": "23:59:00"},
    }


U1, S1 = _line("U", "U1"), _line("S", "S1")


def test_replace_mode_rebases_the_fresh_offsets_and_keeps_other_modes():
    fresh = {
        "departures": [
            {"station": {"id": "a"}, "serviceId": 3, "timeOffset": 0, "line": U1}
        ],
        "anchor": {"date": "2026-10-17", "time": "00:01:00"},
    }

    data = live.replace_mode(_stored(), fresh, "U")

    offsets = {d["serviceId"]: d["timeOffset"] for d in data["departures"]}
    assert offsets == {3: 2, 2: 3}
    assert data["anchor"] == _stored()["anchor"]
    assert data["anchors"] == {"U": fresh["anchor"]}


class _LiveRedis:
    def __init__(self, data=None):
        self.raw = json.dumps({"data": data}) if data else None

    def get(self, key):
        return self.raw


def _refresh(monkeypatch, client, data):
    stored = {}
    monkeypatch.setattr(live.time, "sleep", lambda _: None)
    monkeypatch.setattr(live, "record_sightings", lambda r, d: 0)
    monkeypatch.setattr(live, "_store", lambda r, key, d: stored.update({key: d}))
    return live.refresh_mode(client, _LiveRedis(data), "U"), stored


def test_refresh_mode_queries_only_its_category(monkeypatch):
    client = _FakeClient()

    result, stored = _refresh(monkeypatch, client, _stored())

    assert result["complete"]
    assert {tuple(r["serviceTypes"]) for _, r in client.requests} == {("UBAHN",)}
    ids = {d["serviceId"] for d in stored[live.REDIS_LIVE_KEY]["departures"]}
    assert 2 in ids  # the S-Bahn departure stays


def test_failed_refresh_keeps_the_snapshot(monkeypatch):
    result, stored = _refresh(monkeypatch, _FakeClient(fail_on={0, 1}), _stored())
    assert not result["complete"] and stored == {}


def test_refresh_without_a_snapshot_sends_nothing(monkeypatch):
    client = _FakeClient()
    assert _refresh(monkeypatch, client, None) == (None, {})
    assert client.requests == []
