import hashlib
import json

import pytest
from fastapi.testclient import TestClient

import hvv_map.api as api_module

TOKEN = "hvm_test-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


class _FakeRedis:
    def __init__(self, values, calls=()):
        self.values, self.calls = values, list(calls)

    def get(self, key):
        value = self.values.get(key)
        return json.dumps(value) if value is not None else None

    def ttl(self, key):
        return 300 if key in self.values else -2

    def lrange(self, key, start, end):
        return [json.dumps(c) for c in self.calls[start : end + 1]]


@pytest.fixture
def client(tmp_path, monkeypatch):
    shared = tmp_path / "siri"
    shared.mkdir()
    (shared / "siri_20270101.jsonl.gz").write_bytes(b"\x1f\x8b" + b"x" * 2000)
    (shared / "hamburg_gtfs_20270101.zip").write_bytes(b"PK")
    (shared / ".env").write_text("SECRET=1")
    (shared / "client.key").write_text("key")
    (tmp_path / "secret.json").write_text("{}")
    (shared / "link.json").symlink_to(tmp_path / "secret.json")
    monkeypatch.setenv(
        "HVVMAP_DEBUG_TOKEN_SHA256", hashlib.sha256(TOKEN.encode()).hexdigest()
    )
    monkeypatch.setenv(
        "HVVMAP_DEBUG_DIRS", f"siri={shared},missing={tmp_path / 'nope'}"
    )
    return TestClient(api_module.app)


def test_lists_only_allowed_files(client):
    response = client.get("/api/debug/files", headers=HEADERS)
    assert response.status_code == 200
    files = response.json()["files"]
    assert [f["name"] for f in files] == [
        "siri/hamburg_gtfs_20270101.zip",
        "siri/siri_20270101.jsonl.gz",
    ]
    assert files[1]["size"] == 2002


def test_serves_listed_file_unchanged(client):
    response = client.get(
        "/api/debug/file",
        params={"name": "siri/siri_20270101.jsonl.gz"},
        headers={**HEADERS, "Accept-Encoding": "gzip"},
    )
    assert response.status_code == 200
    assert "content-encoding" not in response.headers
    assert response.content == b"\x1f\x8b" + b"x" * 2000


@pytest.mark.parametrize(
    "name",
    [
        "siri/.env",
        "siri/client.key",
        "siri/link.json",
        "siri/../secret.json",
        "../secret.json",
        "secret.json",
    ],
)
def test_refuses_unlisted_names(client, name):
    assert (
        client.get(
            "/api/debug/file", params={"name": name}, headers=HEADERS
        ).status_code
        == 404
    )


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": TOKEN},
        {"Authorization": "Bearer "},
    ],
)
def test_refuses_missing_or_wrong_token(client, headers):
    assert client.get("/api/debug/files", headers=headers).status_code == 404
    assert client.get("/api/debug/status", headers=headers).status_code == 404


def test_disabled_without_configured_hash(client, monkeypatch):
    monkeypatch.delenv("HVVMAP_DEBUG_TOKEN_SHA256")
    assert client.get("/api/debug/files", headers=HEADERS).status_code == 404


def test_not_in_openapi_schema(client):
    paths = client.get("/openapi.json").json()["paths"]
    assert not any(p.startswith("/api/debug") for p in paths)


def test_status_reports_keys_and_course_calls(client, monkeypatch):
    calls = [
        {"at": 20, "result": "ok", "ms": 300},
        {"at": 10, "result": "error", "ms": 5100},
    ]
    fake = _FakeRedis(
        {"hvv:departures:live": {"fetched_at": 1767258000, "departures": []}}, calls
    )
    monkeypatch.setattr(api_module, "_redis_client", fake)
    body = client.get("/api/debug/status", headers=HEADERS).json()
    assert body["redis"]["hvv:departures:live"] == {
        "present": True,
        "ttl_s": 300,
        "fetched_at": 1767258000,
    }
    assert body["redis"]["hvv:trips:courses"] == {"present": False, "ttl_s": -2}
    cc = body["course_calls"]
    assert (cc["count"], cc["newest_at"], cc["oldest_at"]) == (2, 20, 10)
    assert cc["results"] == {"ok": 1, "error": 1} and cc["max_ms"] == 5100
