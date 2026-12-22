"""Tests for BLE chunked framing codec, BleApiBridge, and BleGattSessionManager."""

from __future__ import annotations

import json
import struct
import time

from fastapi import FastAPI, Header, HTTPException, Request
import pytest

from rpi_hub.ble import (
    BLE_RX_CHAR_UUID,
    BLE_SERVICE_UUID,
    BLE_TX_CHAR_UUID,
    DEFAULT_BLE_NAME,
    FLAG_ABORT,
    FLAG_FIRST,
    FLAG_LAST,
    BleApiBridge,
    BleFrameCodec,
    BleGattServer,
    FeedStatus,
    FrameReassembler,
    clamp_chunk_limit,
    crc16_ccitt,
    encode_abort,
    encode_frames,
)
from rpi_hub.ble.gatt_server import BleGattSessionManager


def _make_test_app(auth_token: str = "secret-tok") -> FastAPI:
    app = FastAPI()

    def _check_auth(authorization: str | None, x_hub_token: str | None) -> None:
        if not auth_token:
            return
        tok = ""
        if authorization and authorization.lower().startswith("bearer "):
            tok = authorization[7:].strip()
        elif x_hub_token:
            tok = x_hub_token.strip()
        if tok != auth_token:
            raise HTTPException(
                status_code=401,
                detail={"ok": False, "error": {"code": "UNAUTHORIZED", "message": "bad token"}},
            )

    @app.get("/api/v1/health")
    async def health() -> dict:
        return {"ok": True, "service": "x4c-rpi-hub", "proto": 1}

    @app.post("/api/v1/auth/hello")
    async def auth_hello(request: Request) -> dict:
        body = await request.json()
        return {
            "ok": True,
            "authenticated": True,
            "client": body.get("client", ""),
            "transport": request.headers.get("X-Transport", "http"),
        }

    @app.get("/api/v1/tg/dialogs")
    async def dialogs(
        request: Request,
        offset: int = 0,
        limit: int = 15,
        authorization: str | None = Header(default=None),
        x_hub_token: str | None = Header(default=None),
    ) -> dict:
        _check_auth(authorization, x_hub_token)
        return {
            "ok": True,
            "offset": offset,
            "limit": limit,
            "transport": request.headers.get("X-Transport", "http"),
            "items": [{"chat_id": "123", "title": "Анна Смирнова — Привет!"}],
        }

    @app.post("/api/v1/net/wifi/connect")
    async def wifi_connect(
        request: Request,
        authorization: str | None = Header(default=None),
        x_hub_token: str | None = Header(default=None),
    ) -> dict:
        _check_auth(authorization, x_hub_token)
        body = await request.json()
        return {
            "ok": True,
            "switching": request.headers.get("X-Transport") != "ble",
            "ssid": body.get("ssid"),
            "transport": request.headers.get("X-Transport", "http"),
        }

    @app.get("/api/v1/sites/article")
    async def big_article(
        size: int = 100,
        authorization: str | None = Header(default=None),
        x_hub_token: str | None = Header(default=None),
    ) -> dict:
        _check_auth(authorization, x_hub_token)
        return {"ok": True, "text": "Привет мир! " * size}

    @app.get("/api/v1/files/download")
    async def raw_download(
        authorization: str | None = Header(default=None),
        x_hub_token: str | None = Header(default=None),
    ):
        from fastapi.responses import Response

        _check_auth(authorization, x_hub_token)
        return Response(content=b"\x00\x01\x02", media_type="application/octet-stream")

    return app


def test_uuids_and_codec_constants() -> None:
    assert BLE_SERVICE_UUID == "8f4e0001-6b7a-4c3e-9a1d-587465696e6b"
    assert BLE_RX_CHAR_UUID == "8f4e0002-6b7a-4c3e-9a1d-587465696e6b"
    assert BLE_TX_CHAR_UUID == "8f4e0003-6b7a-4c3e-9a1d-587465696e6b"
    assert DEFAULT_BLE_NAME == "X4C-RPi-Hub"
    assert BleFrameCodec.SERVICE_UUID == BLE_SERVICE_UUID


def test_crc16_ccitt_vectors() -> None:
    assert crc16_ccitt(b"123456789") == 0x29B1
    cyrillic = "Привет".encode("utf-8")
    assert cyrillic == bytes.fromhex("d09fd180d0b8d0b2d0b5d182")
    assert len(cyrillic) == 12
    assert crc16_ccitt(cyrillic) == 0xF246


