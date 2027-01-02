from datetime import datetime

from hvv_map.stations import StationInfo
from hvv_map.trip_positions import build_positions

NOW = datetime(2026, 10, 17, 9, 2, 30)


def _station(sid, lon):
    return StationInfo(sid, sid, "Hamburg", lon, 53.5, sid)


STATIONS = {s: _station(s, i) for i, s in enumerate("ABCD")}


def _stop(sid, arr, dep, delay=0):
    at = f"2026-10-17T{dep or arr}"
    return {
        "station": sid,
        "station_id": sid,
        "arr": arr,
        "dep": dep,
        "at": at,
        "delay": delay,
    }


def _row(**extra):
    return {
        "id": "1",
        "line": "U1",
        "line_id": "HHA-U:U1_HHA-U",
        "mode": "U",
        "model": "DT5",
        "vehicles": "",
        "vehicles_remembered": False,
        "course_key": "1@2026-10-17T09:00",
        "destination": "D",
        "status": "bestätigt",
        "stops": [
            _stop("A", None, "09:00"),
            _stop("B", "09:04", "09:05"),
            _stop("C", "09:09", None),
        ],
        "alias_courses": [],
        **extra,
    }


def _positions(row, now=NOW):
    return build_positions({"trips": [row]}, now, STATIONS)["features"]


def test_vehicle_between_stops_is_placed_on_the_segment():
    [feature] = _positions(_row())

    # A departs 09:00, B is reached 09:04: 2:30 is 62.5 % of the way
    assert feature["geometry"]["coordinates"][0] == 0.625
    assert feature["properties"]["progress"] == 0.625
    assert feature["properties"]["mode"] == "U"
    assert feature["properties"]["text"] == "D<br>DT5"


def test_ubahn_tooltip_shows_the_train_number():
    [plain] = _positions(_row(train_number="012326"))
    [in_path] = _positions(_row(train_number="019326"))

    assert plain["properties"]["text"] == "D<br>DT5<br>Zugnr. 012326"
    assert in_path["properties"]["text"].endswith(
        "Zugnr. 019326 (in der Lage von 012326)"
    )


def test_vehicle_at_a_stop_sits_on_the_station():
    [feature] = _positions(_row(), datetime(2026, 10, 17, 9, 4, 40))

    assert feature["geometry"]["coordinates"] == [1, 53.5]


def test_terminus_missing_from_stations_sits_at_the_end_of_its_track():
    from hvv_map.gti_shapes import open_db, store_segment

    conn = open_db(":memory:")
    store_segment(conn, "B", "X", [[1, 53.5], [1.5, 53.52], [1.9, 53.51]])
    row = _row()
    row["stops"][-1] = {**_stop("X", "09:09", None), "station": "Barmbek"}

    [feature] = build_positions(
        {"trips": [row]}, datetime(2026, 10, 17, 9, 9, 10), STATIONS, conn
    )["features"]

    assert feature["geometry"]["coordinates"] == [1.9, 53.51]
    assert feature["properties"]["terminus"] is True


def test_delay_is_reported_in_minutes():
    row = _row()
    row["stops"][0]["delay"] = 120

    [feature] = _positions(row, datetime(2026, 10, 17, 9, 3))

    assert feature["properties"]["delay"] == 2
    assert "+2 Minuten" in feature["properties"]["text"]


def _plan_row(**extra):
    row = _row(**extra)
    for stop in row["stops"]:
        stop["delay"] = None
    return row


def test_trip_without_any_realtime_is_marked_as_plan_only():
    [feature] = _positions(_plan_row())

    assert feature["properties"]["planOnly"] is True
    assert feature["properties"]["text"].endswith("nach Fahrplan, ohne Echtzeit")


def test_one_realtime_sign_is_enough_for_a_live_trip():
    delayed = _plan_row()
    delayed["stops"][2]["delay"] = 0
    extra = _plan_row()
    extra["stops"][0]["match"] = {"delay": None, "extra": True}

    for row in (delayed, extra, _plan_row(vehicles="DT5.1 (388)")):
        [feature] = _positions(row)
        assert feature["properties"]["planOnly"] is False


def test_fallback_realtime_names_its_source():
    row = _plan_row()
    row["stops"][0]["delay"] = 120
    row["realtime_source"] = "DELFI"

    [feature] = _positions(row, datetime(2026, 10, 17, 9, 3))

    assert feature["properties"]["planOnly"] is False
    assert feature["properties"]["realtimeSource"] == "DELFI"
    assert feature["properties"]["text"].endswith("+2 Minuten<br>Echtzeit über DELFI")


