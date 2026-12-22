"""Safe asynchronous NetworkManager (`nmcli`) wrapper & RPi telemetry.

Security rules:
- Always uses `asyncio.create_subprocess_exec("nmcli", *args, ...)` — never `shell=True`.
- Validates SSID, password, and profile names strictly (blocks NUL/control chars, flag injection).
- Redacts passwords/PSKs in all log messages.
- Degrades gracefully when `nmcli` is absent on dev/CI machines.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import socket
from typing import Any, Awaitable, Callable

import httpx

logger = logging.getLogger(__name__)

CommandRunner = Callable[[list[str], float], Awaitable[tuple[int, str, str]]]
InternetChecker = Callable[[], Awaitable[bool]]

_SECRET_FLAGS = {"password", "wifi-sec.psk", "802-11-wireless-security.psk"}
_MAX_SCAN_RESULTS = 25
_TEMP_PROFILE_NAME = "x4c-temp-wifi"


class NetCommandError(Exception):
    """Error raised when network validation or an nmcli command fails."""

    def __init__(self, message: str, code: str = "NET_ERROR") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def redact_command(cmd: list[str]) -> list[str]:
    """Return a copy of `cmd` with Wi-Fi passwords/PSKs redacted for safe logging."""
    redacted: list[str] = []
    hide_next = False
    for part in cmd:
        if hide_next:
            redacted.append("***")
            hide_next = False
            continue
        redacted.append(part)
        if part in _SECRET_FLAGS:
            hide_next = True
    return redacted


def split_nmcli_terse_line(line: str) -> list[str]:
    """Split a single `nmcli --terse --escape yes` colon-delimited line accurately."""
    fields: list[str] = []
    current: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == "\\" and i + 1 < n:
            current.append(line[i + 1])
            i += 2
            continue
        if ch == ":":
            fields.append("".join(current))
            current.clear()
            i += 1
            continue
        current.append(ch)
        i += 1
    fields.append("".join(current))
    return fields


def _has_control_chars(value: str) -> bool:
    return any((ord(ch) < 0x20 or ord(ch) == 0x7F) for ch in value)


def _validate_ssid(ssid: str | None) -> str:
    if not isinstance(ssid, str) or not ssid:
        raise NetCommandError("SSID must be a non-empty string", code="BAD_REQUEST")
    if _has_control_chars(ssid):
        raise NetCommandError("SSID contains forbidden control characters", code="BAD_REQUEST")
    raw_len = len(ssid.encode("utf-8"))
    if raw_len < 1 or raw_len > 64:
        raise NetCommandError("SSID must be 1..64 UTF-8 bytes", code="BAD_REQUEST")
    return ssid


def _validate_password(password: str | None) -> str:
    if password is None or password == "":
        return ""
    if not isinstance(password, str):
        raise NetCommandError("Password must be a string", code="BAD_REQUEST")
    if _has_control_chars(password):
        raise NetCommandError("Password contains forbidden control characters", code="BAD_REQUEST")
    raw_len = len(password.encode("utf-8"))
    if raw_len < 8 or raw_len > 64:
        raise NetCommandError("WPA password must be empty or 8..64 UTF-8 bytes", code="BAD_REQUEST")
    return password


def _validate_profile(profile: str | None) -> str:
    if not isinstance(profile, str) or not profile:
        raise NetCommandError("Profile name must be a non-empty string", code="BAD_REQUEST")
    if _has_control_chars(profile):
        raise NetCommandError("Profile name contains forbidden control characters", code="BAD_REQUEST")
    if len(profile.encode("utf-8")) > 128:
        raise NetCommandError("Profile name too long", code="BAD_REQUEST")
    return profile


def _read_cpu_temp_c() -> float:
    try:
        raw = Path("/sys/class/thermal/thermal_zone0/temp").read_text(encoding="ascii").strip()
        return round(int(raw) / 1000.0, 1)
    except (OSError, ValueError):
        return 0.0


def _read_uptime_sec() -> int:
    try:
        raw = Path("/proc/uptime").read_text(encoding="ascii").split()[0]
        return max(0, int(float(raw)))
    except (OSError, ValueError, IndexError):
        return 0


def _read_mem_info() -> tuple[int, int, int]:
    """Return (ram_used_mb, ram_total_mb, mem_used_pct)."""
    try:
        values_kb: dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0].endswith(":"):
                key = parts[0][:-1]
                try:
                    values_kb[key] = int(parts[1])
                except ValueError:
                    continue
        total_kb = values_kb.get("MemTotal", 0)
        if total_kb <= 0:
            return (0, 0, 0)
        avail_kb = values_kb.get("MemAvailable")
        if avail_kb is None:
            avail_kb = (
                values_kb.get("MemFree", 0)
                + values_kb.get("Buffers", 0)
                + values_kb.get("Cached", 0)
            )
        used_kb = max(0, total_kb - max(0, avail_kb))
        total_mb = total_kb // 1024
        used_mb = used_kb // 1024
        pct = min(100, max(0, round(used_kb * 100 / total_kb)))
        return (used_mb, total_mb, pct)
    except OSError:
        return (0, 0, 0)


async def _default_exec_runner(cmd: list[str], timeout: float) -> tuple[int, str, str]:
    """Run command via create_subprocess_exec without invoking a shell."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise NetCommandError(f"{cmd[0]} unavailable on this host", code="NET_ERROR") from exc
    except OSError as exc:
        raise NetCommandError(f"Failed to execute {cmd[0]}: {exc}", code="NET_ERROR") from exc

    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        try:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass
        raise NetCommandError(f"{cmd[0]} timed out after {timeout:.1f}s", code="NET_ERROR") from exc

    return (
        int(proc.returncode or 0),
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


class NetworkManager:
    """Async wrapper over NetworkManager `nmcli` and Linux system telemetry."""

    def __init__(
        self,
        *,
        wifi_iface: str = "wlan0",
        hotspot_con_name: str = "x4c-hotspot",
        hotspot_ssid: str = "X4C-RPi-Hotspot",
        hotspot_password: str = "xteink1234",
        hotspot_ip: str = "10.42.0.1",
        http_port: int = 8765,
        connectivity_check_url: str = "http://connectivitycheck.gstatic.com/generate_204",
        runner: CommandRunner | None = None,
        internet_checker: InternetChecker | None = None,
    ) -> None:
        self.wifi_iface = wifi_iface
        self.hotspot_con_name = hotspot_con_name
        self.hotspot_ssid = hotspot_ssid
        self.hotspot_password = hotspot_password
        self.hotspot_ip = hotspot_ip
        self.http_port = int(http_port)
        self.connectivity_check_url = connectivity_check_url
        self._runner: CommandRunner = runner if runner is not None else _default_exec_runner
        self._internet_checker = internet_checker
        self._switch_lock = asyncio.Lock()
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    async def _run_nmcli(
        self,
        *args: str,
        timeout: float = 15.0,
        check: bool = True,
    ) -> tuple[int, str, str]:
        cmd = ["nmcli", *args]
        logger.debug("exec: %s", redact_command(cmd))
        rc, stdout, stderr = await self._runner(cmd, timeout)
        if check and rc != 0:
            err_text = (stderr.strip() or stdout.strip() or f"exit code {rc}")
            # Never echo secrets if nmcli happened to repeat a bad argument
            if self.hotspot_password and self.hotspot_password in err_text:
                err_text = err_text.replace(self.hotspot_password, "***")
            raise NetCommandError(f"nmcli failed: {err_text}", code="NET_ERROR")
        return rc, stdout, stderr

    async def _check_internet(self) -> bool:
        if self._internet_checker is not None:
            try:
                return bool(await self._internet_checker())
            except Exception:
                return False
        if not self.connectivity_check_url:
            return False
        try:
            async with httpx.AsyncClient(timeout=2.5, follow_redirects=False) as client:
                resp = await client.get(self.connectivity_check_url)
                return 200 <= resp.status_code < 400
        except Exception:
            return False

    async def _get_wifi_enabled(self) -> bool:
        rc, stdout, _ = await self._run_nmcli("radio", "wifi", timeout=5.0, check=False)
        if rc != 0:
            return False
        return stdout.strip().lower() == "enabled"

    async def _get_device_details(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "state": "unavailable",
            "connection": None,
            "ips": [],
            "gateway": None,
        }
        rc, stdout, _ = await self._run_nmcli(
            "--terse",
            "--escape",
            "yes",
            "-f",
            "GENERAL.STATE,GENERAL.CONNECTION,IP4.ADDRESS,IP4.GATEWAY",
            "device",
            "show",
            self.wifi_iface,
            timeout=5.0,
            check=False,
        )
        if rc != 0:
            return info

        for raw_line in stdout.splitlines():
            if not raw_line:
                continue
            parts = split_nmcli_terse_line(raw_line)
            if len(parts) < 2:
                continue
            key = parts[0].strip()
            value = ":".join(parts[1:]).strip()
            if key == "GENERAL.STATE":
                low = value.lower()
                if "connected" in low and "disconnected" not in low:
                    info["state"] = "connected"
                elif "connecting" in low:
                    info["state"] = "connecting"
                elif "disconnected" in low or "unavailable" in low:
                    info["state"] = "disconnected" if "disconnected" in low else "unavailable"
            elif key == "GENERAL.CONNECTION":
                if value and value != "--":
                    info["connection"] = value
            elif key.startswith("IP4.ADDRESS"):
                if value and value != "--":
                    ip = value.split("/", 1)[0].strip()
                    if ip and ip not in info["ips"]:
                        info["ips"].append(ip)
            elif key == "IP4.GATEWAY":
                if value and value != "--":
                    info["gateway"] = value
        return info

    async def _get_active_ap(self) -> tuple[str | None, int]:
        rc, stdout, _ = await self._run_nmcli(
            "--terse",
            "--escape",
            "yes",
            "-f",
            "IN-USE,SSID,SIGNAL",
            "device",
            "wifi",
            "list",
            "ifname",
            self.wifi_iface,
            "--rescan",
            "no",
            timeout=5.0,
            check=False,
        )
        if rc != 0:
            return (None, 0)
        for raw_line in stdout.splitlines():
            parts = split_nmcli_terse_line(raw_line)
            if len(parts) >= 3 and parts[0].strip() == "*":
                ssid = parts[1]
                try:
                    sig = max(0, min(100, int(parts[2])))
                except ValueError:
                    sig = 0
                return (ssid or None, sig)
        return (None, 0)

    async def _get_profile_ssid(self, con_name: str) -> str:
        rc, stdout, _ = await self._run_nmcli(
            "--terse",
            "--escape",
            "yes",
            "-g",
            "802-11-wireless.ssid",
            "connection",
            "show",
            "id",
            con_name,
            timeout=5.0,
            check=False,
        )
        if rc == 0:
            val = stdout.strip()
            if val:
                return val
        return con_name

    async def list_saved_profiles(self) -> list[dict[str, Any]]:
        """List saved NetworkManager Wi-Fi profiles (excluding internal hotspot)."""
        try:
            rc, stdout, _ = await self._run_nmcli(
                "--terse",
                "--escape",
                "yes",
                "-f",
                "NAME,TYPE,AUTOCONNECT,ACTIVE",
                "connection",
                "show",
                timeout=5.0,
                check=False,
            )
        except NetCommandError:
            return []
        if rc != 0:
            return []

        profiles: list[dict[str, Any]] = []
        for raw_line in stdout.splitlines():
            if not raw_line:
                continue
            parts = split_nmcli_terse_line(raw_line)
            if len(parts) < 4:
                continue
            name, con_type, autoconnect_raw, active_raw = parts[0], parts[1], parts[2], parts[3]
            if con_type != "802-11-wireless":
                continue
            if name == self.hotspot_con_name or name == _TEMP_PROFILE_NAME:
                continue
            ssid = await self._get_profile_ssid(name)
            profiles.append(
                {
                    "name": name,
                    "ssid": ssid,
                    "autoconnect": autoconnect_raw.strip().lower() == "yes",
                    "active": active_raw.strip().lower() == "yes",
                }
            )
        return profiles

    async def get_status(self) -> dict[str, Any]:
        """Return full network + system telemetry matching GET /api/v1/net/status."""
        hostname = socket.gethostname()
        cpu_temp_c = _read_cpu_temp_c()
        ram_used_mb, ram_total_mb, _ = _read_mem_info()

        try:
            wifi_enabled = await self._get_wifi_enabled()
            dev = await self._get_device_details()
            saved_profiles = await self.list_saved_profiles()
            active_ap_ssid, signal_pct = await self._get_active_ap()
        except NetCommandError as exc:
            logger.warning("nmcli unavailable while collecting status: %s", exc.message)
            return {
                "hostname": hostname,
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
                "hotspot_ssid": self.hotspot_ssid,
                "hotspot_password": self.hotspot_password,
                "hotspot_ip": self.hotspot_ip,
                "port": self.http_port,
                "cpu_temp_c": cpu_temp_c,
                "ram_used_mb": ram_used_mb,
                "ram_total_mb": ram_total_mb,
                "saved_profiles": [],
            }

        active_profile = dev["connection"]
        hotspot_active = active_profile == self.hotspot_con_name and dev["state"] == "connected"
        ips: list[str] = list(dev["ips"])
        ip = ips[0] if ips else (self.hotspot_ip if hotspot_active else None)

        if hotspot_active:
            wifi_state = "hotspot"
            active_ssid: str | None = self.hotspot_ssid
            signal_pct = 0
            internet = False
        elif dev["state"] == "connected":
            wifi_state = "connected"
            active_ssid = active_ap_ssid or active_profile
            internet = await self._check_internet()
        elif dev["state"] == "connecting":
            wifi_state = "connecting"
            active_ssid = active_ap_ssid or active_profile
            internet = False
        elif dev["state"] == "unavailable":
            wifi_state = "unavailable"
            active_ssid = None
            internet = False
        else:
            wifi_state = "disconnected"
            active_ssid = None
            internet = False

        return {
            "hostname": hostname,
            "wifi_enabled": wifi_enabled,
            "wifi_state": wifi_state,
            "active_ssid": active_ssid,
            "active_profile": active_profile,
            "ip": ip,
            "ips": ips,
            "gateway": dev["gateway"],
            "signal_pct": signal_pct,
            "internet": internet,
            "hotspot_active": hotspot_active,
            "hotspot_ssid": self.hotspot_ssid,
            "hotspot_password": self.hotspot_password,
            "hotspot_ip": self.hotspot_ip,
            "port": self.http_port,
            "cpu_temp_c": cpu_temp_c,
            "ram_used_mb": ram_used_mb,
            "ram_total_mb": ram_total_mb,
            "saved_profiles": saved_profiles,
        }

    async def get_system_summary(self) -> dict[str, Any]:
        """Return compact telemetry + net summary for GET /api/v1/status."""
        st = await self.get_status()
        _, _, mem_used_pct = _read_mem_info()
        return {
            "hostname": st["hostname"],
            "uptime_sec": _read_uptime_sec(),
            "cpu_temp_c": st["cpu_temp_c"],
            "mem_used_pct": mem_used_pct,
            "net": {
                "wifi_state": st["wifi_state"],
                "ssid": st["active_ssid"],
                "ip": st["ip"],
                "signal_pct": st["signal_pct"],
                "internet": st["internet"],
                "hotspot_active": st["hotspot_active"],
                "hotspot_ssid": st["hotspot_ssid"],
                "hotspot_ip": st["hotspot_ip"],
            },
        }

    async def scan_wifi(self, rescan: bool = True) -> list[dict[str, Any]]:
        """Scan nearby Wi-Fi networks, dedupe by SSID (max signal), sort desc, cap 25."""
        saved_profiles = await self.list_saved_profiles()
        saved_ssids = {p["ssid"] for p in saved_profiles if p.get("ssid")}

        _, stdout, _ = await self._run_nmcli(
            "--terse",
            "--escape",
            "yes",
            "-f",
            "IN-USE,SSID,SIGNAL,SECURITY",
            "device",
            "wifi",
            "list",
            "ifname",
            self.wifi_iface,
            "--rescan",
            "yes" if rescan else "no",
            timeout=20.0,
            check=True,
        )

        best_by_ssid: dict[str, dict[str, Any]] = {}
        for raw_line in stdout.splitlines():
            if not raw_line:
                continue
            parts = split_nmcli_terse_line(raw_line)
            if len(parts) < 4:
                continue
            in_use_raw, ssid, sig_raw, sec_raw = parts[0], parts[1], parts[2], parts[3]
            if not ssid:
                continue
            try:
                signal_pct = max(0, min(100, int(sig_raw)))
            except ValueError:
                signal_pct = 0
            in_use = in_use_raw.strip() == "*"
            sec_clean = sec_raw.strip()
            security = "OPEN" if (not sec_clean or sec_clean == "--") else sec_clean

            existing = best_by_ssid.get(ssid)
            if existing is None or signal_pct > existing["signal_pct"] or (in_use and not existing["in_use"]):
                best_by_ssid[ssid] = {
                    "ssid": ssid,
                    "signal_pct": max(signal_pct, existing["signal_pct"]) if existing else signal_pct,
                    "security": security,
                    "in_use": in_use or (existing["in_use"] if existing else False),
                    "saved": ssid in saved_ssids,
                }

        items = sorted(
            best_by_ssid.values(),
            key=lambda x: (-x["signal_pct"], x["ssid"].lower()),
        )
        return items[:_MAX_SCAN_RESULTS]

    def _spawn_deferred(self, delay_sec: float, coro_factory: Callable[[], Awaitable[Any]]) -> None:
        async def _runner() -> None:
            try:
                await asyncio.sleep(delay_sec)
                await coro_factory()
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("Deferred network switch failed")

        task = asyncio.create_task(_runner())
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _bring_down_hotspot_if_active(self) -> None:
        dev = await self._get_device_details()
        if dev.get("connection") == self.hotspot_con_name and dev.get("state") in {"connected", "connecting"}:
            await self._run_nmcli(
                "connection",
                "down",
                "id",
                self.hotspot_con_name,
                timeout=10.0,
                check=False,
            )

    async def _do_connect_profile(self, profile: str) -> dict[str, Any]:
        async with self._switch_lock:
            await self._bring_down_hotspot_if_active()
            await self._run_nmcli("connection", "up", "id", profile, timeout=15.0, check=True)
            st = await self.get_status()
            active_ssid = st.get("active_ssid") or profile
            ip = st.get("ip") or ""
            msg = f"Подключено к {active_ssid} ({ip})" if ip else f"Подключено к {active_ssid}"
            return {
                "switching": False,
                "wifi_state": st["wifi_state"],
                "active_ssid": active_ssid,
                "ip": st["ip"],
                "internet": st["internet"],
                "message": msg,
            }

    async def _do_connect_credentials(
        self,
        ssid: str,
        password: str,
        save: bool,
    ) -> dict[str, Any]:
        async with self._switch_lock:
            await self._bring_down_hotspot_if_active()

            existing_profiles = await self.list_saved_profiles()
            existing_name: str | None = None
            for p in existing_profiles:
                if p.get("ssid") == ssid:
                    existing_name = p["name"]
                    break

            if save:
                if existing_name is not None:
                    con_name = existing_name
                    modify_args = [
                        "connection",
                        "modify",
                        "id",
                        con_name,
                        "802-11-wireless.ssid",
                        ssid,
                        "connection.autoconnect",
                        "yes",
                    ]
                    if password:
                        modify_args.extend(
                            [
                                "wifi-sec.key-mgmt",
                                "wpa-psk",
                                "wifi-sec.psk",
                                password,
                            ]
                        )
                    else:
                        modify_args.extend(["remove", "802-11-wireless-security"])
                    await self._run_nmcli(*modify_args, timeout=10.0, check=True)
                else:
                    con_name = ssid if ssid != self.hotspot_con_name else f"wifi-{ssid}"
                    # Delete stale collision if it exists? Wait: avoid touching user profiles;
                    # only add new profile cleanly.
                    add_args = [
                        "connection",
                        "add",
                        "type",
                        "wifi",
                        "ifname",
                        self.wifi_iface,
                        "con-name",
                        con_name,
                        "autoconnect",
                        "yes",
                        "--",
                        "802-11-wireless.ssid",
                        ssid,
                    ]
                    if password:
                        add_args.extend(
                            [
                                "wifi-sec.key-mgmt",
                                "wpa-psk",
                                "wifi-sec.psk",
                                password,
                            ]
                        )
                    await self._run_nmcli(*add_args, timeout=10.0, check=True)
            else:
                con_name = _TEMP_PROFILE_NAME
                await self._run_nmcli("connection", "delete", "id", con_name, timeout=5.0, check=False)
                add_args = [
                    "connection",
                    "add",
                    "type",
                    "wifi",
                    "ifname",
                    self.wifi_iface,
                    "con-name",
                    con_name,
                    "autoconnect",
                    "no",
                    "--",
                    "802-11-wireless.ssid",
                    ssid,
                ]
                if password:
                    add_args.extend(
                        [
                            "wifi-sec.key-mgmt",
                            "wpa-psk",
                            "wifi-sec.psk",
                            password,
                        ]
                    )
                await self._run_nmcli(*add_args, timeout=10.0, check=True)

            await self._run_nmcli("connection", "up", "id", con_name, timeout=15.0, check=True)
            st = await self.get_status()
            active_ssid = st.get("active_ssid") or ssid
            ip = st.get("ip") or ""
            msg = f"Подключено к {active_ssid} ({ip})" if ip else f"Подключено к {active_ssid}"
            return {
                "switching": False,
                "wifi_state": st["wifi_state"],
                "active_ssid": active_ssid,
                "ip": st["ip"],
                "internet": st["internet"],
                "message": msg,
            }

    async def connect_wifi(
        self,
        *,
        profile: str | None = None,
        ssid: str | None = None,
        password: str | None = None,
        save: bool = True,
        defer_sec: float = 0.0,
    ) -> dict[str, Any]:
        """Connect to a saved NetworkManager profile OR explicit (ssid, password)."""
        use_profile = profile is not None and profile != ""
        use_ssid = ssid is not None and ssid != ""
        if not use_profile and not use_ssid:
            raise NetCommandError("Either 'profile' or 'ssid' is required", code="BAD_REQUEST")

        if use_profile:
            clean_profile = _validate_profile(profile)
            if clean_profile == self.hotspot_con_name:
                raise NetCommandError("Use /api/v1/net/hotspot to enable hotspot", code="BAD_REQUEST")
            if defer_sec > 0:
                self._spawn_deferred(defer_sec, lambda: self._do_connect_profile(clean_profile))
                return {
                    "switching": True,
                    "wifi_state": "connecting",
                    "active_ssid": clean_profile,
                    "ip": None,
                    "internet": False,
                    "message": f"Переключение на {clean_profile}...",
                }
            return await self._do_connect_profile(clean_profile)

        clean_ssid = _validate_ssid(ssid)
        clean_pw = _validate_password(password)
        if defer_sec > 0:
            self._spawn_deferred(
                defer_sec,
                lambda: self._do_connect_credentials(clean_ssid, clean_pw, bool(save)),
            )
            return {
                "switching": True,
                "wifi_state": "connecting",
                "active_ssid": clean_ssid,
                "ip": None,
                "internet": False,
                "message": f"Подключение к {clean_ssid}...",
            }
        return await self._do_connect_credentials(clean_ssid, clean_pw, bool(save))

    async def _ensure_hotspot_profile(self) -> None:
        _validate_ssid(self.hotspot_ssid)
        _validate_password(self.hotspot_password)
        if not self.hotspot_password:
            raise NetCommandError("Hotspot password must be 8..64 characters", code="BAD_REQUEST")

        rc, _, _ = await self._run_nmcli(
            "connection",
            "show",
            "id",
            self.hotspot_con_name,
            timeout=5.0,
            check=False,
        )
        ip_cidr = f"{self.hotspot_ip}/24" if "/" not in self.hotspot_ip else self.hotspot_ip
        if rc != 0:
            await self._run_nmcli(
                "connection",
                "add",
                "type",
                "wifi",
                "ifname",
                self.wifi_iface,
                "con-name",
                self.hotspot_con_name,
                "autoconnect",
                "no",
                "--",
                "802-11-wireless.ssid",
                self.hotspot_ssid,
                "802-11-wireless.mode",
                "ap",
                "802-11-wireless.band",
                "bg",
                "ipv4.method",
                "shared",
                "ipv4.addresses",
                ip_cidr,
                "wifi-sec.key-mgmt",
                "wpa-psk",
                "wifi-sec.psk",
                self.hotspot_password,
                timeout=10.0,
                check=True,
            )
        else:
            await self._run_nmcli(
                "connection",
                "modify",
                "id",
                self.hotspot_con_name,
                "connection.autoconnect",
                "no",
                "802-11-wireless.ssid",
                self.hotspot_ssid,
                "802-11-wireless.mode",
                "ap",
                "802-11-wireless.band",
                "bg",
                "ipv4.method",
                "shared",
                "ipv4.addresses",
                ip_cidr,
                "wifi-sec.key-mgmt",
                "wpa-psk",
                "wifi-sec.psk",
                self.hotspot_password,
                timeout=10.0,
                check=True,
            )

    async def _do_set_hotspot(self, enable: bool) -> dict[str, Any]:
        async with self._switch_lock:
            if enable:
                await self._ensure_hotspot_profile()
                await self._run_nmcli(
                    "connection",
                    "up",
                    "id",
                    self.hotspot_con_name,
                    timeout=15.0,
                    check=True,
                )
                return {
                    "switching": False,
                    "hotspot_active": True,
                    "ssid": self.hotspot_ssid,
                    "password": self.hotspot_password,
                    "ip": self.hotspot_ip,
                    "port": self.http_port,
                    "message": f"Точка доступа {self.hotspot_ssid} включена ({self.hotspot_ip})",
                }
            await self._run_nmcli(
                "connection",
                "down",
                "id",
                self.hotspot_con_name,
                timeout=10.0,
                check=False,
            )
            return {
                "switching": False,
                "hotspot_active": False,
                "ssid": self.hotspot_ssid,
                "password": self.hotspot_password,
                "ip": self.hotspot_ip,
                "port": self.http_port,
                "message": "Точка доступа выключена",
            }

    async def set_hotspot(self, enable: bool, *, defer_sec: float = 0.0) -> dict[str, Any]:
        """Enable or disable the local Wi-Fi Hotspot AP profile."""
        enable_bool = bool(enable)
        if enable_bool:
            _validate_ssid(self.hotspot_ssid)
            _validate_password(self.hotspot_password)
            if not self.hotspot_password:
                raise NetCommandError("Hotspot password must be 8..64 characters", code="BAD_REQUEST")

        if defer_sec > 0:
            self._spawn_deferred(defer_sec, lambda: self._do_set_hotspot(enable_bool))
            msg = (
                f"Включение точки доступа {self.hotspot_ssid}..."
                if enable_bool
                else "Выключение точки доступа..."
            )
            return {
                "switching": True,
                "hotspot_active": enable_bool,
                "ssid": self.hotspot_ssid,
                "password": self.hotspot_password,
                "ip": self.hotspot_ip,
                "port": self.http_port,
                "message": msg,
            }
        return await self._do_set_hotspot(enable_bool)
