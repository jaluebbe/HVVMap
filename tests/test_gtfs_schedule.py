import pytest

from hvv_map.gtfs_schedule import load_schedule, mode_for_trip


def _write_csv(path, fieldnames, rows):
    import csv

    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


@pytest.fixture
def gtfs_dir(tmp_path):
    _write_csv(
        tmp_path / "routes.txt",
        ["route_id", "route_short_name", "route_type"],
        [
            {"route_id": "R_U1", "route_short_name": "U1", "route_type": "402"},
            {"route_id": "R_BUS", "route_short_name": "123", "route_type": "3"},
        ],
    )
    _write_csv(
        tmp_path / "stops.txt",
        ["stop_id", "stop_name", "stop_lat", "stop_lon"],
        [
            {
                "stop_id": "A",
                "stop_name": "Alpha",
                "stop_lat": "53.5",
                "stop_lon": "10.0",
            },
            {
                "stop_id": "B",
                "stop_name": "Beta",
                "stop_lat": "53.6",
                "stop_lon": "10.1",
            },
        ],
    )
    _write_csv(
        tmp_path / "trips.txt",
        ["trip_id", "route_id", "service_id", "trip_headsign"],
        [
            {
                "trip_id": "T1",
                "route_id": "R_U1",
                "service_id": "WEEKDAYS",
                "trip_headsign": "Beta",
            },
        ],
    )
    _write_csv(
        tmp_path / "stop_times.txt",
        ["trip_id", "stop_id", "stop_sequence", "arrival_time", "departure_time"],
        [
            {
                "trip_id": "T1",
                "stop_id": "A",
                "stop_sequence": "1",
                "arrival_time": "08:00:00",
                "departure_time": "08:00:00",
            },
            {
                "trip_id": "T1",
                "stop_id": "B",
                "stop_sequence": "2",
                "arrival_time": "08:02:00",
                "departure_time": "08:02:00",
            },
        ],
    )
    _write_csv(
        tmp_path / "calendar.txt",
        [
            "service_id",
            "monday",
            "tuesday",
            "wednesday",
            "thursday",
            "friday",
            "saturday",
            "sunday",
            "start_date",
            "end_date",
        ],
        [
            {
                "service_id": "WEEKDAYS",
                "monday": "1",
                "tuesday": "1",
                "wednesday": "1",
                "thursday": "1",
                "friday": "1",
                "saturday": "0",
                "sunday": "0",
                "start_date": "20200101",
                "end_date": "20301231",
            },
        ],
    )
    _write_csv(
        tmp_path / "calendar_dates.txt",
        ["service_id", "date", "exception_type"],
        [
            {
                "service_id": "WEEKDAYS",
                "date": "20250101",
                "exception_type": "2",
            },  # removed (holiday)
            {
                "service_id": "SPECIAL",
                "date": "20250706",
                "exception_type": "1",
            },  # added, no calendar.txt row
        ],
    )
    return str(tmp_path)


def test_load_schedule_filters_routes_of_interest(gtfs_dir):
    schedule = load_schedule(gtfs_dir)
    assert "R_U1" in schedule.routes
    assert "R_BUS" not in schedule.routes  # unrelated bus route excluded


def test_load_schedule_only_keeps_trips_of_interesting_routes(gtfs_dir):
    schedule = load_schedule(gtfs_dir)
    assert set(schedule.trips) == {"T1"}


def test_mode_for_trip_maps_route_type_to_mode(gtfs_dir):
    schedule = load_schedule(gtfs_dir)
    assert mode_for_trip(schedule, schedule.trips["T1"]) == "U"


def _zip_feed(path, tables):
    import csv
    import io
    import zipfile

    with zipfile.ZipFile(path, "w") as z:
        for name, rows in tables.items():
            buf = io.StringIO()
            csv.writer(buf).writerows(rows)
            z.writestr(name, buf.getvalue())


DELFI_TABLES = {
    "routes.txt": [
        ["route_id", "agency_id", "route_short_name", "route_type"],
        ["1_402", "15141", "U1", "402"],
        ["2_109", "10375", "S3", "109"],
        ["3_106", "10833", "A1", "106"],
        ["3_3", "10833", "A1", "3"],
        ["4_106", "10931", "RB61", "106"],
        ["5_106", "10931", "RE83", "106"],
        ["6_1000", "15139", "62", "1000"],
    ],
    "stops.txt": [
        ["stop_id", "stop_name", "stop_lat", "stop_lon"],
        ["de:02000:1", "A", "53.5", "10.0"],
        ["de:02000:2", "B", "53.6", "10.1"],
    ],
    "trips.txt": [
        ["route_id", "service_id", "trip_id", "shape_id"],
        ["1_402", "s", "t1", "sh1"],
        ["6_1000", "s", "t2", "sh2"],
    ],
    "stop_times.txt": [
        ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"],
        ["t1", "08:00:00", "08:00:00", "de:02000:1", "1"],
        ["t1", "08:03:00", "08:03:00", "de:02000:2", "2"],
    ],
    "shapes.txt": [
        ["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"],
        ["sh1", "53.5", "10.0", "1"],
        ["sh1", "53.6", "10.1", "2"],
    ],
}


def test_delfi_zip_modes_by_line_name(tmp_path):
    path = tmp_path / "hamburg_gtfs_20261221.zip"
    _zip_feed(path, DELFI_TABLES)
    schedule = load_schedule(path)
    modes = {r: mode_for_trip(schedule, {"route_id": r}) for r in schedule.routes}
    # replacement buses (route type 3) and other lines are left out
    assert modes == {"1_402": "U", "2_109": "S", "3_106": "AKN", "4_106": "R"}
    assert list(schedule.trips) == ["t1"]
    assert schedule.shapes == {"sh1": [(10.0, 53.5), (10.1, 53.6)]}
    assert [r[1] for r in schedule.trip_stop_times["t1"]] == [
        "de:02000:1",
        "de:02000:2",
    ]
