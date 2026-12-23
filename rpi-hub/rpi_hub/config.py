"""Typed YAML configuration loader for Xteink X4C RPi Hub."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field


DEFAULT_QUICK_REPLIES = [
    "Ок, понял!",
    "Скоро буду.",
    "Сейчас читаю, отвечу чуть позже.",
    "Спасибо!",
    "Да",
    "Нет",
    "Перезвоню позже.",
]


class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = Field(default=8765, ge=1, le=65535)
    auth_token: str = ""
    mdns_enabled: bool = True
    mdns_hostname: str = "rpi-hub"
    cache_dir: str = "~/.cache/x4c-rpi-hub"

    @property
    def resolved_cache_dir(self) -> Path:
        return Path(self.cache_dir).expanduser()


class BleConfig(BaseModel):
    enabled: bool = True
    adapter: str = "hci0"
    local_name: str = "X4C-RPi-Hub"
    max_download_bytes: int = Field(default=524288, ge=4096)


class NetworkConfig(BaseModel):
    wifi_iface: str = "wlan0"
    hotspot_con_name: str = "x4c-hotspot"
    hotspot_ssid: str = "X4C-RPi-Hotspot"
    hotspot_password: str = "xteink1234"
    hotspot_ip: str = "10.42.0.1"
    connectivity_check_url: str = "http://connectivitycheck.gstatic.com/generate_204"


class TelegramConfig(BaseModel):
    enabled: bool = True
    api_id: int = 0
    api_hash: str = ""
    session_path: str = "~/.local/share/x4c-rpi-hub/telegram"
    quick_replies: list[str] = Field(default_factory=lambda: list(DEFAULT_QUICK_REPLIES))

    @property
    def resolved_session_path(self) -> Path:
        return Path(self.session_path).expanduser()

    @property
    def is_configured(self) -> bool:
        return bool(self.enabled and self.api_id > 0 and self.api_hash.strip())


class SitePreset(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    kind: Literal["rss", "html"] = "rss"
    url: str = Field(min_length=1)


class SitesConfig(BaseModel):
    cache_ttl_sec: int = Field(default=600, ge=0)
    presets: list[SitePreset] = Field(default_factory=list)


class FileRootConfig(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=128)
    path: str = Field(min_length=1)

    @property
    def resolved_path(self) -> Path:
        return Path(self.path).expanduser()


class FilesConfig(BaseModel):
    show_hidden: bool = False
    roots: list[FileRootConfig] = Field(default_factory=list)


class CodeforcesConfig(BaseModel):
    enabled: bool = True
    base_url: str = "https://codeforces.com"
    handle: str = ""
    cookies: dict[str, str] = Field(default_factory=dict)
    session_path: str = "~/.local/share/x4c-rpi-hub/cf_session.json"
    local_edu_dir: str = ""
    math_mode: Literal["unicode", "ascii"] = "unicode"
    timeout_sec: float = Field(default=15.0, ge=2.0, le=60.0)
    locale: str = "ru"

    @property
    def resolved_session_path(self) -> Path:
        return Path(self.session_path).expanduser()

    @property
    def resolved_local_edu_dir(self) -> Path | None:
        raw = (self.local_edu_dir or "").strip()
        return Path(raw).expanduser() if raw else None


class HubConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    ble: BleConfig = Field(default_factory=BleConfig)
    network: NetworkConfig = Field(default_factory=NetworkConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    codeforces: CodeforcesConfig = Field(default_factory=CodeforcesConfig)
    sites: SitesConfig = Field(default_factory=SitesConfig)
    files: FilesConfig = Field(default_factory=FilesConfig)


def find_default_config_path() -> Path | None:
    env_path = os.environ.get("RPI_HUB_CONFIG")
    if env_path:
        p = Path(env_path).expanduser()
        if p.exists():
            return p
    for candidate in (
        Path("config.yaml"),
        Path("~/.config/x4c-rpi-hub/config.yaml").expanduser(),
        Path("/etc/x4c-rpi-hub/config.yaml"),
    ):
        if candidate.exists():
            return candidate
    return None


def load_config(path: str | Path | None = None) -> HubConfig:
    cfg_path: Path | None = Path(path).expanduser() if path else find_default_config_path()
    if cfg_path is None:
        return HubConfig()
    if not cfg_path.exists():
        raise FileNotFoundError(f"Config file not found: {cfg_path}")
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    if raw is None:
        return HubConfig()
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid YAML root in {cfg_path}: expected mapping")
    return HubConfig.model_validate(raw)