def test_cancelled_finished_and_unknown_station_trips_have_no_vehicle():
    cancelled = _row(status="ausgefallen")
    cancelled["stops"] = [{**s, "cancelled": True} for s in cancelled["stops"]]
    assert _positions(cancelled) == []
    assert _positions(_row(), datetime(2026, 10, 17, 10, 0)) == []
    row = _row()
    row["stops"][0]["station_id"] = "unknown"
    assert _positions(row) == []


def test_replacement_bus_uses_the_mode_of_the_rail_line():
    [feature] = _positions(_row(line="S7-SEV", mode="SEV"))

    assert feature["properties"]["mode"] == "S"


def _alias_stops(delay=0):
    def stop(sid, arr, dep):
        return {
            "id": sid,
            "name": sid,
            "arr": f"2026-10-17T{arr}" if arr else None,
            "dep": f"2026-10-17T{dep}" if dep else None,
            "delay": delay,
        }

    return [
        stop("A", None, "09:00"),
        stop("B", "09:04", "09:05"),
        stop("D", "09:09", None),
    ]


def _split_alias(until="B"):
    return {
        "service_id": "999",
        "destination": "Other",
        "shared_until": until,
        "shared_from": None,
        "stops": _alias_stops(),
    }


def test_split_train_has_no_second_vehicle_inside_the_shared_section():
    assert len(_positions(_row(alias_courses=[_split_alias()]))) == 1


def test_split_train_shows_the_other_branch_after_the_split():
    now = datetime(2026, 10, 17, 9, 7)
    row = _row(alias_courses=[_split_alias()])

    features = _positions(row, now)

    assert sorted(f["properties"]["journeyID"] for f in features) == ["1", "999"]
    other = next(f for f in features if f["properties"]["journeyID"] == "999")
    assert other["properties"]["label"] == "Other"
    assert other["geometry"]["coordinates"][0] == 2.0  # halfway between B(1) and D(3)


def _coupled(own_announced, wing_announced):
    alias = {**_split_alias(), "destination_announced": wing_announced}
    return _row(
        alias_courses=[alias],
        course_id="1",
        destination=own_announced,
        destination_announced=own_announced,
    )


def _label(row, now=NOW):
    features = _positions(row, now)
    return {f["properties"]["journeyID"]: f["properties"]["label"] for f in features}


def test_coupled_train_shows_the_destinations_both_courses_contain():
    assert _label(_coupled("C", "D / C")) == {"1": "D / C"}


def test_coupled_train_keeps_its_own_destination_after_the_split():
    labels = _label(_coupled("C", "D / C"), datetime(2026, 10, 17, 9, 7))
    assert labels == {"1": "C", "999": "Other"}


def test_announced_destination_missing_from_both_courses_is_dropped():
    assert _label(_coupled("C", "Wedel")) == {"1": "C"}


def test_without_any_announced_destination_in_the_courses_their_ends_are_shown():
    assert _label(_coupled("Wedel", "Wedel")) == {"1": "C / D"}


def test_without_an_own_course_the_label_stays():
    row = {**_coupled("C", "D / C"), "course_id": None}
    assert _label(row) == {"1": "C"}


def _wing_part(**extra):
    """A trip of its own for the wing part 999 (e.g. a plan trip from the
    split station on), running on the alias course's stops."""
    return _row(
        id="2",
        primary_ids=["999"],
        destination="Other",
        stops=[
            _stop("A", None, "09:00"),
            _stop("B", "09:04", "09:05"),
            _stop("D", "09:09", None),
        ],
        **extra,
    )


def _ids(rows, now=NOW):
    table = {"trips": rows}
    return sorted(
        f["properties"]["journeyID"]
        for f in build_positions(table, now, STATIONS)["features"]
    )


def test_trip_of_a_wing_part_is_not_drawn_while_the_train_runs_as_one():
    main = _row(primary_ids=["1"], alias_courses=[_split_alias()])
    assert _ids([main, _wing_part()]) == ["1"]


def test_trip_of_a_wing_part_draws_the_branch_after_the_split():
    main = _row(primary_ids=["1"], alias_courses=[_split_alias()])
    assert _ids([main, _wing_part()], datetime(2026, 10, 17, 9, 7)) == ["1", "2"]


