"""Tests for HTTP protocol conformance, authentication, /rpc, and net route delegation."""

from __future__ import annotations

import base64
from pathlib import Path

from fastapi.testclient import TestClient

from rpi_hub.config import HubConfig, ServerConfig
from rpi_hub.main import create_app
from tests.conftest import TEST_TOKEN, FakeNetManager


def test_health_no_auth_required(app_and_client):
    _, client = app_and_client
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["service"] == "x4c-rpi-hub"
    assert data["proto"] == 1
    assert data["auth_required"] is True


def test_auth_enforced_on_protected_endpoints(app_and_client):
    _, client = app_and_client
    resp = client.get("/api/v1/status")
    assert resp.status_code == 401
    body = resp.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "UNAUTHORIZED"

    # Wrong token
    resp2 = client.get("/api/v1/status", headers={"Authorization": "Bearer wrong"})
    assert resp2.status_code == 401

    # Valid Bearer token
    resp3 = client.get("/api/v1/status", headers={"Authorization": f"Bearer {TEST_TOKEN}"})
    assert resp3.status_code == 200
    assert resp3.json()["ok"] is True

    # Valid X-Hub-Token alias
    resp4 = client.get("/api/v1/status", headers={"X-Hub-Token": TEST_TOKEN})
    assert resp4.status_code == 200
    assert resp4.json()["ok"] is True


def test_auth_disabled_when_token_empty(fake_net: FakeNetManager):
    cfg = HubConfig(server=ServerConfig(auth_token="", mdns_enabled=False))
    app = create_app(cfg, net_manager=fake_net, enable_background_transports=False)
    with TestClient(app) as client:
        assert client.get("/api/v1/health").json()["auth_required"] is False
        assert client.get("/api/v1/status").status_code == 200


def test_auth_hello_handshake(app_and_client):
    _, client = app_and_client
    bad = client.post("/api/v1/auth/hello", json={"token": "nope", "client": "x4c"})
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "UNAUTHORIZED"

    ok = client.post(
        "/api/v1/auth/hello",
        json={"token": TEST_TOKEN, "client": "x4c", "fw_version": "2.1.0", "lang": "ru"},
    )
    assert ok.status_code == 200
    data = ok.json()
    assert data["ok"] is True
    assert data["authenticated"] is True
    assert data["proto"] == 1
    assert data["ble_max_json"] == 32768


def test_status_aggregated_schema(app_and_client, auth_headers):
    _, client = app_and_client
    data = client.get("/api/v1/status", headers=auth_headers).json()
    assert data["ok"] is True
    assert data["hostname"] == "rpi-test"
    assert "net" in data and data["net"]["wifi_state"] == "connected"
    assert "tg" in data and data["tg"]["configured"] is False
    assert data["counts"] == {"sites": 1, "file_roots": 1}


def test_net_wifi_connect_http_deferred_vs_ble_sync(app_and_client, auth_headers, fake_net):
    _, client = app_and_client

    # Over Wi-Fi HTTP -> 202 switching=true, defer_sec=0.3
    r_http = client.post(
        "/api/v1/net/wifi/connect",
        headers=auth_headers,
        json={"ssid": "PhoneHotspot", "password": "secretpassword", "save": True},
    )
    assert r_http.status_code == 202
    assert r_http.json()["switching"] is True
    assert fake_net.last_connect_args["defer_sec"] == 0.3

    # Over BLE header -> 200 switching=false, defer_sec=0.0
    r_ble = client.post(
        "/api/v1/net/wifi/connect",
        headers={**auth_headers, "X-Transport": "ble"},
        json={"ssid": "PhoneHotspot", "password": "secretpassword", "save": True},
    )
    assert r_ble.status_code == 200
    assert r_ble.json()["switching"] is False
    assert fake_net.last_connect_args["defer_sec"] == 0.0

    # Hotspot toggle HTTP vs BLE
    h_http = client.post("/api/v1/net/hotspot", headers=auth_headers, json={"enable": True})
    assert h_http.status_code == 202
    assert fake_net.last_hotspot_args["defer_sec"] == 0.3

    h_ble = client.post(
        "/api/v1/net/hotspot",
        headers={**auth_headers, "X-Transport": "ble"},
        json={"enable": True},
    )
    assert h_ble.status_code == 200
    assert h_ble.json()["hotspot_active"] is True
    assert fake_net.last_hotspot_args["defer_sec"] == 0.0


