"""Delays from DELFI or SIRI: for trips GTI lists without any realtime, and
for regional trains (PRIMARY_MODES) always, where DELFI and SIRI are more
accurate than GTI between the few stations whose departures are fetched
(measured 25.–27.11.2026).

Reads realtime_stops.json of transitfeeds-de (loggers/realtime_stops.py) from
REALTIME_STOPS_FILE: per "LINE|DHID|planned local departure" the delay,
cancellation and platform of each source. Only delays are taken, never
cancellations: DELFI reported many wrong ones (31.12.2026), and stops SIRI
alone calls skipped could not be confirmed.
"""

import json
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

REALTIME_FILE = os.environ.get("REALTIME_STOPS_FILE", "")
BERLIN = ZoneInfo("Europe/Berlin")

# sources per mode, best first
SOURCES = {
    "U": ("delfi", "siri_vbn"),
    "S": ("siri", "delfi"),
    "AKN": ("delfi", "siri_nahsh", "siri"),
    "R": ("delfi", "siri", "siri_nahsh"),
}
# a source is used while its feed time is at most this old (SIRI lags ~6 min)
MAX_AGE_S = {"delfi": 300, "siri": 600, "siri_nahsh": 600, "siri_vbn": 600}
LABELS = {"delfi": "DELFI", "siri": "SIRI", "siri_nahsh": "SIRI", "siri_vbn": "SIRI"}
MIN_MATCHES = 2
PRIMARY_MODES = {"R"}

_cache: dict = {"mtime": None, "data": None}


def _load() -> dict | None:
    if not REALTIME_FILE:
        return None
    path = Path(REALTIME_FILE)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    if _cache["mtime"] != mtime:
        try:
            _cache["data"] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        _cache["mtime"] = mtime
    return _cache["data"]


def local_epoch(wall: datetime) -> float:
    """Epoch seconds of a naive Berlin wall-clock time (plan and live anchors)."""
    return wall.replace(tzinfo=BERLIN).timestamp()


def _station(global_id: str) -> str:
    return ":".join(global_id.split(":")[:3])


def has_realtime(row: dict) -> bool:
    """Any delay, cancellation or extra flag from GTI at a stop of the row."""
    for stop in row["stops"]:
        match = stop.get("match") or {}
        if stop.get("delay") is not None or stop.get("cancelled"):
            return True
        if match.get("delay") is not None or match.get("extra"):
            return True
    return False


def lookup(
    line: str, mode: str, stops: list[tuple[str | None, datetime]], now: float
) -> tuple[str, dict[int, int]] | None:
    """(source, {stop index: delay s}) for stops given as (globalId, planned
    local departure), from the best fresh source that has a delay at
    MIN_MATCHES or more of them and at more than half of those it knows."""
    data = _load()
    if not data or mode not in SOURCES:
        return None
    table, sources = data.get("stops", {}), data.get("sources", {})
    keys = {
        i: f"{line}|{_station(gid)}|{planned:%Y-%m-%dT%H:%M}"
        for i, (gid, planned) in enumerate(stops)
        if gid and planned
    }
    for source in SOURCES[mode]:
        ts = (sources.get(source) or {}).get("ts")
        if not ts or now - ts > MAX_AGE_S[source]:
            continue
        entries = {
            i: table[k][source] for i, k in keys.items() if source in table.get(k, {})
        }
        delays = {
            i: e["delay"] for i, e in entries.items() if e.get("delay") is not None
        }
        if len(delays) >= MIN_MATCHES and len(delays) * 2 > len(entries):
            return source, delays
    return None


def primary_live(mode: str, now: float) -> bool:
    """True while a source for a PRIMARY_MODES mode is fresh: then its
    delays replace GTI's and its GTI courses are refetched only on change."""
    data = _load()
    if not data or mode not in PRIMARY_MODES:
        return False
    sources = data.get("sources", {})
    return any(
        now - ((sources.get(s) or {}).get("ts") or 0) <= MAX_AGE_S[s]
        for s in SOURCES[mode]
    )


def apply(row: dict, global_ids: dict[str, str], now: float) -> None:
    """Set delays from DELFI or SIRI on a row without GTI realtime, or on any
    row of a PRIMARY_MODES mode (GTI delays stay where the source has none),
    plus row["realtime_source"] ("DELFI" or "SIRI")."""
    if row["mode"] not in PRIMARY_MODES and has_realtime(row):
        return
    stops = [
        (
            global_ids.get(s.get("station_id")),
            datetime.fromisoformat(s["at"]) if s.get("at") else None,
        )
        for s in row["stops"]
    ]
    found = lookup(row["line"], row["mode"], stops, now)
    if not found:
        return
    source, delays = found
    for i, delay in delays.items():
        row["stops"][i]["delay"] = delay
    row["realtime_source"] = LABELS[source]
    known = [s["delay"] for s in row["stops"] if s.get("delay") is not None]
    row["max_delay"] = max(known) if known else None