def test_trip_without_live_departure_on_another_trips_course_is_not_drawn():
    main = _row(primary_ids=["1"], alias_courses=[_split_alias()])
    remembered = _row(id="3", primary_ids=[], course_id="999")
    assert _ids([main, remembered]) == ["1"]


def test_unconfirmed_trip_at_the_place_of_a_confirmed_one_is_not_drawn():
    confirmed = _row(primary_ids=["1"])
    joined = _row(id="5", primary_ids=[])
    elsewhere = _row(id="6", primary_ids=[], line="U2")
    assert _ids([confirmed, joined, elsewhere]) == ["1", "6"]


def test_two_plan_trips_of_one_vehicle_are_drawn_once():
    own = _row(id="70311", service_id="70311", primary_ids=["70311"])
    feeder = _row(id="70861", service_id="70861", primary_ids=["70311"], line="U2")
    assert _ids([feeder, own]) == ["70311"]


def test_trips_sharing_one_course_are_drawn_once():
    flensburg = _row(id="2468", service_id="2468", primary_ids=[], course_id="2468")
    kiel = _row(
        id="2576", service_id="2576", primary_ids=[], course_id="2468", line="U2"
    )
    assert _ids([kiel, flensburg]) == ["2468"]


def test_confirmed_trips_of_one_direction_at_the_same_spot_are_one_coupled_train():
    kiel = _row(id="2639", primary_ids=["2639"], direction_id=1, destination="Kiel Hbf")
    flensburg = _row(
        id="2454", primary_ids=["2454"], direction_id=1, destination="Flensburg"
    )
    back = _row(id="9", primary_ids=["9"], direction_id=6, destination="Hamburg Hbf")

    features = _positions_of([kiel, flensburg, back])

    labels = sorted(f["properties"]["label"] for f in features)
    assert labels == ["Hamburg Hbf", "Kiel Hbf / Flensburg"]
    coupled = next(f for f in features if "/" in f["properties"]["label"])
    assert coupled["properties"]["text"].startswith("Kiel Hbf / Flensburg<br>")


def test_trip_at_its_terminus_is_not_merged_with_one_starting_there():
    arriving = _row(id="1", primary_ids=[], vehicles="DT5.1 (375)")
    starting = _row(
        id="2",
        primary_ids=["2"],
        stops=[_stop("C", "09:09", "09:12"), _stop("D", "09:15", None)],
    )

    features = _positions_of([arriving, starting], datetime(2026, 10, 17, 9, 9, 10))

    assert sorted(f["properties"]["journeyID"] for f in features) == ["1", "2"]
    assert next(f for f in features if f["properties"]["journeyID"] == "1")[
        "properties"
    ]["terminus"]


def _positions_of(rows, now=NOW):
    return build_positions({"trips": rows}, now, STATIONS)["features"]


def test_of_unconfirmed_trips_at_one_spot_the_one_on_its_own_course_stays():
    joined = _row(id="4654", service_id="4654", primary_ids=[], course_id="7211")
    own = _row(id="3932", service_id="3932", primary_ids=[], course_id="3932")
    assert _ids([joined, own]) == ["3932"]


class _FakeRedis:
    def __init__(self, values=None):
        self.values = dict(values or {})
        self.expiry = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, ex=None):
        self.values[key] = value
        self.expiry[key] = ex


def test_run_positions_stores_the_feature_collection(monkeypatch):
    import json

    from hvv_map import trip_positions as module

    blob = json.dumps({"data": {}})
    redis_client = _FakeRedis(
        {
            module.REDIS_BY_SERVICE_KEY: blob,
            module.REDIS_ANCHOR_KEY: blob,
            module.REDIS_LIVE_KEY: blob,
        }
    )
    monkeypatch.setattr(module, "parse_anchor", lambda data: None)
    monkeypatch.setattr(module, "build_trip_table", lambda *a: {"trips": [_row()]})
    monkeypatch.setattr(module, "load_stations", lambda client: list(STATIONS.values()))

    count = module.run_positions(redis_client, None, NOW)

    stored = json.loads(redis_client.values[module.REDIS_POSITIONS_KEY])
    assert count == 1
    assert len(stored["data"]["features"]) == 1
    assert redis_client.expiry[module.REDIS_POSITIONS_KEY] == module.POSITIONS_TTL