def test_net_wifi_connect_requires_profile_or_ssid(app_and_client, auth_headers):
    _, client = app_and_client
    r = client.post("/api/v1/net/wifi/connect", headers=auth_headers, json={})
    assert r.status_code == 400
    assert r.json()["ok"] is False
    assert r.json()["error"]["code"] == "BAD_REQUEST"


def test_rpc_unified_envelope(app_and_client, auth_headers):
    _, client = app_and_client
    # Auth required on /rpc itself
    unauth = client.post("/api/v1/rpc", json={"m": "GET", "p": "/api/v1/tg/templates"})
    assert unauth.status_code == 401

    resp = client.post(
        "/api/v1/rpc",
        headers=auth_headers,
        json={"m": "GET", "p": "/api/v1/tg/templates", "t": TEST_TOKEN, "q": None, "b": None},
    )
    assert resp.status_code == 200
    env = resp.json()
    assert env["s"] == 200
    assert env["d"]["ok"] is True
    assert len(env["d"]["templates"]) == 3

    # /rpc executes with X-Transport: ble so hotspot toggle is synchronous (200)
    rpc_hs = client.post(
        "/api/v1/rpc",
        headers=auth_headers,
        json={"m": "POST", "p": "/api/v1/net/hotspot", "t": TEST_TOKEN, "b": {"enable": True}},
    )
    assert rpc_hs.status_code == 200
    assert rpc_hs.json()["s"] == 200
    assert rpc_hs.json()["d"]["switching"] is False

    # Reject recursion / invalid paths
    bad_rpc = client.post(
        "/api/v1/rpc",
        headers=auth_headers,
        json={"m": "POST", "p": "/api/v1/rpc"},
    )
    assert bad_rpc.status_code == 200
    assert bad_rpc.json()["s"] == 400
    assert bad_rpc.json()["d"]["error"]["code"] == "BAD_REQUEST"


def test_validation_error_uses_protocol_error_shape(app_and_client, auth_headers):
    _, client = app_and_client
    resp = client.get("/api/v1/tg/dialogs?limit=999", headers=auth_headers)
    assert resp.status_code == 400
    body = resp.json()
    assert body["ok"] is False
    assert body["error"]["code"] == "BAD_REQUEST"


def test_cyrillic_download_headers_and_chunk(app_and_client, auth_headers, books_dir: Path):
    _, client = app_and_client
    sample_text = "Привет, мир! Это тест кириллицы для Xteink X4C.\n" * 20
    (books_dir / "Тестовая книга.txt").write_text(sample_text, encoding="utf-8")

    # Binary download succeeds with RFC 5987 Content-Disposition and ASCII-safe X-Suggested-Filename
    dl = client.get(
        "/api/v1/files/download",
        headers=auth_headers,
        params={"root": "books", "path": "Тестовая книга.txt", "format": "raw"},
    )
    assert dl.status_code == 200
    assert dl.content == sample_text.encode("utf-8")
    assert "filename*=UTF-8''" in dl.headers["content-disposition"]
    dl.headers["x-suggested-filename"].encode("ascii")

    # Chunk download reassembles identically
    chunks = []
    offset = 0
    while True:
        cr = client.get(
            "/api/v1/files/chunk",
            headers=auth_headers,
            params={
                "root": "books",
                "path": "Тестовая книга.txt",
                "format": "raw",
                "offset": offset,
                "length": 512,
            },
        )
        assert cr.status_code == 200
        cdata = cr.json()
        raw = base64.b64decode(cdata["data_b64"])
        chunks.append(raw)
        offset += cdata["length"]
        if cdata["eof"]:
            break
    assert b"".join(chunks).decode("utf-8") == sample_text
