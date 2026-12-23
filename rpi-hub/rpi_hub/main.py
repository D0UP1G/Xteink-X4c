"""FastAPI application factory, lifespan manager (TG, BLE, mDNS), and CLI entrypoint."""

from __future__ import annotations

import argparse
import logging
import socket
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from rpi_hub import SERVICE_NAME, __version__
from rpi_hub.api import routes_cf, routes_files, routes_net, routes_sites, routes_system, routes_tg
from rpi_hub.api.deps import ApiError, error_response, map_http_exception
from rpi_hub.config import HubConfig, load_config
from rpi_hub.services.codeforces_service import CodeforcesEduService
from rpi_hub.services.files_service import FilesService
from rpi_hub.services.sites_service import SitesService
from rpi_hub.services.telegram_service import TelegramService

logger = logging.getLogger("rpi_hub")


class _FallbackNetworkManager:
    """Minimal degraded stub used only if rpi_hub.net is not importable."""

    def __init__(self, port: int = 8765) -> None:
        self._port = port

    async def get_system_summary(self) -> dict[str, Any]:
        return {
            "hostname": socket.gethostname(),
            "uptime_sec": 0,
            "cpu_temp_c": 0.0,
            "mem_used_pct": 0,
            "net": {
                "wifi_state": "unavailable",
                "ssid": None,
                "ip": None,
                "signal_pct": 0,
                "internet": False,
                "hotspot_active": False,
                "hotspot_ssid": "",
                "hotspot_ip": "10.42.0.1",
            },
        }

    async def get_status(self) -> dict[str, Any]:
        return {
            "hostname": socket.gethostname(),
            "wifi_enabled": False,
            "wifi_state": "unavailable",
            "active_ssid": None,
            "active_profile": None,
            "ip": None,
            "ips": [],
            "gateway": None,
            "signal_pct": 0,
            "internet": False,
            "hotspot_active": False,
            "hotspot_ssid": "",
            "hotspot_password": "",
            "hotspot_ip": "10.42.0.1",
            "port": self._port,
            "cpu_temp_c": 0.0,
            "ram_used_mb": 0,
            "ram_total_mb": 0,
            "saved_profiles": [],
        }

    async def scan_wifi(self, rescan: bool = True) -> list[dict[str, Any]]:
        return []

    async def list_saved_profiles(self) -> list[dict[str, Any]]:
        return []

    async def connect_wifi(self, **kwargs: Any) -> dict[str, Any]:
        raise ApiError(502, "NET_ERROR", "NetworkManager module unavailable")

    async def set_hotspot(self, enable: bool, *, defer_sec: float = 0.0) -> dict[str, Any]:
        raise ApiError(502, "NET_ERROR", "NetworkManager module unavailable")


def _build_default_net_manager(config: HubConfig) -> Any:
    try:
        from rpi_hub.net import NetworkManager

        return NetworkManager(
            wifi_iface=config.network.wifi_iface,
            hotspot_con_name=config.network.hotspot_con_name,
            hotspot_ssid=config.network.hotspot_ssid,
            hotspot_password=config.network.hotspot_password,
            hotspot_ip=config.network.hotspot_ip,
            http_port=config.server.port,
            connectivity_check_url=config.network.connectivity_check_url,
        )
    except ImportError:
        logger.warning("rpi_hub.net not available; using degraded network stub.")
        return _FallbackNetworkManager(port=config.server.port)


def _build_default_ble_server(app: FastAPI, config: HubConfig) -> Any | None:
    if not config.ble.enabled:
        return None
    try:
        from rpi_hub.ble import BleApiBridge, BleGattServer

        bridge = BleApiBridge(app, auth_token=config.server.auth_token)
        return BleGattServer(
            bridge,
            local_name=config.ble.local_name,
            adapter=config.ble.adapter,
            enabled=config.ble.enabled,
        )
    except ImportError:
        logger.warning("rpi_hub.ble not available; BLE GATT transport disabled.")
        return None


async def _start_mdns(config: HubConfig) -> tuple[Any, Any] | None:
    if not config.server.mdns_enabled:
        return None
    try:
        from zeroconf import ServiceInfo
        from zeroconf.asyncio import AsyncZeroconf

        ip_str = "127.0.0.1"
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                ip_str = s.getsockname()[0]
        except OSError:
            pass

        host = config.server.mdns_hostname.strip().rstrip(".") or "rpi-hub"
        info = ServiceInfo(
            type_="_x4chub._tcp.local.",
            name=f"{host}._x4chub._tcp.local.",
            addresses=[socket.inet_aton(ip_str)],
            port=config.server.port,
            properties={b"service": SERVICE_NAME.encode("utf-8"), b"version": __version__.encode("utf-8")},
            server=f"{host}.local.",
        )
        aiozc = AsyncZeroconf()
        await aiozc.async_register_service(info)
        logger.info("mDNS registered: %s.local:%d (%s)", host, config.server.port, ip_str)
        return aiozc, info
    except Exception as exc:
        logger.warning("mDNS advertisement disabled (error: %s)", exc)
        return None