def test_run_positions_without_source_data_stores_nothing():
    from hvv_map import trip_positions as module

    redis_client = _FakeRedis()

    assert module.run_positions(redis_client, None, NOW) == 0
    assert module.REDIS_POSITIONS_KEY not in redis_client.values


def _redis_with_source_data(module):
    import json

    blob = json.dumps({"data": {}})
    return _FakeRedis(
        {
            module.REDIS_BY_SERVICE_KEY: blob,
            module.REDIS_ANCHOR_KEY: blob,
            module.REDIS_LIVE_KEY: blob,
        }
    )


def test_table_is_rebuilt_only_when_the_source_data_changed(monkeypatch):
    from hvv_map import trip_positions as module

    builds = []
    monkeypatch.setattr(module, "parse_anchor", lambda data: None)
    monkeypatch.setattr(module, "load_stations", lambda client: [])
    monkeypatch.setattr(
        module, "build_trip_table", lambda *a: builds.append(1) or {"trips": []}
    )
    redis_client = _redis_with_source_data(module)
    state = module.PositionsState()

    module.run_positions(redis_client, None, NOW, state)
    module.run_positions(redis_client, None, NOW, state)
    state.checked = float("-inf")  # reload interval elapsed, data unchanged
    module.run_positions(redis_client, None, NOW, state)
    assert len(builds) == 1

    redis_client.values[module.REDIS_LIVE_KEY] = '{"data": {"x": 1}}'
    state.checked = float("-inf")
    module.run_positions(redis_client, None, NOW, state)
    assert len(builds) == 2


def test_vehicle_on_a_segment_without_stored_track_is_flagged_straight():
    [feature] = _positions(_row())

    assert feature["properties"]["straight"] is True


def test_vehicle_at_a_stop_is_never_flagged_straight():
    [feature] = _positions(_row(), datetime(2026, 10, 17, 9, 4, 40))

    assert feature["properties"]["straight"] is False


def test_vehicle_on_a_stored_track_is_not_flagged_straight():
    from hvv_map.gti_shapes import open_db, store_segment

    conn = open_db(":memory:")
    store_segment(
        conn, "A", "B", [[0, 53.5], [0.03, 53.52], [0.06, 53.52], [0.1, 53.5]]
    )

    [feature] = build_positions({"trips": [_row()]}, NOW, STATIONS, conn)["features"]

    assert feature["properties"]["straight"] is False
    assert feature["geometry"]["coordinates"][1] > 53.5  # follows the bend


def test_ubahn_popup_shows_the_vehicles_instead_of_the_model():
    [feature] = _positions(_row(vehicles="DT5.1 (417)"))

    assert feature["properties"]["text"] == "D<br>DT5.1 (417)"


def test_other_modes_keep_the_model_in_the_popup():
    [feature] = _positions(_row(mode="S", vehicles="4711"))

    assert feature["properties"]["text"] == "D<br>DT5"


def test_run_positions_persists_the_vehicle_memory(monkeypatch):
    import json

    from hvv_map import trip_positions as module

    row = _row(vehicles="DT5.1 (417)")
    redis_client = _redis_with_source_data(module)
    monkeypatch.setattr(module, "parse_anchor", lambda data: None)
    monkeypatch.setattr(module, "load_stations", lambda client: [])
    monkeypatch.setattr(module, "build_trip_table", lambda *a: {"trips": [row]})

    module.run_positions(redis_client, None, NOW, module.PositionsState())

    stored = json.loads(redis_client.values[module.REDIS_VEHICLES_KEY])["data"]
    assert stored[row["course_key"]]["vehicles"] == "DT5.1 (417)"


def test_missing_trip_is_not_placed_on_the_map():
    row = {**_row(), "status": "vermutlich ausgefallen"}

    assert build_positions({"trips": [row]}, NOW, STATIONS)["features"] == []


def _cancelled(row, *names):
    for stop in row["stops"]:
        stop["cancelled"] = stop["station"] in names
    return row


def test_cancelled_first_stop_is_not_driven():
    # A cancelled: the train starts at B (09:05), so at 09:02:30 not yet
    assert _positions(_cancelled(_row(), "A")) == []
    [feature] = _positions(_cancelled(_row(), "A"), datetime(2026, 10, 17, 9, 6))
    assert 0 < feature["properties"]["progress"] < 1


def test_cancelled_last_stops_end_the_trip_early_with_their_label():
    row = _cancelled(_row(), "C")
    [feature] = _positions(row)
    assert feature["properties"]["label"] == "B"
    assert _positions(row, datetime(2026, 10, 17, 9, 7)) == []