def test_clamp_chunk_limit() -> None:
    assert clamp_chunk_limit(10) == 20
    assert clamp_chunk_limit(23) == 20
    assert clamp_chunk_limit(64) == 61
    assert clamp_chunk_limit(185) == 182
    assert clamp_chunk_limit(247) == 244
    assert clamp_chunk_limit(517) == 244


def test_single_chunk_wire_layout() -> None:
    payload = b'{"ok":true}'
    chunks = encode_frames(7, payload, negotiated_mtu=247)
    assert len(chunks) == 1
    chunk = chunks[0]
    flags, msg_id, seq, total_len, crc = struct.unpack_from("<BHHIH", chunk, 0)
    assert flags == (FLAG_FIRST | FLAG_LAST)
    assert msg_id == 7
    assert seq == 0
    assert total_len == len(payload)
    assert crc == crc16_ccitt(payload)
    assert chunk[11:] == payload


@pytest.mark.parametrize("mtu", [23, 24, 25, 26, 27, 32, 64, 128, 185, 247, 517])
def test_cyrillic_utf8_roundtrip_all_mtus(mtu: int) -> None:
    obj = {
        "m": "POST",
        "p": "/api/v1/tg/reply",
        "b": {
            "text": "Привет, Анна! Как дела? Читаю книгу «Пикник на обочине» — очень интересно! Ёжик и яблоки.",
            "emoji": "📚",
        },
    }
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    chunks = encode_frames(42, raw, negotiated_mtu=mtu)
    limit = clamp_chunk_limit(mtu)
    assert all(len(c) <= limit for c in chunks)

    # At MTU=23 chunk boundaries slice across multi-byte UTF-8 Cyrillic sequences
    if mtu == 23:
        split_hits = 0
        for idx, ch in enumerate(chunks):
            hdr = 11 if idx == 0 else 5
            try:
                ch[hdr:].decode("utf-8")
            except UnicodeDecodeError:
                split_hits += 1
        assert split_hits >= 1

    r = FrameReassembler(max_payload_bytes=32768)
    status = None
    for idx, ch in enumerate(chunks):
        status = r.feed_chunk(ch)
        if idx + 1 < len(chunks):
            assert status == FeedStatus.NEED_MORE
    assert status == FeedStatus.COMPLETE
    assert r.message_id == 42
    assert r.payload == raw
    assert json.loads(r.payload.decode("utf-8")) == obj


def test_cyrillic_split_at_every_single_byte_boundary() -> None:
    # Force slice boundaries inside every single 2-byte Cyrillic codepoint
    raw = "АБВГДЕЁЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЫЬЭЮЯабвгдеёжзийклмнопрстуфхцчшщъыьэюя".encode("utf-8")
    # Check manual 1-byte continuation slices matching wire format
    crc = crc16_ccitt(raw)
    r = FrameReassembler(max_payload_bytes=4096)
    first = struct.pack("<BHHIH", FLAG_FIRST, 9, 0, len(raw), crc) + raw[:1]
    assert r.feed_chunk(first) == FeedStatus.NEED_MORE
    for i in range(1, len(raw)):
        flags = FLAG_LAST if i == len(raw) - 1 else 0
        cont = struct.pack("<BHH", flags, 9, i) + raw[i : i + 1]
        status = r.feed_chunk(cont)
        if i < len(raw) - 1:
            assert status == FeedStatus.NEED_MORE
        else:
            assert status == FeedStatus.COMPLETE
    assert r.payload.decode("utf-8") == raw.decode("utf-8")