async def _stop_mdns(handle: tuple[Any, Any] | None) -> None:
    if handle is None:
        return
    aiozc, info = handle
    try:
        await aiozc.async_unregister_service(info)
        await aiozc.async_close()
    except Exception as exc:
        logger.debug("Error stopping mDNS: %s", exc)


def create_app(
    config: HubConfig | None = None,
    *,
    net_manager: Any = None,
    tg_service: TelegramService | None = None,
    cf_service: CodeforcesEduService | None = None,
    sites_service: SitesService | None = None,
    files_service: FilesService | None = None,
    ble_server: Any = None,
    enable_background_transports: bool = True,
) -> FastAPI:
    cfg = config or HubConfig()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        mdns_handle = None
        ble_srv = app.state.ble_server

        await app.state.tg_service.start()

        if enable_background_transports:
            if ble_srv is None:
                ble_srv = _build_default_ble_server(app, cfg)
                app.state.ble_server = ble_srv
            if ble_srv is not None:
                try:
                    started = await ble_srv.start()
                    if started:
                        logger.info("BLE GATT server started as '%s'", cfg.ble.local_name)
                    else:
                        logger.warning("BLE GATT server inactive (BlueZ/D-Bus unavailable).")
                except Exception as exc:
                    logger.warning("BLE GATT server failed to start: %s", exc)
            mdns_handle = await _start_mdns(cfg)

        try:
            yield
        finally:
            await _stop_mdns(mdns_handle)
            if ble_srv is not None:
                try:
                    await ble_srv.stop()
                except Exception as exc:
                    logger.warning("Error stopping BLE server: %s", exc)
            await app.state.tg_service.stop()

    app = FastAPI(
        title="Xteink X4C RPi Hub",
        version=__version__,
        lifespan=lifespan,
    )

    app.state.config = cfg
    app.state.net_manager = net_manager if net_manager is not None else _build_default_net_manager(cfg)
    app.state.tg_service = tg_service if tg_service is not None else TelegramService(cfg.telegram)
    app.state.cf_service = cf_service if cf_service is not None else CodeforcesEduService(cfg.codeforces)
    app.state.sites_service = sites_service if sites_service is not None else SitesService(cfg.sites)
    app.state.files_service = files_service if files_service is not None else FilesService(cfg.files)
    app.state.ble_server = ble_server

    @app.exception_handler(ApiError)
    async def handle_api_error(_request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_body())

    @app.exception_handler(HTTPException)
    async def handle_http_exception(_request: Request, exc: HTTPException) -> JSONResponse:
        return map_http_exception(exc)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
        details = "; ".join(
            f"{'.'.join(str(x) for x in err.get('loc', []))}: {err.get('msg', '')}"
            for err in exc.errors()[:3]
        )
        return error_response(400, "BAD_REQUEST", details or "Некорректные параметры запроса")

    @app.exception_handler(Exception)
    async def handle_unexpected_error(_request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled server error: %s", exc)
        return error_response(500, "INTERNAL_ERROR", "Внутренняя ошибка сервера")

    app.include_router(routes_system.router)
    app.include_router(routes_net.router)
    app.include_router(routes_tg.router)
    app.include_router(routes_cf.router)
    app.include_router(routes_sites.router)
    app.include_router(routes_files.router)

    return app


def cli(argv: list[str] | None = None) -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="Xteink X4C Raspberry Pi Hub daemon")
    parser.add_argument("--config", "-c", default=None, help="Path to config.yaml")
    parser.add_argument("--host", default=None, help="Override bind host")
    parser.add_argument("--port", type=int, default=None, help="Override bind port")
    parser.add_argument("--log-level", default="info", help="Logging level (debug/info/warning)")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    cfg = load_config(args.config)
    if args.host:
        cfg.server.host = args.host
    if args.port:
        cfg.server.port = args.port

    app = create_app(cfg, enable_background_transports=True)
    uvicorn.run(app, host=cfg.server.host, port=cfg.server.port, log_level=args.log_level)


if __name__ == "__main__":
    cli()
