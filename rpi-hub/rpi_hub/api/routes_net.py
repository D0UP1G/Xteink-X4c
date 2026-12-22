"""Network management endpoints delegating to rpi_hub.net.NetworkManager."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from rpi_hub.api.deps import ApiError, is_ble_transport, require_auth

router = APIRouter(
    prefix="/api/v1/net",
    tags=["network"],
    dependencies=[Depends(require_auth)],
)


class WifiConnectBody(BaseModel):
    profile: str | None = None
    ssid: str | None = None
    password: str | None = None
    save: bool = True


class HotspotBody(BaseModel):
    enable: bool


def _map_net_error(exc: Exception) -> ApiError:
    code = getattr(exc, "code", "NET_ERROR")
    message = getattr(exc, "message", str(exc))
    status = 400 if code == "BAD_REQUEST" else 502
    return ApiError(status, code, message)


@router.get("/status")
async def get_net_status(request: Request) -> dict[str, Any]:
    net_mgr = request.app.state.net_manager
    try:
        data = dict(await net_mgr.get_status())
    except Exception as exc:
        if hasattr(exc, "code") and hasattr(exc, "message"):
            raise _map_net_error(exc) from exc
        raise
    data["ok"] = True
    return data


@router.get("/wifi/scan")
async def get_wifi_scan(
    request: Request,
    rescan: int = Query(default=1, ge=0, le=1),
) -> dict[str, Any]:
    net_mgr = request.app.state.net_manager
    try:
        items = await net_mgr.scan_wifi(rescan=bool(rescan))
    except Exception as exc:
        if hasattr(exc, "code") and hasattr(exc, "message"):
            raise _map_net_error(exc) from exc
        raise
    return {"ok": True, "items": items}


@router.get("/wifi/profiles")
async def get_wifi_profiles(request: Request) -> dict[str, Any]:
    net_mgr = request.app.state.net_manager
    try:
        profiles = await net_mgr.list_saved_profiles()
    except Exception as exc:
        if hasattr(exc, "code") and hasattr(exc, "message"):
            raise _map_net_error(exc) from exc
        raise
    return {"ok": True, "profiles": profiles}


@router.post("/wifi/connect")
async def post_wifi_connect(body: WifiConnectBody, request: Request) -> JSONResponse:
    if not (body.profile and body.profile.strip()) and not (body.ssid and body.ssid.strip()):
        raise ApiError(400, "BAD_REQUEST", "Укажите profile или ssid")

    net_mgr = request.app.state.net_manager
    defer_sec = 0.0 if is_ble_transport(request) else 0.3
    try:
        res = dict(
            await net_mgr.connect_wifi(
                profile=body.profile.strip() if body.profile else None,
                ssid=body.ssid if body.ssid else None,
                password=body.password,
                save=body.save,
                defer_sec=defer_sec,
            )
        )
    except ValueError as exc:
        raise ApiError(400, "BAD_REQUEST", str(exc)) from exc
    except Exception as exc:
        if hasattr(exc, "code") and hasattr(exc, "message"):
            raise _map_net_error(exc) from exc
        raise

    res["ok"] = True
    status_code = 202 if res.get("switching") else 200
    return JSONResponse(status_code=status_code, content=res)


@router.post("/hotspot")
async def post_hotspot(body: HotspotBody, request: Request) -> JSONResponse:
    net_mgr = request.app.state.net_manager
    defer_sec = 0.0 if is_ble_transport(request) else 0.3
    try:
        res = dict(await net_mgr.set_hotspot(body.enable, defer_sec=defer_sec))
    except Exception as exc:
        if hasattr(exc, "code") and hasattr(exc, "message"):
            raise _map_net_error(exc) from exc
        raise

    res["ok"] = True
    status_code = 202 if res.get("switching") else 200
    return JSONResponse(status_code=status_code, content=res)
