"""Interactive Telethon MTProto login helper for Xteink X4C RPi Hub.

Usage:
    python -m rpi_hub.tg_login --config config.yaml
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from rpi_hub.config import load_config


async def _run_login(config_path: str | None) -> int:
    cfg = load_config(config_path)
    tg = cfg.telegram
    if not tg.api_id or not tg.api_hash.strip():
        print(
            "ERROR / ОШИБКА: telegram.api_id and telegram.api_hash are not set in config.yaml.\n"
            "Get them at https://my.telegram.org and update config.yaml.",
            file=sys.stderr,
        )
        return 1

    session_path = tg.resolved_session_path
    session_path.parent.mkdir(parents=True, exist_ok=True)

    from telethon import TelegramClient

    print(f"Creating/checking Telethon session: {session_path}.session")
    client = TelegramClient(str(session_path), tg.api_id, tg.api_hash)
    await client.start()
    me = await client.get_me()
    name = f"{getattr(me, 'first_name', '')} {getattr(me, 'last_name', '')}".strip()
    username = f"@{me.username}" if getattr(me, "username", None) else ""
    print(f"OK / ГОТОВО! Logged in as: {name} {username} (id={me.id})")
    await client.disconnect()
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Interactive Telegram (Telethon) login helper")
    parser.add_argument("--config", "-c", default=None, help="Path to config.yaml")
    args = parser.parse_args(argv)
    raise SystemExit(asyncio.run(_run_login(args.config)))


if __name__ == "__main__":
    main()