def test_trip_with_every_stop_cancelled_has_no_vehicle():
    assert _positions(_cancelled(_row(), "A", "B", "C")) == []


def test_ubahn_vehicle_lists_its_unit_numbers():
    [feature] = _positions(_row(vehicles="DT5.1 (388), DT5.2 (440)"))
    assert feature["properties"]["units"] == "388 · 440"


def test_other_modes_have_no_unit_numbers():
    [feature] = _positions(_row(mode="S", vehicles="474 (4011)"))
    assert feature["properties"]["units"] == ""


def test_vehicle_at_its_last_stop_is_flagged_terminus():
    [between] = _positions(_row())
    [arrived] = _positions(_row(), datetime(2026, 10, 17, 9, 9, 10))

    assert "terminus" not in between["properties"]
    assert arrived["properties"]["terminus"] is True


def test_after_a_cancelled_stop_only_known_stops_count_as_served():
    from hvv_map.trip_positions import _served

    a, b = {"station": "A", "known": True}, {"station": "B", "cancelled": True}
    c, d = {"station": "C", "known": False}, {"station": "D", "known": False}

    assert _served([a, b, c, d]) == [a]
    assert _served([a, b, c, {**d, "known": True}]) == [a, b, c, {**d, "known": True}]


def test_diversion_stop_appended_after_cancelled_rest_ends_the_run():
    from hvv_map.trip_positions import _served

    hbf = {"station": "Hbf", "at": "2027-01-02T11:52", "known": True}
    hmb = {"station": "Hammerbrook", "at": "2027-01-02T11:55", "cancelled": True}
    wbg = {"station": "Wilhelmsburg", "at": "2027-01-02T12:03", "cancelled": True}
    bto = {"station": "Berliner Tor", "at": "2027-01-02T11:54", "known": True}

    assert _served([hbf, hmb, wbg, bto]) == [hbf, bto]


def test_partially_cancelled_trip_runs_to_its_last_served_stop():
    row = _row(status="ausgefallen")
    row["stops"][-1] = {**row["stops"][-1], "cancelled": True}

    [between] = _positions(row)
    [arrived] = _positions(row, datetime(2026, 10, 17, 9, 4, 40))

    assert between["properties"]["label"] == "B"
    assert arrived["properties"]["terminus"] is True
    assert _positions(row, datetime(2026, 10, 17, 9, 7)) == []


def _listing(stop, vehicles):
    return {**stop, "match": {"vehicles": vehicles}}


def test_unit_missing_from_the_latest_listing_counts_as_uncoupled():
    from hvv_map.trip_positions import _dropped_units, _unit_numbers

    row = _row(vehicles="DT5.1 (332), DT5.2 (460), DT5.1 (301)")
    row["stops"][0] = _listing(row["stops"][0], "DT5.1 (332), DT5.2 (460), DT5.1 (301)")
    row["stops"][1] = _listing(row["stops"][1], "DT5.1 (332), DT5.2 (460)")

    assert {u: s["station"] for u, s in _dropped_units(row).items()} == {"301": "A"}
    assert _unit_numbers(row) == "332 · 460"


def test_a_unit_on_two_trips_belongs_to_the_later_one():
    old = _row(id="24847", vehicles="DT4.1 (112), DT4.1 (106)", route_start="09:00")
    new = _row(
        id="livetrip:1",
        line="U2",  # another spot, not merged as one train
        vehicles="DT4.1 (112), DT4.1 (106)",
        route_start="09:01",
    )

    features = _positions_of([old, new])

    assert [f["properties"]["journeyID"] for f in features] == ["livetrip:1"]


BRANCH = ["Ahrensburg West", "Ahrensburg Ost", "Schmalenbeck", "Kiekut"]
BRANCH_STATIONS = {s: _station(s, i) for i, s in enumerate(BRANCH)}


def _branch_row(row_id, stops):
    return _row(id=row_id, course_key=f"{row_id}@x", stops=stops)


def _branch_positions(rows, now):
    return {
        f["properties"]["journeyID"]: f["geometry"]["coordinates"][0]
        for f in build_positions({"trips": rows}, now, BRANCH_STATIONS)["features"]
    }


