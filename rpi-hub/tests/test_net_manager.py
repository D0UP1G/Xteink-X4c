"""Tests for NetworkManager (mocked nmcli, injection safety, redaction, hotspot)."""

from __future__ import annotations

import asyncio
import logging

import pytest

from rpi_hub.net import NetCommandError, NetworkManager, redact_command, split_nmcli_terse_line


class FakeNmcliRunner:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.hotspot_active = False
        self.active_profile = "HomeWiFi"
        self.active_ssid = "HomeWiFi"
        self.ip = "192.168.1.42/24"
        self.gateway = "192.168.1.1"
        self.saved_profiles: dict[str, str] = {
            "HomeWiFi": "HomeWiFi",
            "Phone:Hotspot": "iPhone:DPG",
        }
        self.fail_on: tuple[str, ...] | None = None

    async def __call__(self, cmd: list[str], timeout: float) -> tuple[int, str, str]:
        assert cmd[0] == "nmcli"
        self.calls.append(list(cmd))

        if self.fail_on and all(tok in cmd for tok in self.fail_on):
            return (10, "", "Error: Connection activation failed: secrets were required")

        args = cmd[1:]
        if args == ["radio", "wifi"]:
            return (0, "enabled\n", "")

        if "device" in args and "show" in args:
            conn = "x4c-hotspot" if self.hotspot_active else self.active_profile
            ip = "10.42.0.1/24" if self.hotspot_active else self.ip
            gw = "--" if self.hotspot_active else self.gateway
            out = "\n".join(
                [
                    "GENERAL.STATE:100 (connected)",
                    f"GENERAL.CONNECTION:{conn}",
                    f"IP4.ADDRESS[1]:{ip}",
                    f"IP4.GATEWAY:{gw}",
                ]
            )
            return (0, out + "\n", "")

        if "wifi" in args and "list" in args:
            if "SECURITY" in ",".join(args):
                # Multiple BSSIDs for HomeWiFi (should dedupe keeping max signal 86) + escaped colon SSID
                out = "\n".join(
                    [
                        "*:HomeWiFi:72:WPA2",
                        " :HomeWiFi:86:WPA2",
                        " :Cafe_Guest:61:",
                        r" :Phone\:Hotspot:54:WPA2 WPA3",
                        " ::90:WPA2",  # hidden empty SSID must be skipped
                    ]
                )
                return (0, out + "\n", "")
            return (0, f"*:{self.active_ssid}:84\n", "")

        if args[-2:] == ["connection", "show"]:
            lines = []
            for name in self.saved_profiles:
                active = "yes" if (not self.hotspot_active and name == self.active_profile) else "no"
                lines.append(f"{name.replace(':', r'\:')}:802-11-wireless:yes:{active}")
            lines.append("x4c-hotspot:802-11-wireless:no:" + ("yes" if self.hotspot_active else "no"))
            lines.append("Wired connection 1:802-3-ethernet:yes:no")
            return (0, "\n".join(lines) + "\n", "")

        if "-g" in args and "802-11-wireless.ssid" in args:
            con_name = args[-1]
            if con_name in self.saved_profiles:
                return (0, self.saved_profiles[con_name] + "\n", "")
            return (10, "", "not found")

        if args[:3] == ["connection", "show", "id"]:
            con_name = args[3]
            if con_name == "x4c-hotspot" or con_name in self.saved_profiles:
                return (0, "ok\n", "")
            return (10, "", "unknown connection")

        if args[:3] == ["connection", "add", "type"]:
            con_idx = args.index("con-name") + 1
            con_name = args[con_idx]
            if "802-11-wireless.ssid" in args:
                ssid_val = args[args.index("802-11-wireless.ssid") + 1]
                if con_name != "x4c-hotspot":
                    self.saved_profiles[con_name] = ssid_val
            return (0, "Connection successfully added\n", "")

        if args[:3] == ["connection", "modify", "id"]:
            return (0, "", "")

        if args[:3] == ["connection", "delete", "id"]:
            self.saved_profiles.pop(args[3], None)
            return (0, "", "")

        if args[:3] == ["connection", "up", "id"]:
            target = args[3]
            if target == "x4c-hotspot":
                self.hotspot_active = True
            else:
                self.hotspot_active = False
                self.active_profile = target
                self.active_ssid = self.saved_profiles.get(target, target)
                self.ip = "172.20.10.4/24"
            return (0, "Connection successfully activated\n", "")

        if args[:3] == ["connection", "down", "id"]:
            if args[3] == "x4c-hotspot":
                self.hotspot_active = False
            return (0, "", "")

        raise AssertionError(f"Unexpected nmcli command: {cmd}")


def test_split_nmcli_terse_line_escapes() -> None:
    assert split_nmcli_terse_line(r"*:My\:Home\\WiFi:82:WPA2") == ["*", r"My:Home\WiFi", "82", "WPA2"]
    assert split_nmcli_terse_line(" :OpenNet:50:") == [" ", "OpenNet", "50", ""]


def test_redact_command() -> None:
    cmd = [
        "nmcli",
        "connection",
        "add",
        "wifi-sec.key-mgmt",
        "wpa-psk",
        "wifi-sec.psk",
        "TopSecret123",
        "password",
        "AnotherSecret",
    ]
    red = redact_command(cmd)
    assert "TopSecret123" not in red
    assert "AnotherSecret" not in red
    assert red.count("***") == 2