def test_reassembler_error_cases_and_abort() -> None:
    r = FrameReassembler(max_payload_bytes=100)

    # Too short
    assert r.feed_chunk(b"\x01\x02") == FeedStatus.ERROR

    # Reserved flags
    assert r.feed_chunk(struct.pack("<BHH", 0x08, 1, 0)) == FeedStatus.ERROR

    # Unexpected continuation
    assert r.feed_chunk(struct.pack("<BHH", 0, 1, 1) + b"abc") == FeedStatus.ERROR

    # Oversized total_len
    oversized = struct.pack("<BHHIH", FLAG_FIRST | FLAG_LAST, 5, 0, 200, 0)
    assert r.feed_chunk(oversized) == FeedStatus.ERROR
    assert r.message_id == 5

    # Abort ("Привет мир! " is 20 UTF-8 bytes -> 60 bytes <= max_payload_bytes=100, 4 chunks at MTU=23)
    chunks = encode_frames(11, "Привет мир! " * 3, negotiated_mtu=23)
    assert len(chunks) >= 4
    assert r.feed_chunk(chunks[0]) == FeedStatus.NEED_MORE
    assert r.feed_chunk(encode_abort(11)) == FeedStatus.ABORTED
    assert r.message_id == 11
    assert not r.in_progress

    # CRC mismatch
    bad = bytearray(chunks[-1])
    bad[-1] ^= 0xFF
    assert r.feed_chunk(chunks[0]) == FeedStatus.NEED_MORE
    for ch in chunks[1:-1]:
        assert r.feed_chunk(ch) == FeedStatus.NEED_MORE
    assert r.feed_chunk(bytes(bad)) == FeedStatus.ERROR
    assert r.message_id == 11
    assert "crc16" in r.error_reason

    # Sequence mismatch
    assert r.feed_chunk(chunks[0]) == FeedStatus.NEED_MORE
    assert r.feed_chunk(chunks[2]) == FeedStatus.ERROR
    assert "seq" in r.error_reason

    # Msg ID mismatch
    assert r.feed_chunk(chunks[0]) == FeedStatus.NEED_MORE
    wrong_id = bytearray(chunks[1])
    wrong_id[1] = 99
    assert r.feed_chunk(bytes(wrong_id)) == FeedStatus.ERROR
    assert "msg_id" in r.error_reason

    # New FLAG_FIRST resets stale in-flight transfer cleanly
    assert r.feed_chunk(chunks[0]) == FeedStatus.NEED_MORE
    fresh = encode_frames(12, '{"ok":true}', negotiated_mtu=247)
    assert r.feed_chunk(fresh[0]) == FeedStatus.COMPLETE
    assert r.message_id == 12
    assert r.payload == b'{"ok":true}'


def test_reassembler_timeout() -> None:
    r = FrameReassembler(max_payload_bytes=1024, timeout_sec=0.05)
    chunks = encode_frames(21, "А" * 80, negotiated_mtu=23)
    assert r.feed_chunk(chunks[0]) == FeedStatus.NEED_MORE
    time.sleep(0.08)
    assert r.feed_chunk(chunks[1]) == FeedStatus.ERROR
    assert "timed out" in r.error_reason


def test_encode_validation() -> None:
    with pytest.raises(ValueError):
        encode_frames(0, b"hi")
    with pytest.raises(ValueError):
        encode_frames(65536, b"hi")
    with pytest.raises(ValueError):
        encode_frames(1, b"")
    with pytest.raises(ValueError):
        encode_frames(1, b"x" * 65536)
    with pytest.raises(ValueError):
        encode_abort(0)