def test_later_train_waits_at_the_entry_of_an_occupied_single_track_section():
    east = _branch_row(
        "east",
        [
            _stop("Ahrensburg West", None, "09:00"),
            _stop("Ahrensburg Ost", "09:02", "09:03"),
            _stop("Schmalenbeck", "09:05", None),
        ],
    )
    west = _branch_row(
        "west",
        [
            _stop("Schmalenbeck", None, "09:01"),
            _stop("Ahrensburg Ost", "09:03", "09:04"),
            _stop("Ahrensburg West", "09:06", None),
        ],
    )

    positions = _branch_positions([east, west], datetime(2026, 10, 17, 9, 1, 30))

    assert 0 < positions["east"] < 1  # entered first, runs on
    assert positions["west"] == 2  # waits at Schmalenbeck


def test_trains_in_one_direction_share_a_single_track_section():
    first = _branch_row(
        "first",
        [
            _stop("Ahrensburg West", None, "09:00"),
            _stop("Ahrensburg Ost", "09:02", "09:03"),
            _stop("Schmalenbeck", "09:05", None),
        ],
    )
    second = _branch_row(
        "second",
        [
            _stop("Ahrensburg West", None, "09:03"),
            _stop("Ahrensburg Ost", "09:05", "09:06"),
            _stop("Schmalenbeck", "09:08", None),
        ],
    )

    positions = _branch_positions([first, second], datetime(2026, 10, 17, 9, 4, 0))

    assert positions["first"] > 1
    assert 0 < positions["second"] < 1


def test_train_swapped_in_farmsen_ends_where_the_train_in_its_path_starts():
    stops = ["Berne", "Farmsen", "Trabrennbahn", "Wandsbek-Gartenstadt"]
    stations = {s: _station(s, i) for i, s in enumerate(stops)}
    old = _row(
        id="old",
        course_key="old@x",
        train_number="341625",
        stops=[
            _stop("Berne", None, "16:37"),
            _stop("Farmsen", "16:39", "16:39"),
            _stop("Trabrennbahn", "16:41", "16:42"),
            {**_stop("Wandsbek-Gartenstadt", "16:44", None), "cancelled": True},
        ],
    )
    new = _row(
        id="new",
        course_key="new@x",
        train_number="348625",
        stops=[
            _stop("Farmsen", None, "16:40"),
            _stop("Trabrennbahn", "16:42", "16:43"),
            _stop("Wandsbek-Gartenstadt", "16:45", None),
        ],
    )

    features = build_positions(
        {"trips": [old, new]}, datetime(2026, 10, 17, 16, 41, 30), stations
    )["features"]

    ids = {f["properties"]["journeyID"] for f in features}
    assert ids == {"new"}  # the old train stays in Farmsen, gone at 16:41


def test_train_number_of_an_s_bahn_without_the_in_path_note():
    [feature] = _positions(_row(line="S1", mode="S", train_number="47028"))

    assert "Zugnr. 47028" in feature["properties"]["text"]
    assert "Lage" not in feature["properties"]["text"]


def _coupled_part(id, number, destination, late, confirmed=True):
    row = _row(
        id=id, line="S1", mode="S", train_number=number,
        primary_ids=[id] if confirmed else [], direction_id=1, destination=destination,
    )  # fmt: skip
    row["stops"] = [
        _stop("A", None, "09:00", delay=late),
        _stop("B", "09:04", "09:05", delay=late),
        _stop("C", "09:09", None),
    ]
    return row


def test_coupled_parts_with_different_delays_are_drawn_once():
    airport = _coupled_part("1", "41233", "Hamburg Airport", 0)
    poppenbuettel = _coupled_part("2", "48233", "Poppenbüttel", 120)

    [feature] = _positions_of([airport, poppenbuettel])

    assert feature["properties"]["delay"] == 2
    assert feature["properties"]["label"] == "Hamburg Airport / Poppenbüttel"
    assert "Zugnr. 41233/48233" in feature["properties"]["text"]


def test_coupled_part_without_live_departure_still_named():
    airport = _coupled_part("1", "41233", "Hamburg Airport", 0, confirmed=False)
    poppenbuettel = _coupled_part("2", "48233", "Poppenbüttel", 120)

    [feature] = _positions_of([airport, poppenbuettel])

    assert feature["properties"]["journeyID"] == "2"
    assert feature["properties"]["label"] == "Poppenbüttel / Hamburg Airport"
    assert "Zugnr. 41233/48233" in feature["properties"]["text"]
    assert "+2 Minuten" in feature["properties"]["text"]


