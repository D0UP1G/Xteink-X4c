"""System endpoints: health, auth handshake, aggregated status, and unified /rpc."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from rpi_hub import PROTO_VERSION, SERVICE_NAME, __version__
from rpi_hub.api.deps import (
    ApiError,
    extract_request_token,
    require_auth,
    verify_token_value,
)

router = APIRouter(prefix="/api/v1", tags=["system"])


class AuthHelloBody(BaseModel):
    token: str | None = None
    client: str = "x4c"
    fw_version: str = ""
    lang: str = "ru"


class RpcEnvelopeBody(BaseModel):
    m: str = "GET"
    p: str
    t: str | None = None
    q: dict[str, Any] | None = None
    b: dict[str, Any] | None = None


@router.get("/health")
async def get_health(request: Request) -> dict[str, Any]:
    cfg = request.app.state.config
    return {
        "ok": True,
        "service": SERVICE_NAME,
        "version": __version__,
        "proto": PROTO_VERSION,
        "auth_required": bool(cfg.server.auth_token),
    }


@router.post("/auth/hello")
async def post_auth_hello(body: AuthHelloBody, request: Request) -> dict[str, Any]:
    cfg = request.app.state.config
    expected = cfg.server.auth_token
    provided = body.token if body.token is not None else extract_request_token(request)
    if expected and not verify_token_value(provided, expected):
        raise ApiError(401, "UNAUTHORIZED", "Неверный токен авторизации")

    import socket

    hostname = socket.gethostname()
    return {
        "ok": True,
        "authenticated": True,
        "hostname": hostname,
        "proto": PROTO_VERSION,
        "ble_max_json": 32768,
    }


@router.get("/status", dependencies=[Depends(require_auth)])
async def get_status(request: Request) -> dict[str, Any]:
    net_mgr = request.app.state.net_manager
    tg_svc = request.app.state.tg_service
    sites_svc = request.app.state.sites_service
    files_svc = request.app.state.files_service

    net_summary = await net_mgr.get_system_summary()
    tg_summary = await tg_svc.get_status_summary()

    return {
        "ok": True,
        "hostname": net_summary.get("hostname", "raspberrypi"),
        "uptime_sec": net_summary.get("uptime_sec", 0),
        "cpu_temp_c": net_summary.get("cpu_temp_c", 0.0),
        "mem_used_pct": net_summary.get("mem_used_pct", 0),
        "net": net_summary.get("net", {}),
        "tg": tg_summary,
        "counts": {
            "sites": len(sites_svc.list_sites()),
            "file_roots": len(files_svc.list_roots()),
        },
    }


@router.post("/rpc", dependencies=[Depends(require_auth)])
async def post_rpc(body: RpcEnvelopeBody, request: Request) -> dict[str, Any]:
    """Dispatch a BLE-style request envelope in-process against the FastAPI app."""
    method = body.m.strip().upper()
    if method not in ("GET", "POST"):
        return {
            "s": 400,
            "d": {
                "ok": False,
                "error": {"code": "BAD_REQUEST", "message": f"Unsupported method: {method}"},
            },
        }
    path = body.p.strip()
    if not path.startswith("/api/v1/") or path == "/api/v1/rpc" or "?" in path:
        return {
            "s": 400,
            "d": {
                "ok": False,
                "error": {"code": "BAD_REQUEST", "message": f"Invalid RPC path: {path}"},
            },
        }

    query_str = ""
    if body.q:
        pairs = [
            (str(k), ("1" if v else "0") if isinstance(v, bool) else str(v))
            for k, v in body.q.items()
            if v is not None
        ]
        if pairs:
            query_str = "?" + urlencode(pairs)

    headers: dict[str, str] = {"X-Transport": "ble"}
    token = body.t if body.t is not None else extract_request_token(request)
    if token:
        headers["Authorization"] = f"Bearer {token}"

    transport = httpx.ASGITransport(app=request.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://rpc.local") as client:
        resp = await client.request(
            method,
            f"{path}{query_str}",
            headers=headers,
            json=body.b if method == "POST" else None,
        )

    try:
        payload = resp.json()
    except Exception:
        payload = {
            "ok": False,
            "error": {"code": "INTERNAL_ERROR", "message": "Non-JSON response from RPC target"},
        }
    return {"s": resp.status_code, "d": payload}