@pytest.mark.asyncio
async def test_ble_api_bridge_auth_and_dispatch() -> None:
    bridge = BleApiBridge(_make_test_app("secret-tok"), auth_token="secret-tok")

    # 1. /health requires no auth
    raw_resp = await bridge.handle_json_message(
        json.dumps({"m": "GET", "p": "/api/v1/health"}),
        session_id="dev1",
    )
    resp = json.loads(raw_resp.decode("utf-8"))
    assert resp == {"s": 200, "d": {"ok": True, "service": "x4c-rpi-hub", "proto": 1}}

    # 2. Protected route rejected before auth
    raw_unauth = await bridge.handle_json_message(
        json.dumps({"m": "GET", "p": "/api/v1/tg/dialogs"}),
        session_id="dev1",
    )
    unauth = json.loads(raw_unauth.decode("utf-8"))
    assert unauth["s"] == 401
    assert unauth["d"]["error"]["code"] == "UNAUTHORIZED"

    # 3. Wrong token on auth/hello fails
    raw_bad_hello = await bridge.handle_json_message(
        json.dumps({"m": "POST", "p": "/api/v1/auth/hello", "b": {"token": "wrong"}}),
        session_id="dev1",
    )
    assert json.loads(raw_bad_hello)["s"] == 401
    assert not bridge.is_session_authenticated("dev1")

    # 4. Valid auth/hello authenticates session & sets X-Transport: ble
    raw_hello = await bridge.handle_json_message(
        json.dumps({"m": "POST", "p": "/api/v1/auth/hello", "b": {"token": "secret-tok", "client": "x4c"}}),
        session_id="dev1",
    )
    hello = json.loads(raw_hello)
    assert hello["s"] == 200
    assert hello["d"]["transport"] == "ble"
    assert bridge.is_session_authenticated("dev1")

    # 5. Authenticated session can omit "t" on subsequent requests; query params forwarded
    raw_dialogs = await bridge.handle_json_message(
        json.dumps({"m": "GET", "p": "/api/v1/tg/dialogs", "q": {"offset": 5, "limit": 10}}),
        session_id="dev1",
    )
    dialogs = json.loads(raw_dialogs.decode("utf-8"))
    assert dialogs["s"] == 200
    assert dialogs["d"]["offset"] == 5
    assert dialogs["d"]["limit"] == 10
    assert dialogs["d"]["transport"] == "ble"
    assert "Анна Смирнова" in dialogs["d"]["items"][0]["title"]
    # Raw UTF-8 Cyrillic preserved (NOT \u04XX escaped)
    assert "\\u04" not in raw_dialogs.decode("utf-8")

    # 6. Explicit bad token overrides session auth and returns 401
    raw_bad_tok = await bridge.handle_json_message(
        json.dumps({"m": "GET", "p": "/api/v1/tg/dialogs", "t": "nope"}),
        session_id="dev1",
    )
    assert json.loads(raw_bad_tok)["s"] == 401

    # 7. Another session is NOT authenticated
    raw_dev2 = await bridge.handle_json_message(
        json.dumps({"m": "GET", "p": "/api/v1/tg/dialogs"}),
        session_id="dev2",
    )
    assert json.loads(raw_dev2)["s"] == 401

    # 8. clear_session revokes auth on disconnect
    bridge.clear_session("dev1")
    raw_after_dc = await bridge.handle_json_message(
        json.dumps({"m": "GET", "p": "/api/v1/tg/dialogs"}),
        session_id="dev1",
    )
    assert json.loads(raw_after_dc)["s"] == 401

    # 9. Invalid path / traversal / non-JSON / bad JSON handled cleanly
    assert json.loads(await bridge.handle_json_message(b"{not json"))["d"]["error"]["code"] == "FRAME_ERROR"
    assert json.loads(await bridge.handle_json_message(b"\xff\xfe"))["d"]["error"]["code"] == "FRAME_ERROR"
    assert (
        json.loads(await bridge.handle_json_message(json.dumps({"m": "GET", "p": "/api/v1/../secret"})))["s"]
        == 400
    )
    assert (
        json.loads(await bridge.handle_json_message(json.dumps({"m": "GET", "p": "/api/v1/files/download", "t": "secret-tok"})))["s"]
        == 400
    )

    # 10. Oversized response returns 413 FILE_TOO_LARGE_FOR_BLE
    small_bridge = BleApiBridge(_make_test_app(""), auth_token="", max_resp_bytes=512)
    raw_big = await small_bridge.handle_json_message(
        json.dumps({"m": "GET", "p": "/api/v1/sites/article", "q": {"size": 200}}),
    )
    big = json.loads(raw_big)
    assert big["s"] == 413
    assert big["d"]["error"]["code"] == "FILE_TOO_LARGE_FOR_BLE"


