import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from hvv_map import gti_archive

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "archive_day.sh"

pytestmark = pytest.mark.skipif(
    not (shutil.which("sqlite3") and shutil.which("zstd")),
    reason="sqlite3 or zstd not installed",
)


def _archive(path):
    conn = sqlite3.connect(path)
    conn.executescript(gti_archive.SCHEMA)
    for day in ("2026-11-27", "2026-11-28"):
        conn.execute(
            "INSERT INTO departures (operating_day, line_key, service_id, station_id,"
            " dep_time, raw, raw_hash, first_seen_at, last_seen_at, last_changed_at)"
            " VALUES (?, 'U1', 1, 'Master:1', '12:00', '{}', 'h', ?, ?, ?)",
            (day, day, day, day),
        )
        conn.execute(
            "INSERT INTO queries (endpoint, sent_at, status) VALUES (?, ?, 200)",
            ("departureList", f"{day}T12:00:00+01:00"),
        )
    conn.commit()
    conn.close()


def _run(*args):
    return subprocess.run([SCRIPT, *map(str, args)], capture_output=True, text=True)


def test_one_day_is_exported_and_packed(tmp_path):
    _archive(tmp_path / "gti_live.sqlite")

    run = _run(tmp_path / "gti_live.sqlite", tmp_path / "out", "2026-11-28")

    assert run.returncode == 0, run.stderr
    packed = tmp_path / "out" / "gti_live_2026-11-28.sqlite.zst"
    subprocess.run(["zstd", "-q", "-d", "--long=27", packed], check=True)
    conn = sqlite3.connect(packed.with_suffix(""))
    assert conn.execute("SELECT DISTINCT operating_day FROM departures").fetchall() == [
        ("2026-11-28",)
    ]
    assert conn.execute("SELECT count(*) FROM queries").fetchone() == (1,)
    assert not list((tmp_path / "out").glob(".*"))


def test_a_day_without_departures_fails(tmp_path):
    _archive(tmp_path / "gti_live.sqlite")

    run = _run(tmp_path / "gti_live.sqlite", tmp_path / "out", "2026-11-20")

    assert run.returncode == 1
    assert not list((tmp_path / "out").iterdir())
