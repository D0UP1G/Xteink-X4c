"""Interactive Codeforces session login helper for Xteink X4C RPi Hub.

Usage:
    python -m rpi_hub.cf_login --config config.yaml

Stores session cookies in `codeforces.session_path` (mode 0600). Never bypasses
CAPTCHA or Cloudflare challenges — if prompted, export JSESSIONID / 39ce7 cookies
from your browser and choose cookie mode.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys

from rpi_hub.api.deps import ApiError
from rpi_hub.config import load_config
from rpi_hub.services.codeforces_service import CodeforcesEduService


async def _run_login(config_path: str | None) -> int:
    cfg = load_config(config_path)
    svc = CodeforcesEduService(cfg.codeforces)

    print(f"Codeforces session file: {cfg.codeforces.resolved_session_path}")
    print("Choose login mode:")
    print("  1) Paste browser Cookie header (recommended: JSESSIONID=...; 39ce7=...)")
    print("  2) Handle/email + password (standard /enter form)")
    choice = input("Mode [1/2]: ").strip() or "1"

    try:
        if choice == "1":
            cookie_header = getpass.getpass("Cookie header (input hidden): ").strip()
            if not cookie_header:
                print("ERROR / ОШИБКА: Empty Cookie header.", file=sys.stderr)
                return 1
            res = await svc.login(cookie_header=cookie_header)
        elif choice == "2":
            handle = input("Handle or email: ").strip()
            password = getpass.getpass("Password (input hidden): ")
            if not handle or not password:
                print("ERROR / ОШИБКА: Handle and password are required.", file=sys.stderr)
                return 1
            res = await svc.login(handle=handle, password=password)
        else:
            print(f"ERROR / ОШИБКА: Unknown mode '{choice}'.", file=sys.stderr)
            return 1
    except ApiError as exc:
        print(f"ERROR [{exc.code}]: {exc.message}", file=sys.stderr)
        return 1

    print(f"OK / ГОТОВО! {res['message']} (mode={res['mode']})")
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Interactive Codeforces EDU login helper")
    parser.add_argument("--config", "-c", default=None, help="Path to config.yaml")
    args = parser.parse_args(argv)
    raise SystemExit(asyncio.run(_run_login(args.config)))


if __name__ == "__main__":
    main()