@pytest.mark.asyncio
async def test_ble_session_manager_full_chunked_roundtrip() -> None:
    bridge = BleApiBridge(_make_test_app("tok"), auth_token="tok")
    tx_chunks: list[bytes] = []

    async def notify(frame: bytes) -> None:
        tx_chunks.append(frame)

    mgr = BleGattSessionManager(bridge, notify, inter_chunk_delay_sec=0.0)

    # Send Cyrillic request over tiny MTU=23
    req = json.dumps(
        {
            "m": "POST",
            "p": "/api/v1/net/wifi/connect",
            "t": "tok",
            "b": {"ssid": "Домашний Wi-Fi", "password": "supersecretpassword"},
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")

    rx_chunks = encode_frames(77, req, negotiated_mtu=23)
    assert len(rx_chunks) > 5
    for ch in rx_chunks:
        await mgr.handle_rx_chunk(ch, session_id="devA", mtu=23)

    assert len(tx_chunks) > 1
    assert all(len(c) <= 20 for c in tx_chunks)
    r = FrameReassembler(max_payload_bytes=49152)
    for idx, ch in enumerate(tx_chunks):
        st = r.feed_chunk(ch)
        if idx + 1 < len(tx_chunks):
            assert st == FeedStatus.NEED_MORE
        else:
            assert st == FeedStatus.COMPLETE
    assert r.message_id == 77
    resp = json.loads(r.payload.decode("utf-8"))
    assert resp["s"] == 200
    assert resp["d"]["switching"] is False
    assert resp["d"]["transport"] == "ble"
    assert resp["d"]["ssid"] == "Домашний Wi-Fi"

    # Bad frame triggers FRAME_ERROR notification echoing msg_id
    tx_chunks.clear()
    bad_frame = struct.pack("<BHHIH", FLAG_FIRST | FLAG_LAST, 88, 0, 5, 0x1234) + b"hello"
    await mgr.handle_rx_chunk(bad_frame, session_id="devA", mtu=247)
    assert len(tx_chunks) == 1
    r.reset()
    assert r.feed_chunk(tx_chunks[0]) == FeedStatus.COMPLETE
    assert r.message_id == 88
    err_resp = json.loads(r.payload.decode("utf-8"))
    assert err_resp["s"] == 400
    assert err_resp["d"]["error"]["code"] == "FRAME_ERROR"

    # Disconnect clears session auth
    mgr.on_disconnect("devA")
    assert not bridge.is_session_authenticated("devA")


@pytest.mark.asyncio
async def test_gatt_server_graceful_disabled_or_no_bluez() -> None:
    bridge = BleApiBridge(_make_test_app(""), auth_token="")
    srv_disabled = BleGattServer(bridge, enabled=False)
    assert await srv_disabled.start() is False
    assert srv_disabled.is_running is False
    await srv_disabled.stop()


@pytest.mark.asyncio
async def test_gatt_server_bluez_registration_and_introspection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify nested dbus-fast ServiceInterface classes define & introspect cleanly."""
    import dbus_fast.aio

    exported: dict[str, object] = {}
    calls: list[str] = []

    class _FakeIface:
        def __init__(self, name: str) -> None:
            self._name = name

        async def call_set(self, iface: str, prop: str, val: object) -> None:
            calls.append(f"set:{iface}.{prop}")

        async def call_register_application(self, path: str, opts: dict) -> None:
            calls.append(f"reg_app:{path}")

        async def call_register_advertisement(self, path: str, opts: dict) -> None:
            calls.append(f"reg_adv:{path}")

        async def call_unregister_advertisement(self, path: str) -> None:
            calls.append(f"unreg_adv:{path}")

        async def call_unregister_application(self, path: str) -> None:
            calls.append(f"unreg_app:{path}")

    class _FakeProxy:
        def get_interface(self, name: str) -> _FakeIface:
            return _FakeIface(name)

    class _FakeBus:
        def __init__(self, bus_type: object = None) -> None:
            pass

        async def connect(self) -> "_FakeBus":
            return self

        def export(self, path: str, iface: object) -> None:
            # Trigger real dbus-fast introspection validation on every exported interface!
            iface.introspect()  # type: ignore[attr-defined]
            exported[path] = iface

        def add_message_handler(self, handler: object) -> None:
            calls.append("add_msg_handler")

        async def introspect(self, service: str, path: str) -> object:
            return object()

        def get_proxy_object(self, service: str, path: str, intro: object) -> _FakeProxy:
            return _FakeProxy()

        def disconnect(self) -> None:
            calls.append("disconnect")

    monkeypatch.setattr(dbus_fast.aio, "MessageBus", _FakeBus)

    bridge = BleApiBridge(_make_test_app("tok"), auth_token="tok")
    srv = BleGattServer(bridge, local_name="X4C-Test", adapter="hci0", enabled=True)
    assert await srv.start() is True
    assert srv.is_running is True
    assert "/org/bluez/x4c_rpi_hub" in exported
    assert "/org/bluez/x4c_rpi_hub/service0" in exported
    assert "/org/bluez/x4c_rpi_hub/service0/char0" in exported
    assert "/org/bluez/x4c_rpi_hub/service0/char1" in exported
    assert "/org/bluez/x4c_rpi_hub/adv0" in exported
    assert "reg_app:/org/bluez/x4c_rpi_hub" in calls
    assert "reg_adv:/org/bluez/x4c_rpi_hub/adv0" in calls

    await srv.stop()
    assert srv.is_running is False
    assert "unreg_adv:/org/bluez/x4c_rpi_hub/adv0" in calls
    assert "unreg_app:/org/bluez/x4c_rpi_hub" in calls
    assert "disconnect" in calls
