"""Shared pytest fixtures for Xteink X4C RPi Hub tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from rpi_hub.api.deps import ApiError
from rpi_hub.config import (
    BleConfig,
    FileRootConfig,
    FilesConfig,
    HubConfig,
    ServerConfig,
    SitePreset,
    SitesConfig,
    TelegramConfig,
)
from rpi_hub.main import create_app
from rpi_hub.services.files_service import FilesService
from rpi_hub.services.sites_service import SitesService
from rpi_hub.services.telegram_service import TelegramService

TEST_TOKEN = "test-secret-x4c"


class FakeNetManager:
    """In-memory mock matching rpi_hub.net.NetworkManager seam contract."""

    def __init__(self) -> None:
        self.hotspot_active = False
        self.active_ssid: str | None = "HomeWiFi"
        self.wifi_state = "connected"
        self.last_connect_args: dict[str, Any] | None = None
        self.last_hotspot_args: dict[str, Any] | None = None
        self.fail_next_error: Exception | None = None

    async def get_system_summary(self) -> dict[str, Any]:
        return {
            "hostname": "rpi-test",
            "uptime_sec": 3600,
            "cpu_temp_c": 46.2,
            "mem_used_pct": 25,
            "net": {
                "wifi_state": "hotspot" if self.hotspot_active else self.wifi_state,
                "ssid": self.active_ssid,
                "ip": "10.42.0.1" if self.hotspot_active else "192.168.1.42",
                "signal_pct": 82,
                "internet": not self.hotspot_active,
                "hotspot_active": self.hotspot_active,
                "hotspot_ssid": "X4C-RPi-Hotspot",
                "hotspot_ip": "10.42.0.1",
            },
        }

    async def get_status(self) -> dict[str, Any]:
        return {
            "hostname": "rpi-test",
            "wifi_enabled": True,
            "wifi_state": "hotspot" if self.hotspot_active else self.wifi_state,
            "active_ssid": self.active_ssid,
            "active_profile": self.active_ssid,
            "ip": "10.42.0.1" if self.hotspot_active else "192.168.1.42",
            "ips": ["10.42.0.1" if self.hotspot_active else "192.168.1.42"],
            "gateway": "192.168.1.1",
            "signal_pct": 82,
            "internet": not self.hotspot_active,
            "hotspot_active": self.hotspot_active,
            "hotspot_ssid": "X4C-RPi-Hotspot",
            "hotspot_password": "xteink1234",
            "hotspot_ip": "10.42.0.1",
            "port": 8765,
            "cpu_temp_c": 46.2,
            "ram_used_mb": 1400,
            "ram_total_mb": 7800,
            "saved_profiles": [
                {"name": "HomeWiFi", "ssid": "HomeWiFi", "autoconnect": True, "active": True}
            ],
        }

    async def scan_wifi(self, rescan: bool = True) -> list[dict[str, Any]]:
        return [
            {
                "ssid": "HomeWiFi",
                "signal_pct": 88,
                "security": "WPA2",
                "in_use": True,
                "saved": True,
            }
        ]

    async def list_saved_profiles(self) -> list[dict[str, Any]]:
        return [
            {"name": "HomeWiFi", "ssid": "HomeWiFi", "autoconnect": True, "active": True}
        ]

    async def connect_wifi(
        self,
        *,
        profile: str | None = None,
        ssid: str | None = None,
        password: str | None = None,
        save: bool = True,
        defer_sec: float = 0.0,
    ) -> dict[str, Any]:
        if self.fail_next_error:
            err = self.fail_next_error
            self.fail_next_error = None
            raise err
        self.last_connect_args = {
            "profile": profile,
            "ssid": ssid,
            "password": password,
            "save": save,
            "defer_sec": defer_sec,
        }
        target = profile or ssid or ""
        switching = defer_sec > 0
        if not switching:
            self.active_ssid = target
            self.hotspot_active = False
        return {
            "ok": True,
            "switching": switching,
            "wifi_state": "connecting" if switching else "connected",
            "active_ssid": target,
            "ip": "192.168.1.50",
            "internet": True,
            "message": f"Подключение к {target}",
        }

    async def set_hotspot(self, enable: bool, *, defer_sec: float = 0.0) -> dict[str, Any]:
        self.last_hotspot_args = {"enable": enable, "defer_sec": defer_sec}
        switching = defer_sec > 0
        if not switching:
            self.hotspot_active = enable
        return {
            "ok": True,
            "switching": switching,
            "hotspot_active": enable,
            "ssid": "X4C-RPi-Hotspot",
            "password": "xteink1234",
            "ip": "10.42.0.1",
            "port": 8765,
            "message": "Точка доступа обновлена",
        }


@pytest.fixture()
def books_dir(tmp_path: Path) -> Path:
    d = tmp_path / "books"
    d.mkdir()
    return d


@pytest.fixture()
def test_config(books_dir: Path) -> HubConfig:
    return HubConfig(
        server=ServerConfig(
            host="127.0.0.1",
            port=8765,
            auth_token=TEST_TOKEN,
            mdns_enabled=False,
        ),
        ble=BleConfig(enabled=False, max_download_bytes=64 * 1024),
        telegram=TelegramConfig(
            enabled=True,
            api_id=0,
            api_hash="",
            quick_replies=["Ок, понял!", "Скоро буду.", "Спасибо!"],
        ),
        sites=SitesConfig(
            cache_ttl_sec=600,
            presets=[
                SitePreset(
                    id="demo",
                    name="Демо новости",
                    kind="rss",
                    url="https://example.test/rss.xml",
                )
            ],
        ),
        files=FilesConfig(
            show_hidden=False,
            roots=[FileRootConfig(id="books", name="Книги на RPi", path=str(books_dir))],
        ),
    )


@pytest.fixture()
def fake_net() -> FakeNetManager:
    return FakeNetManager()


@pytest.fixture()
def app_and_client(test_config: HubConfig, fake_net: FakeNetManager):
    app = create_app(
        test_config,
        net_manager=fake_net,
        tg_service=TelegramService(test_config.telegram),
        sites_service=SitesService(test_config.sites),
        files_service=FilesService(test_config.files),
        enable_background_transports=False,
    )
    with TestClient(app) as client:
        yield app, client


@pytest.fixture()
def auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_TOKEN}"}
