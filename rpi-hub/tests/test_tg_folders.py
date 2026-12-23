"""Tests for Telegram folders (Telethon 1.46 DialogFilters + TextWithEntities + virtual tabs)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from telethon.tl.functions.messages import GetDialogFiltersRequest
from telethon.tl.types import (
    DialogFilter,
    DialogFilterChatlist,
    DialogFilterDefault,
    InputPeerChannel,
    InputPeerChat,
    InputPeerUser,
    TextWithEntities,
)

from rpi_hub.api.deps import ApiError
from rpi_hub.config import HubConfig, TelegramConfig
from rpi_hub.main import create_app
from rpi_hub.services.telegram_service import TelegramService


def _make_sample_dialogs() -> list[Any]:
    now = datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)
    future_mute = datetime.now(timezone.utc) + timedelta(days=7)

    contact_entity = SimpleNamespace(id=101, first_name="Анна", last_name="К", contact=True, bot=False)
    non_contact_entity = SimpleNamespace(id=102, first_name="Олег", last_name="", contact=False, bot=False)
    bot_entity = SimpleNamespace(id=103, first_name="WeatherBot", last_name="", contact=False, bot=True)
    group_entity = SimpleNamespace(id=-201, title="RPi Клуб", megagroup=False, broadcast=False)
    megagroup_entity = SimpleNamespace(id=-1003000000001, title="ESP32 Чат", megagroup=True, broadcast=False)
    channel_entity = SimpleNamespace(id=-1002000000002, title="Tech News", megagroup=False, broadcast=True, creator=False, admin_rights=None)

    def _msg(mid: int, text: str) -> Any:
        return SimpleNamespace(id=mid, message=text, date=now, media=None, photo=None)

    return [
        SimpleNamespace(
            id=101,
            name="Анна К",
            is_user=True,
            is_group=False,
            is_channel=False,
            unread_count=3,
            pinned=True,
            archived=False,
            entity=contact_entity,
            dialog=SimpleNamespace(pinned=True, unread_mark=False, notify_settings=SimpleNamespace(silent=False, mute_until=None)),
            message=_msg(1, "Привет!"),
            date=now,
        ),
        SimpleNamespace(
            id=102,
            name="Олег",
            is_user=True,
            is_group=False,
            is_channel=False,
            unread_count=0,
            pinned=False,
            archived=False,
            entity=non_contact_entity,
            dialog=SimpleNamespace(pinned=False, unread_mark=False, notify_settings=SimpleNamespace(silent=False, mute_until=None)),
            message=_msg(2, "Добрый день"),
            date=now,
        ),
        SimpleNamespace(
            id=103,
            name="WeatherBot",
            is_user=True,
            is_group=False,
            is_channel=False,
            unread_count=1,
            pinned=False,
            archived=False,
            entity=bot_entity,
            dialog=SimpleNamespace(pinned=False, unread_mark=False, notify_settings=SimpleNamespace(silent=False, mute_until=None)),
            message=_msg(3, "+5°C"),
            date=now,
        ),
        SimpleNamespace(
            id=-201,
            name="RPi Клуб",
            is_user=False,
            is_group=True,
            is_channel=False,
            unread_count=4,
            pinned=False,
            archived=False,
            entity=group_entity,
            dialog=SimpleNamespace(pinned=False, unread_mark=False, notify_settings=SimpleNamespace(silent=False, mute_until=None)),
            message=_msg(4, "Обновили ядро"),
            date=now,
        ),
        SimpleNamespace(
            id=-1003000000001,
            name="ESP32 Чат",
            is_user=False,
            is_group=True,
            is_channel=True,
            unread_count=2,
            pinned=False,
            archived=False,
            entity=megagroup_entity,
            dialog=SimpleNamespace(pinned=False, unread_mark=False, notify_settings=SimpleNamespace(silent=False, mute_until=future_mute)),
            message=_msg(5, "Собрали x4c!"),
            date=now,
        ),
        SimpleNamespace(
            id=-1002000000002,
            name="Tech News",
            is_user=False,
            is_group=False,
            is_channel=True,
            unread_count=7,
            pinned=False,
            archived=False,
            entity=channel_entity,
            dialog=SimpleNamespace(pinned=False, unread_mark=False, notify_settings=SimpleNamespace(silent=False, mute_until=None)),
            message=_msg(6, "Дайджест"),
            date=now,
        ),
    ]


class FakeFilterClient:
    def __init__(self, filters: list[Any] | None = None, *, raise_filters: bool = False) -> None:
        self._filters = filters if filters is not None else []
        self._raise_filters = raise_filters
        self._dialogs = _make_sample_dialogs()
        self.called_requests: list[Any] = []

    def is_connected(self) -> bool:
        return True

    async def connect(self) -> None:
        pass

    async def disconnect(self) -> None:
        pass

    async def is_user_authorized(self) -> bool:
        return True

    async def __call__(self, request: Any) -> Any:
        self.called_requests.append(request)
        if self._raise_filters:
            raise RuntimeError("filters disabled")
        assert isinstance(request, GetDialogFiltersRequest)
        return SimpleNamespace(filters=self._filters)

    async def get_dialogs(self, limit: int = 200) -> list[Any]:
        return self._dialogs[:limit]


async def test_virtual_tabs_when_no_custom_folders():
    cfg = TelegramConfig(api_id=123, api_hash="hash")
    client = FakeFilterClient(filters=[DialogFilterDefault()])
    svc = TelegramService(cfg, client=client)

    res = await svc.list_folders()
    assert res["ok"] is True
    by_id = {item["id"]: item for item in res["items"]}
    assert list(by_id.keys()) == [0, -1, -2, -3, -4]
    assert by_id[0] == {"id": 0, "title": "Все", "kind": "all", "unread": 17, "is_default": True}
    assert by_id[-1] == {"id": -1, "title": "Контакты", "kind": "contacts", "unread": 3, "is_default": False}
    assert by_id[-2] == {"id": -2, "title": "Не контакты", "kind": "non_contacts", "unread": 0, "is_default": False}
    assert by_id[-3] == {"id": -3, "title": "Каналы", "kind": "channels", "unread": 7, "is_default": False}
    # Group count includes basic group (4) + megagroup (2) = 6
    assert by_id[-4] == {"id": -4, "title": "Группы", "kind": "groups", "unread": 6, "is_default": False}

    contacts = await svc.list_dialogs(folder_id=-1)
    assert contacts["ok"] is True
    assert contacts["folder_id"] == -1
    assert [d["chat_id"] for d in contacts["items"]] == ["101"]
    assert contacts["items"][0]["pinned"] is True

    groups = await svc.list_dialogs(folder_id=-4)
    assert {d["chat_id"] for d in groups["items"]} == {"-201", "-1003000000001"}

    channels = await svc.list_dialogs(folder_id=-3)
    assert [d["chat_id"] for d in channels["items"]] == ["-1002000000002"]


async def test_virtual_tabs_fallback_when_request_fails():
    cfg = TelegramConfig(api_id=123, api_hash="hash")
    client = FakeFilterClient(raise_filters=True)
    svc = TelegramService(cfg, client=client)

    res = await svc.list_folders()
    assert res["ok"] is True
    assert [f["id"] for f in res["items"]] == [0, -1, -2, -3, -4]


async def test_telethon_146_custom_filters_text_with_entities_and_rules():
    custom_work = DialogFilter(
        id=2,
        title=TextWithEntities(text="Работа", entities=[]),
        pinned_peers=[InputPeerChannel(channel_id=2000000002, access_hash=0)],
        include_peers=[InputPeerUser(user_id=102, access_hash=0)],
        exclude_peers=[InputPeerChat(chat_id=201)],
        contacts=True,
        non_contacts=False,
        groups=True,
        broadcasts=False,
        bots=False,
        exclude_muted=True,
        exclude_read=False,
        exclude_archived=True,
    )
    chatlist = DialogFilterChatlist(
        id=5,
        title=TextWithEntities(text="Избранное", entities=[]),
        pinned_peers=[InputPeerChat(chat_id=201)],
        include_peers=[InputPeerUser(user_id=103, access_hash=0)],
    )
    client = FakeFilterClient(filters=[DialogFilterDefault(), custom_work, chatlist])
    svc = TelegramService(TelegramConfig(api_id=123, api_hash="hash"), client=client)

    folders = await svc.list_folders()
    assert folders["ok"] is True
    assert [f["id"] for f in folders["items"]] == [0, 2, 5]
    assert [f["title"] for f in folders["items"]] == ["Все", "Работа", "Избранное"]
    assert [f["kind"] for f in folders["items"]] == ["all", "custom", "chatlist"]
    # Folder 2 matches: Tech News (pinned=7), Олег (include=0), Анна (contacts=3).
    # Excluded: RPi Клуб (exclude_peers), ESP32 Чат (muted), WeatherBot (bots=False).
    assert folders["items"][1]["unread"] == 10
    # Folder 5 (chatlist) matches ONLY pinned_peers + include_peers: RPi Клуб (4) + WeatherBot (1) = 5
    assert folders["items"][2]["unread"] == 5

    work_dlgs = await svc.list_dialogs(folder_id=2)
    assert work_dlgs["ok"] is True
    assert work_dlgs["folder_id"] == 2
    assert [d["chat_id"] for d in work_dlgs["items"]] == ["-1002000000002", "101", "102"]
    assert [d["pinned"] for d in work_dlgs["items"]] == [True, False, False]

    cl_dlgs = await svc.list_dialogs(folder_id=5)
    assert [d["chat_id"] for d in cl_dlgs["items"]] == ["-201", "103"]
    assert [d["pinned"] for d in cl_dlgs["items"]] == [True, False]

    with pytest.raises(ApiError) as exc:
        await svc.list_dialogs(folder_id=999)
    assert exc.value.status_code == 404


def test_tg_folders_http_and_rpc_contract(test_config: HubConfig, fake_net, auth_headers: dict[str, str]):
    custom = DialogFilter(
        id=7,
        title=TextWithEntities(text="Чтение", entities=[]),
        pinned_peers=[],
        include_peers=[],
        exclude_peers=[],
        broadcasts=True,
    )
    tg_svc = TelegramService(
        TelegramConfig(api_id=123, api_hash="hash"),
        client=FakeFilterClient(filters=[DialogFilterDefault(), custom]),
    )
    app = create_app(
        test_config,
        net_manager=fake_net,
        tg_service=tg_svc,
        enable_background_transports=False,
    )
    with TestClient(app) as client:
        # Unauth rejected
        assert client.get("/api/v1/tg/folders").status_code == 401

        r = client.get("/api/v1/tg/folders", headers=auth_headers)
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["items"][0]["id"] == 0
        assert body["items"][1] == {"id": 7, "title": "Чтение", "kind": "custom", "unread": 7, "is_default": False}

        d = client.get("/api/v1/tg/dialogs?folder_id=7&offset=0&limit=15", headers=auth_headers)
        assert d.status_code == 200
        dbody = d.json()
        assert dbody["ok"] is True
        assert dbody["folder_id"] == 7
        assert dbody["has_more"] is False
        assert len(dbody["items"]) == 1
        assert "pinned" in dbody["items"][0]

        # BLE /rpc envelope
        rpc = client.post(
            "/api/v1/rpc",
            headers=auth_headers,
            json={"m": "GET", "p": "/api/v1/tg/folders"},
        )
        assert rpc.status_code == 200
        assert rpc.json()["s"] == 200
        assert rpc.json()["d"]["ok"] is True
