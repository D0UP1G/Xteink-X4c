"""NetworkManager (nmcli) and system telemetry module for Xteink X4C RPi Hub."""

from .manager import (
    NetCommandError,
    NetworkManager,
    redact_command,
    split_nmcli_terse_line,
)

__all__ = [
    "NetCommandError",
    "NetworkManager",
    "redact_command",
    "split_nmcli_terse_line",
]