def test_trains_of_one_line_at_different_planned_times_are_not_aligned():
    first = _coupled_part("1", "41233", "Poppenbüttel", 0)
    second = _coupled_part("2", "41235", "Poppenbüttel", 120)
    second["stops"] = [
        _stop("A", None, "08:58", delay=240),
        _stop("B", "09:02", "09:03", delay=240),
        _stop("C", "09:07", None),
    ]
    features = _positions_of([first, second])
    assert sorted(f["properties"]["delay"] for f in features) == [0, 4]


def _sbahn(line, times, delay=0, platforms=("Gleis 1",) * 3):
    (a_dep, b_arr, b_dep, c_arr) = times
    stops = [
        _stop("A", None, a_dep, delay),
        _stop("B", b_arr, b_dep, delay),
        _stop("C", c_arr, None, delay),
    ]
    for stop, platform in zip(stops, platforms):
        stop["platform"] = platform
    return _row(
        id=line,
        line=line,
        line_id=f"SBH:{line}",
        mode="S",
        primary_ids=[line],
        stops=stops,
    )


def _coordinates_by_line(rows, now):
    features = build_positions({"trips": rows}, now, STATIONS)["features"]
    return {f["properties"]["line"]: f["geometry"]["coordinates"] for f in features}


def test_delayed_train_ahead_keeps_the_platform_the_next_one_waits_before():
    s5 = _sbahn("S5", ("08:58", "09:00", "09:01", "09:04"), delay=120)
    s3 = _sbahn("S3", ("09:00", "09:02", "09:03", "09:06"))

    placed = _coordinates_by_line([s3, s5], datetime(2026, 10, 17, 9, 2, 30))

    assert placed["S5"] == [1, 53.5]  # at B
    assert placed["S3"] == [0, 53.5]  # waits at A


def test_trains_at_different_platforms_of_a_station_stand_side_by_side():
    s5 = _sbahn("S5", ("08:58", "09:00", "09:01", "09:04"), delay=120)
    s3 = _sbahn(
        "S3",
        ("09:00", "09:02", "09:03", "09:06"),
        platforms=("Gleis 1", "Gleis 2", "Gleis 1"),
    )

    placed = _coordinates_by_line([s3, s5], datetime(2026, 10, 17, 9, 2, 30))

    assert placed["S5"] == placed["S3"] == [1, 53.5]


def test_without_platforms_trains_are_not_held():
    s5 = _sbahn(
        "S5", ("08:58", "09:00", "09:01", "09:04"), delay=120, platforms=("",) * 3
    )
    s3 = _sbahn("S3", ("09:00", "09:02", "09:03", "09:06"), platforms=("",) * 3)

    placed = _coordinates_by_line([s3, s5], datetime(2026, 10, 17, 9, 2, 30))

    assert placed["S5"] == placed["S3"] == [1, 53.5]


def test_train_behind_on_the_same_section_runs_on():
    ahead = _sbahn("S5", ("09:00", "09:04", "09:05", "09:08"))
    behind = _sbahn("S3", ("09:01", "09:05", "09:06", "09:09"))

    placed = _coordinates_by_line([ahead, behind], datetime(2026, 10, 17, 9, 2))

    assert placed["S5"][0] == 0.5
    assert placed["S3"][0] == 0.25


def test_train_level_with_the_one_ahead_on_the_section_waits_at_its_start():
    ahead = _sbahn("S5", ("08:59", "09:03", "09:04", "09:07"), delay=60)
    behind = _sbahn("S3", ("09:00", "09:04", "09:05", "09:08"))

    placed = _coordinates_by_line([ahead, behind], datetime(2026, 10, 17, 9, 2))

    assert placed["S5"][0] == 0.5
    assert placed["S3"] == [0, 53.5]


def test_trains_at_their_first_or_last_stop_are_not_held():
    ending = _sbahn("S5", ("08:56", "08:58", "08:59", "09:02"))
    starting = _row(
        id="S3",
        line="S3",
        line_id="SBH:S3",
        mode="S",
        primary_ids=["S3"],
        stops=[_stop("C", None, "09:03"), _stop("D", "09:06", None)],
    )
    for stop in starting["stops"]:
        stop["platform"] = "Gleis 1"

    placed = _coordinates_by_line([ending, starting], datetime(2026, 10, 17, 9, 2, 30))

    assert placed["S5"] == placed["S3"] == [2, 53.5]
