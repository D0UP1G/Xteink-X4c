"""Tests for TelegramService with mocked Telethon client and offline/unconfigured states."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from rpi_hub.api.deps import ApiError
from rpi_hub.config import TelegramConfig
from rpi_hub.services.telegram_service import TelegramService


class FakeTelethonClient:
    def __init__(self, *, authorized: bool = True, offline: bool = False) -> None:
        self._authorized = authorized
        self._offline = offline
        self.sent_calls: list[tuple] = []
        self.read_acks: list[int] = []

        self.user_entity = SimpleNamespace(id=123456789, first_name="Анна", last_name="Смирнова", broadcast=False)
        self.chan_entity = SimpleNamespace(
            id=-1001456789012,
            title="Tech News RU",
            broadcast=True,
            megagroup=False,
            creator=False,
            admin_rights=None,
        )

        now = datetime(2026, 12, 22, 16, 15, tzinfo=timezone.utc)
        self.msgs_by_peer = {
            123456789: [
                SimpleNamespace(
                    id=4521,
                    sender=self.user_entity,
                    out=False,
                    date=now,
                    reply_to=None,
                    media=None,
                    photo=None,
                    message="Будешь дома к восьми?",
                ),
                SimpleNamespace(
                    id=4520,
                    sender=None,
                    out=True,
                    date=now,
                    reply_to=None,
                    media=object(),
                    photo=object(),
                    message="Отправил фото",
                ),
                SimpleNamespace(
                    id=4519,
                    sender=self.user_entity,
                    out=False,
                    date=now,
                    reply_to=None,
                    media=None,
                    photo=None,
                    message="Старое сообщение",
                ),
            ],
            -1001456789012: [
                SimpleNamespace(
                    id=88912,
                    sender=self.chan_entity,
                    out=False,
                    date=now,
                    reply_to=None,
                    media=None,
                    photo=None,
                    message=("Длинный пост про ESP32-S3 и e-ink дисплеи. " * 80).strip(),
                )
            ],
        }

    def is_connected(self) -> bool:
        return not self._offline

    async def connect(self) -> None:
        if self._offline:
            raise OSError("Network unreachable")

    async def disconnect(self) -> None:
        pass

    async def is_user_authorized(self) -> bool:
        return self._authorized

    async def get_dialogs(self, limit: int = 15):
        now = datetime(2026, 12, 22, 16, 15, tzinfo=timezone.utc)
        all_dlgs = [
            SimpleNamespace(
                id=123456789,
                name="Анна Смирнова",
                is_user=True,
                is_group=False,
                is_channel=False,
                unread_count=2,
                entity=self.user_entity,
                message=self.msgs_by_peer[123456789][0],
                date=now,
            ),
            SimpleNamespace(
                id=-1001456789012,
                name="Tech News RU",
                is_user=False,
                is_group=False,
                is_channel=True,
                unread_count=11,
                entity=self.chan_entity,
                message=self.msgs_by_peer[-1001456789012][0],
                date=now,
            ),
        ]
        return all_dlgs[:limit]

    async def get_entity(self, peer_id: int):
        if peer_id == 123456789:
            return self.user_entity
        if peer_id == -1001456789012:
            return self.chan_entity
        raise ValueError("Entity not found")

    async def get_messages(self, entity, limit: int = 10, max_id: int = 0, ids: int | None = None):
        msgs = self.msgs_by_peer.get(entity.id, [])
        if ids is not None:
            for m in msgs:
                if m.id == ids:
                    return m
            return None
        if max_id > 0:
            msgs = [m for m in msgs if m.id < max_id]
        return msgs[:limit]

    async def send_read_acknowledge(self, entity, message):
        self.read_acks.append(message.id)

    async def send_message(self, entity, text: str, reply_to=None):
        self.sent_calls.append((entity.id, text, reply_to))
        return SimpleNamespace(id=4522, date=datetime(2026, 12, 22, 16, 16, tzinfo=timezone.utc))


async def test_tg_unconfigured_returns_503():
    svc = TelegramService(TelegramConfig(api_id=0, api_hash=""))
    with pytest.raises(ApiError) as exc:
        await svc.list_dialogs()
    assert exc.value.status_code == 503
    assert exc.value.code == "TG_UNCONFIGURED"
    # Templates remain readable even when TG is unconfigured
    assert len(svc.list_templates()) >= 3


async def test_tg_unauthorized_and_offline():
    cfg = TelegramConfig(api_id=12345, api_hash="abcdef")
    unauth = TelegramService(cfg, client=FakeTelethonClient(authorized=False))
    with pytest.raises(ApiError) as exc1:
        await unauth.list_dialogs()
    assert exc1.value.code == "TG_UNAUTHORIZED"

    offline = TelegramService(cfg, client=FakeTelethonClient(offline=True))
    with pytest.raises(ApiError) as exc2:
        await offline.list_dialogs()
    assert exc2.value.code == "TG_OFFLINE"


async def test_tg_dialogs_messages_and_long_post_pagination():
    cfg = TelegramConfig(api_id=12345, api_hash="abcdef", quick_replies=["Ок, понял!", "Скоро буду."])
    fake = FakeTelethonClient()
    svc = TelegramService(cfg, client=fake)

    dlgs = await svc.list_dialogs(offset=0, limit=15)
    assert dlgs["ok"] is True
    assert dlgs["items"][0]["chat_id"] == "123456789"
    assert dlgs["items"][0]["can_reply"] is True
    assert dlgs["items"][1]["chat_id"] == "-1001456789012"
    assert dlgs["items"][1]["type"] == "channel"
    assert dlgs["items"][1]["can_reply"] is False

    # Paginated messages
    m1 = await svc.list_messages(chat_id="123456789", limit=2, mark_read=True)
    assert m1["has_older"] is True
    assert m1["next_before_id"] == "4520"
    assert m1["items"][1]["media"] == "[Фото]"
    assert fake.read_acks == [4521]

    m2 = await svc.list_messages(chat_id="123456789", before_id=m1["next_before_id"], limit=2)
    assert m2["has_older"] is False
    assert [x["msg_id"] for x in m2["items"]] == ["4519"]

    # Truncated channel post + full page read
    ch_msgs = await svc.list_messages(chat_id="-1001456789012", limit=5)
    assert ch_msgs["items"][0]["truncated"] is True
    assert ch_msgs["items"][0]["total_pages"] >= 2

    page0 = await svc.get_message_page(
        chat_id="-1001456789012", msg_id="88912", page=0, page_chars=800
    )
    assert page0["ok"] is True
    assert page0["total_pages"] >= 3
    assert "ESP32-S3" in page0["text"]


async def test_tg_quick_reply_templates_only():
    cfg = TelegramConfig(api_id=12345, api_hash="abcdef", quick_replies=["Ок, понял!", "Скоро буду."])
    fake = FakeTelethonClient()
    svc = TelegramService(cfg, client=fake)

    res = await svc.send_quick_reply(chat_id="123456789", template_id=1, reply_to_msg_id="4521")
    assert res["ok"] is True
    assert res["text"] == "Скоро буду."
    assert res["sent_msg_id"] == "4522"
    assert fake.sent_calls == [(123456789, "Скоро буду.", 4521)]

    # Invalid template_id rejected
    with pytest.raises(ApiError) as bad_tpl:
        await svc.send_quick_reply(chat_id="123456789", template_id=99)
    assert bad_tpl.value.status_code == 400
    assert bad_tpl.value.code == "BAD_REQUEST"

    # Broadcast channel reply rejected
    with pytest.raises(ApiError) as denied:
        await svc.send_quick_reply(chat_id="-1001456789012", template_id=0)
    assert denied.value.status_code == 403
