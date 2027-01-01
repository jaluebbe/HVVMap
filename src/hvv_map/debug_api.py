"""Token-protected read-only access to selected data files and fetcher status,
for debugging and offline analysis.

Disabled (404) unless HVVMAP_DEBUG_TOKEN_SHA256 holds the SHA-256 hex digest of
the token. Requests send the token as "Authorization: Bearer <token>"; any
failure answers 404 so the endpoints do not reveal themselves.

HVVMAP_DEBUG_DIRS lists the shared directories as "label=/path,label2=/path2".
Only regular, non-hidden files directly in them with an allowed suffix are
listed and served, by their listed name "label/file"; paths are never built
from the request.
"""

import hashlib
import hmac
import json
import os
import statistics
from collections import Counter
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from hvv_map.course_log import read_calls

ALLOWED_SUFFIXES = (".gz", ".zst", ".zip", ".jsonl", ".json", ".csv")
STATUS_KEYS = (
    "hvv:departures:anchor_start",
    "hvv:departures:live",
    "hvv:departures:merged",
    "hvv:trips:courses",
    "hvv:positions_gtilive",
)
STATUS_CALLS = 200

router = APIRouter(prefix="/api/debug", include_in_schema=False)


def _authorize(request: Request) -> None:
    expected = os.environ.get("HVVMAP_DEBUG_TOKEN_SHA256", "").strip().lower()
    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header[:7].lower() == "bearer " else ""
    if not expected or not token:
        raise HTTPException(status_code=404)
    digest = hashlib.sha256(token.encode()).hexdigest()
    if not hmac.compare_digest(digest, expected):
        raise HTTPException(status_code=404)


def _dirs() -> dict[str, Path]:
    out = {}
    for item in os.environ.get("HVVMAP_DEBUG_DIRS", "").split(","):
        label, sep, path = item.partition("=")
        if sep and label.strip() and path.strip() and "/" not in label:
            out[label.strip()] = Path(path.strip())
    return out


def shared_files() -> dict[str, Path]:
    """Listed name -> path of every file that may be served."""
    out = {}
    for label, directory in _dirs().items():
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for path in entries:
            if path.name.startswith(".") or not path.name.endswith(ALLOWED_SUFFIXES):
                continue
            if path.is_file() and not path.is_symlink():
                out[f"{label}/{path.name}"] = path
    return out


@router.get("/files")
def list_files(request: Request):
    _authorize(request)
    files = []
    for name, path in sorted(shared_files().items()):
        try:
            st = path.stat()
        except OSError:
            continue
        files.append({"name": name, "size": st.st_size, "mtime": int(st.st_mtime)})
    return {"files": files}


@router.get("/file")
def get_file(request: Request, name: str):
    _authorize(request)
    path = shared_files().get(name)
    if path is None:
        raise HTTPException(status_code=404)
    return FileResponse(path, media_type="application/octet-stream", filename=path.name)


def status(redis_client) -> dict:
    keys = {}
    for key in STATUS_KEYS:
        raw = redis_client.get(key)
        entry = {"present": raw is not None, "ttl_s": redis_client.ttl(key)}
        if raw is not None:
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = None
            if isinstance(payload, dict):
                data = payload.get("data")
                entry["fetched_at"] = payload.get("fetched_at") or (
                    data.get("fetched_at") if isinstance(data, dict) else None
                )
        keys[key] = entry
    calls = read_calls(redis_client, STATUS_CALLS)
    ms = [c["ms"] for c in calls if isinstance(c.get("ms"), int)]
    return {
        "redis": keys,
        "course_calls": {
            "count": len(calls),
            "newest_at": calls[0]["at"] if calls else None,
            "oldest_at": calls[-1]["at"] if calls else None,
            "results": dict(Counter(c.get("result") for c in calls)),
            "median_ms": int(statistics.median(ms)) if ms else None,
            "max_ms": max(ms) if ms else None,
            "latest": calls[:20],
        },
    }