@pytest.mark.asyncio
async def test_get_status_and_system_summary() -> None:
    runner = FakeNmcliRunner()

    async def internet_ok() -> bool:
        return True

    nm = NetworkManager(runner=runner, internet_checker=internet_ok, http_port=8765)
    st = await nm.get_status()
    assert st["wifi_enabled"] is True
    assert st["wifi_state"] == "connected"
    assert st["active_ssid"] == "HomeWiFi"
    assert st["ip"] == "192.168.1.42"
    assert st["gateway"] == "192.168.1.1"
    assert st["signal_pct"] == 84
    assert st["internet"] is True
    assert st["hotspot_active"] is False
    assert st["port"] == 8765
    assert [p["name"] for p in st["saved_profiles"]] == ["HomeWiFi", "Phone:Hotspot"]
    assert st["saved_profiles"][1]["ssid"] == "iPhone:DPG"

    summary = await nm.get_system_summary()
    assert summary["net"]["wifi_state"] == "connected"
    assert summary["net"]["ssid"] == "HomeWiFi"
    assert summary["net"]["ip"] == "192.168.1.42"
    assert summary["net"]["internet"] is True
    assert isinstance(summary["uptime_sec"], int)
    assert isinstance(summary["cpu_temp_c"], float)
    assert 0 <= summary["mem_used_pct"] <= 100


@pytest.mark.asyncio
async def test_scan_wifi_dedupes_sorts_and_marks_saved() -> None:
    runner = FakeNmcliRunner()
    nm = NetworkManager(runner=runner)
    items = await nm.scan_wifi(rescan=True)
    assert len(items) == 3  # hidden empty SSID skipped, HomeWiFi deduped
    assert items[0]["ssid"] == "HomeWiFi"
    assert items[0]["signal_pct"] == 86
    assert items[0]["in_use"] is True
    assert items[0]["saved"] is True
    assert items[1]["ssid"] == "Cafe_Guest"
    assert items[1]["security"] == "OPEN"
    assert items[1]["saved"] is False
    assert items[2]["ssid"] == "Phone:Hotspot"


@pytest.mark.asyncio
async def test_connect_credentials_blocks_injection_and_redacts_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    runner = FakeNmcliRunner()

    async def internet_ok() -> bool:
        return True

    nm = NetworkManager(runner=runner, internet_checker=internet_ok)

    # SSID starting with '-' + shell metacharacters MUST be passed as a single argv element after `--`
    weird_ssid = "-weird;rm -rf /"
    secret = "SuperSecretPW99"
    res = await nm.connect_wifi(ssid=weird_ssid, password=secret, save=True, defer_sec=0.0)
    assert res["switching"] is False
    assert res["active_ssid"] == weird_ssid
    assert res["ip"] == "172.20.10.4"
    assert res["internet"] is True

    # Ensure password never appeared in logs
    assert secret not in caplog.text
    assert "***" in caplog.text

    # Ensure `--` separated explicit properties from flags
    add_calls = [c for c in runner.calls if "add" in c]
    assert len(add_calls) == 1
    assert "--" in add_calls[0]
    assert "802-11-wireless.ssid" in add_calls[0]
    assert weird_ssid in add_calls[0]

    # Validation rejects empty, control chars, short WPA password
    with pytest.raises(NetCommandError) as exc:
        await nm.connect_wifi(profile=None, ssid=None)
    assert exc.value.code == "BAD_REQUEST"

    with pytest.raises(NetCommandError) as exc:
        await nm.connect_wifi(ssid="Bad\nSSID", password="validpassword")
    assert exc.value.code == "BAD_REQUEST"

    with pytest.raises(NetCommandError) as exc:
        await nm.connect_wifi(ssid="ValidSSID", password="123")
    assert exc.value.code == "BAD_REQUEST"

    with pytest.raises(NetCommandError) as exc:
        await nm.connect_wifi(ssid="A" * 65, password="validpassword")
    assert exc.value.code == "BAD_REQUEST"


@pytest.mark.asyncio
async def test_connect_deferred_and_hotspot_toggle() -> None:
    runner = FakeNmcliRunner()
    nm = NetworkManager(runner=runner)

    # Deferred hotspot enable (simulates HTTP call)
    res_def = await nm.set_hotspot(True, defer_sec=0.05)
    assert res_def["switching"] is True
    assert res_def["hotspot_active"] is True
    assert runner.hotspot_active is False  # not yet switched
    await asyncio.sleep(0.12)
    assert runner.hotspot_active is True

    # Connecting Wi-Fi synchronously over BLE brings hotspot down first
    res_sta = await nm.connect_wifi(profile="HomeWiFi", defer_sec=0.0)
    assert res_sta["switching"] is False
    assert runner.hotspot_active is False
    down_calls = [c for c in runner.calls if c[1:4] == ["connection", "down", "id"]]
    assert len(down_calls) == 1

    # Synchronous hotspot disable
    res_off = await nm.set_hotspot(False, defer_sec=0.0)
    assert res_off["switching"] is False
    assert res_off["hotspot_active"] is False


@pytest.mark.asyncio
async def test_missing_nmcli_degrades_gracefully() -> None:
    async def missing_runner(cmd: list[str], timeout: float) -> tuple[int, str, str]:
        raise NetCommandError("nmcli unavailable on this host", code="NET_ERROR")

    nm = NetworkManager(runner=missing_runner)
    st = await nm.get_status()
    assert st["wifi_state"] == "unavailable"
    assert st["wifi_enabled"] is False
    assert st["saved_profiles"] == []

    with pytest.raises(NetCommandError):
        await nm.scan_wifi()

    with pytest.raises(NetCommandError):
        await nm.connect_wifi(profile="HomeWiFi")
