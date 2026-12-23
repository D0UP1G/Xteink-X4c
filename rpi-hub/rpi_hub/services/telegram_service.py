"""Telegram MTProto service backed by Telethon with graceful offline fallback."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from rpi_hub.api.deps import ApiError
from rpi_hub.config import TelegramConfig
from rpi_hub.services.paginator import normalize_text, paginate_text, truncate_single_line

logger = logging.getLogger(__name__)

INLINE_MESSAGE_MAX_CHARS = 900
PREVIEW_MAX_CHARS = 100
FOLDER_SCAN_LIMIT = 200

VIRTUAL_FOLDERS: list[dict[str, Any]] = [
    {"id": 0, "title": "Все", "kind": "all", "is_default": True},
    {"id": -1, "title": "Контакты", "kind": "contacts", "is_default": False},
    {"id": -2, "title": "Не контакты", "kind": "non_contacts", "is_default": False},
    {"id": -3, "title": "Каналы", "kind": "channels", "is_default": False},
    {"id": -4, "title": "Группы", "kind": "groups", "is_default": False},
]


def _extract_filter_title(raw_title: Any, fallback: str) -> str:
    """Extract plain UTF-8 title from Telethon 1.46 TextWithEntities or plain str."""
    if raw_title is None:
        return fallback
    text_attr = getattr(raw_title, "text", None)
    if text_attr is not None:
        title = str(text_attr).strip()
        return title or fallback
    title = str(raw_title).strip()
    return title or fallback


def _input_peer_id(peer: Any) -> int | None:
    """Convert a Telethon InputPeer/Peer (or mock int/namespace) to dialog.id format."""
    if peer is None:
        return None
    if isinstance(peer, int):
        return peer
    user_id = getattr(peer, "user_id", None)
    if user_id is not None:
        return int(user_id)
    chat_id = getattr(peer, "chat_id", None)
    if chat_id is not None:
        return -abs(int(chat_id))
    channel_id = getattr(peer, "channel_id", None)
    if channel_id is not None:
        cid = abs(int(channel_id))
        return cid if cid > 1_000_000_000_000 else -(1_000_000_000_000 + cid)
    raw_id = getattr(peer, "id", None)
    if raw_id is not None:
        return int(raw_id)
    return None


def _peer_id_set(peers: Any) -> set[int]:
    result: set[int] = set()
    if not peers:
        return result
    for peer in peers:
        pid = _input_peer_id(peer)
        if pid is not None:
            result.add(pid)
    return result


def _peer_id_list(peers: Any) -> list[int]:
    result: list[int] = []
    if not peers:
        return result
    for peer in peers:
        pid = _input_peer_id(peer)
        if pid is not None and pid not in result:
            result.append(pid)
    return result


def _dialog_category(dialog: Any) -> tuple[bool, bool, bool, bool, bool]:
    """Return (is_contact, is_non_contact, is_group, is_broadcast, is_bot) for a dialog."""
    entity = getattr(dialog, "entity", None)
    is_user = bool(getattr(dialog, "is_user", False))
    is_group = bool(getattr(dialog, "is_group", False))
    is_channel = bool(getattr(dialog, "is_channel", False))
    megagroup = bool(getattr(entity, "megagroup", False))
    is_bot = bool(getattr(entity, "bot", False))
    is_contact = bool(getattr(entity, "contact", False))

    if is_user:
        if is_bot:
            return False, False, False, False, True
        if is_contact:
            return True, False, False, False, False
        return False, True, False, False, False
    if is_group or megagroup:
        return False, False, True, False, False
    if is_channel:
        return False, False, False, True, False
    return False, False, True, False, False


def _is_dialog_muted(dialog: Any) -> bool:
    raw = getattr(dialog, "dialog", None)
    notify = getattr(raw, "notify_settings", None)
    if notify is None:
        return bool(getattr(dialog, "muted", False))
    if bool(getattr(notify, "silent", False)):
        return True
    mute_until = getattr(notify, "mute_until", None)
    if mute_until is None:
        return False
    if isinstance(mute_until, datetime):
        now = datetime.now(mute_until.tzinfo)
        return mute_until > now
    if isinstance(mute_until, (int, float)):
        return mute_until > datetime.now().timestamp()
    return False


def _is_dialog_archived(dialog: Any) -> bool:
    if bool(getattr(dialog, "archived", False)):
        return True
    return getattr(dialog, "folder_id", 0) == 1


def _is_dialog_pinned(dialog: Any) -> bool:
    if getattr(dialog, "pinned", None) is not None:
        return bool(getattr(dialog, "pinned"))
    raw = getattr(dialog, "dialog", None)
    return bool(getattr(raw, "pinned", False))


def _dialog_matches_virtual_folder(dialog: Any, folder_id: int) -> bool:
    if folder_id == 0:
        return True
    is_contact, is_non_contact, is_group, is_broadcast, _is_bot = _dialog_category(dialog)
    if folder_id == -1:
        return is_contact
    if folder_id == -2:
        return is_non_contact
    if folder_id == -3:
        return is_broadcast
    if folder_id == -4:
        return is_group
    return False


def _dialog_matches_filter(dialog: Any, flt: Any) -> tuple[bool, bool]:
    """Return (matches, is_pinned_in_filter) following Telegram DialogFilter precedence."""
    cls_name = type(flt).__name__
    if cls_name == "DialogFilterDefault":
        return True, _is_dialog_pinned(dialog)

    dlg_id = int(getattr(dialog, "id", 0))
    pinned_ids = _peer_id_set(getattr(flt, "pinned_peers", None))
    include_ids = _peer_id_set(getattr(flt, "include_peers", None))
    if dlg_id in pinned_ids:
        return True, True
    if dlg_id in include_ids:
        return True, False

    if cls_name == "DialogFilterChatlist":
        return False, False

    exclude_ids = _peer_id_set(getattr(flt, "exclude_peers", None))
    if dlg_id in exclude_ids:
        return False, False

    if bool(getattr(flt, "exclude_archived", False)) and _is_dialog_archived(dialog):
        return False, False
    if bool(getattr(flt, "exclude_muted", False)) and _is_dialog_muted(dialog):
        return False, False
    if bool(getattr(flt, "exclude_read", False)):
        unread = int(getattr(dialog, "unread_count", 0) or 0)
        raw = getattr(dialog, "dialog", None)
        unread_mark = bool(getattr(raw, "unread_mark", False))
        if unread <= 0 and not unread_mark:
            return False, False

    is_contact, is_non_contact, is_group, is_broadcast, is_bot = _dialog_category(dialog)
    if is_bot and bool(getattr(flt, "bots", False)):
        return True, False
    if is_contact and bool(getattr(flt, "contacts", False)):
        return True, False
    if is_non_contact and bool(getattr(flt, "non_contacts", False)):
        return True, False
    if is_group and bool(getattr(flt, "groups", False)):
        return True, False
    if is_broadcast and bool(getattr(flt, "broadcasts", False)):
        return True, False
    return False, False


def _format_dialog_date(dt: datetime | None) -> str:
    if dt is None:
        return ""
    local_dt = dt.astimezone() if dt.tzinfo else dt
    now = datetime.now(local_dt.tzinfo)
    if local_dt.date() == now.date():
        return local_dt.strftime("%H:%M")
    return local_dt.strftime("%d.%m")


def _format_msg_date(dt: datetime | None) -> str:
    if dt is None:
        return ""
    local_dt = dt.astimezone() if dt.tzinfo else dt
    return local_dt.strftime("%d.%m %H:%M")


def _detect_media_tag(message: Any) -> str:
    """Return a concise localized media label for non-text Telegram attachments."""
    media = getattr(message, "media", None)
    if media is None:
        return ""
    if getattr(message, "photo", None) is not None:
        return "[Фото]"
    if getattr(message, "video", None) is not None:
        return "[Видео]"
    if getattr(message, "voice", None) is not None:
        return "[Голосовое]"
    if getattr(message, "sticker", None) is not None:
        return "[Стикер]"
    if getattr(message, "audio", None) is not None:
        return "[Аудио]"
    if getattr(message, "gif", None) is not None:
        return "[GIF]"
    doc = getattr(message, "document", None)
    if doc is not None:
        fname = ""
        file_obj = getattr(message, "file", None)
        if file_obj is not None:
            fname = getattr(file_obj, "name", None) or ""
        if fname:
            return f"[Файл: {truncate_single_line(fname, 40)}]"
        return "[Файл]"
    if getattr(message, "geo", None) is not None:
        return "[Геопозиция]"
    if getattr(message, "contact", None) is not None:
        return "[Контакт]"
    if getattr(message, "poll", None) is not None:
        return "[Опрос]"
    cls_name = type(media).__name__
    if cls_name == "MessageMediaWebPage":
        return ""
    return "[Медиа]"


def _dialog_type_and_reply(dialog: Any) -> tuple[str, bool]:
    is_user = bool(getattr(dialog, "is_user", False))
    is_group = bool(getattr(dialog, "is_group", False))
    is_channel = bool(getattr(dialog, "is_channel", False))
    entity = getattr(dialog, "entity", None)

    if is_user:
        return "user", True
    if is_group:
        return "group", True
    if is_channel:
        # Broadcast channels usually disallow replies unless user is creator/admin
        can_reply = bool(
            getattr(entity, "megagroup", False)
            or getattr(entity, "creator", False)
            or (
                getattr(entity, "admin_rights", None) is not None
                and getattr(entity.admin_rights, "post_messages", False)
            )
        )
        return "channel", can_reply
    return "group", True


def _entity_display_name(entity: Any, fallback: str = "") -> str:
    if entity is None:
        return fallback
    title = getattr(entity, "title", None)
    if title:
        return str(title)
    first = getattr(entity, "first_name", None) or ""
    last = getattr(entity, "last_name", None) or ""
    full = f"{first} {last}".strip()
    if full:
        return full
    username = getattr(entity, "username", None)
    if username:
        return f"@{username}"
    return fallback


class TelegramService:
    """Thin async wrapper around a Telethon client (or injected mock client)."""

    def __init__(self, config: TelegramConfig, *, client: Any = None) -> None:
        self._config = config
        self._client = client
        self._injected_client = client is not None
        self._started = False
        self._authorized = False
        self._online = False
        self._last_unread_total = 0

    @property
    def configured(self) -> bool:
        return self._config.is_configured or self._injected_client

    def list_templates(self) -> list[dict[str, Any]]:
        templates: list[dict[str, Any]] = []
        for idx, raw_text in enumerate(self._config.quick_replies):
            text = str(raw_text).strip()
            if not text:
                continue
            label = truncate_single_line(text, 40)
            templates.append({"id": idx, "label": label, "text": text})
        return templates

    async def start(self) -> None:
        """Attempt to connect Telethon gracefully; never crashes daemon startup."""
        if self._started:
            return
        self._started = True

        if self._injected_client:
            try:
                if hasattr(self._client, "is_connected") and not self._client.is_connected():
                    await self._client.connect()
                self._authorized = bool(await self._client.is_user_authorized())
                self._online = True
            except Exception as exc:
                logger.warning("Injected Telegram client connection failed: %s", exc)
                self._online = False
            return

        if not self._config.is_configured:
            logger.info("Telegram not configured (api_id/api_hash missing); running offline.")
            return

        session_path = self._config.resolved_session_path
        session_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            from telethon import TelegramClient

            self._client = TelegramClient(
                str(session_path),
                self._config.api_id,
                self._config.api_hash,
            )
            await self._client.connect()
            self._online = True
            self._authorized = bool(await self._client.is_user_authorized())
            if not self._authorized:
                logger.warning(
                    "Telegram session %s is not authorized yet. Run: python -m rpi_hub.tg_login",
                    session_path,
                )
        except Exception as exc:
            logger.warning("Telegram startup failed (will stay degraded): %s", exc)
            self._online = False
            self._authorized = False

    async def stop(self) -> None:
        if self._client is None:
            return
        try:
            if hasattr(self._client, "disconnect"):
                await self._client.disconnect()
        except Exception as exc:
            logger.warning("Error disconnecting Telegram client: %s", exc)
        self._online = False
        self._started = False

    async def _ensure_ready(self) -> Any:
        if not self.configured:
            raise ApiError(
                503,
                "TG_UNCONFIGURED",
                "Telegram не настроен на RPi (заполните api_id/api_hash и запустите tg_login)",
            )
        if self._client is None:
            await self.start()
        if self._client is None:
            raise ApiError(
                503,
                "TG_OFFLINE",
                "Не удалось инициализировать клиент Telegram (нет сети?)",
            )
        try:
            if hasattr(self._client, "is_connected") and not self._client.is_connected():
                await self._client.connect()
            self._online = True
        except Exception as exc:
            self._online = False
            raise ApiError(
                503,
                "TG_OFFLINE",
                f"Нет подключения к серверам Telegram: {exc}",
            ) from exc

        try:
            self._authorized = bool(await self._client.is_user_authorized())
        except Exception as exc:
            self._online = False
            raise ApiError(503, "TG_OFFLINE", f"Ошибка проверки сессии Telegram: {exc}") from exc

        if not self._authorized:
            raise ApiError(
                503,
                "TG_UNAUTHORIZED",
                "Сессия Telegram не авторизована (запустите python -m rpi_hub.tg_login)",
            )
        return self._client

    def _parse_int_id(self, value: str, field_name: str) -> int:
        raw = str(value or "").strip()
        if not raw:
            raise ApiError(400, "BAD_REQUEST", f"Параметр {field_name} обязателен")
        try:
            return int(raw)
        except ValueError as exc:
            raise ApiError(400, "BAD_REQUEST", f"Некорректный числовой ID в {field_name}") from exc

    async def get_status_summary(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "authorized": self._authorized,
            "online": self._online,
            "unread_total": self._last_unread_total,
        }

    async def _fetch_raw_filters(self, client: Any) -> list[Any]:
        """Fetch raw Telethon dialog filters; returns [] if unsupported or unavailable."""
        if not callable(client):
            return []
        try:
            from telethon.tl.functions.messages import GetDialogFiltersRequest

            res = await client(GetDialogFiltersRequest())
        except Exception as exc:
            logger.debug("GetDialogFiltersRequest unavailable/failed: %s", exc)
            return []

        raw_filters = getattr(res, "filters", res)
        if isinstance(raw_filters, (list, tuple)):
            return list(raw_filters)
        return []

    def _build_folder_defs(self, raw_filters: list[Any]) -> tuple[list[dict[str, Any]], dict[int, Any]]:
        """Build ordered folder descriptors and map of custom filter_id -> Telethon filter."""
        custom_entries: list[dict[str, Any]] = []
        filter_map: dict[int, Any] = {}
        has_default = False

        for flt in raw_filters:
            cls_name = type(flt).__name__
            if cls_name == "DialogFilterDefault":
                has_default = True
                continue
            fid = getattr(flt, "id", None)
            if fid is None:
                continue
            fid_int = int(fid)
            if fid_int == 0:
                has_default = True
                continue
            kind = "chatlist" if cls_name == "DialogFilterChatlist" else "custom"
            title = _extract_filter_title(getattr(flt, "title", None), f"Папка {fid_int}")
            filter_map[fid_int] = flt
            custom_entries.append(
                {
                    "id": fid_int,
                    "title": truncate_single_line(title, 32),
                    "kind": kind,
                    "is_default": False,
                }
            )

        if not custom_entries:
            return [dict(item) for item in VIRTUAL_FOLDERS], {}

        folders = [{"id": 0, "title": "Все", "kind": "all", "is_default": True}]
        folders.extend(custom_entries)
        _ = has_default
        return folders, filter_map

    async def list_folders(self) -> dict[str, Any]:
        """Return Telegram dialog folders (real Telethon filters or virtual tabs) with unread counts."""
        client = await self._ensure_ready()
        raw_filters = await self._fetch_raw_filters(client)
        folder_defs, filter_map = self._build_folder_defs(raw_filters)

        try:
            dialogs = await client.get_dialogs(limit=FOLDER_SCAN_LIMIT)
        except OSError as exc:
            self._online = False
            raise ApiError(503, "TG_OFFLINE", f"Нет связи с Telegram: {exc}") from exc
        except Exception as exc:
            raise ApiError(503, "TG_OFFLINE", f"Ошибка загрузки диалогов Telegram: {exc}") from exc

        total_unread = sum(int(getattr(d, "unread_count", 0) or 0) for d in dialogs)
        self._last_unread_total = total_unread

        items: list[dict[str, Any]] = []
        for fdef in folder_defs:
            fid = int(fdef["id"])
            if fid == 0:
                unread = total_unread
            elif fid < 0:
                unread = sum(
                    int(getattr(d, "unread_count", 0) or 0)
                    for d in dialogs
                    if _dialog_matches_virtual_folder(d, fid)
                )
            else:
                flt = filter_map[fid]
                unread = sum(
                    int(getattr(d, "unread_count", 0) or 0)
                    for d in dialogs
                    if _dialog_matches_filter(d, flt)[0]
                )
            items.append(
                {
                    "id": fid,
                    "title": fdef["title"],
                    "kind": fdef["kind"],
                    "unread": unread,
                    "is_default": bool(fdef["is_default"]),
                }
            )

        return {"ok": True, "items": items}

    async def list_dialogs(
        self,
        *,
        folder_id: int = 0,
        offset: int = 0,
        limit: int = 15,
    ) -> dict[str, Any]:
        client = await self._ensure_ready()
        folder_id = int(folder_id)
        offset = max(0, int(offset))
        limit = max(1, min(30, int(limit)))

        active_filter: Any = None
        if folder_id > 0:
            raw_filters = await self._fetch_raw_filters(client)
            _, filter_map = self._build_folder_defs(raw_filters)
            active_filter = filter_map.get(folder_id)
            if active_filter is None:
                raise ApiError(404, "NOT_FOUND", f"Папка Telegram {folder_id} не найдена")
        elif folder_id < 0 and folder_id not in (-1, -2, -3, -4):
            raise ApiError(404, "NOT_FOUND", f"Папка Telegram {folder_id} не найдена")

        fetch_count = offset + limit + 1 if folder_id == 0 else max(FOLDER_SCAN_LIMIT, offset + limit + 1)
        try:
            dialogs = await client.get_dialogs(limit=fetch_count)
        except OSError as exc:
            self._online = False
            raise ApiError(503, "TG_OFFLINE", f"Нет связи с Telegram: {exc}") from exc
        except Exception as exc:
            raise ApiError(503, "TG_OFFLINE", f"Ошибка загрузки диалогов Telegram: {exc}") from exc

        # Update cached unread total from fetched slice
        self._last_unread_total = sum(int(getattr(d, "unread_count", 0) or 0) for d in dialogs)

        matched: list[tuple[Any, bool]] = []
        pinned_order: dict[int, int] = {}
        if active_filter is not None:
            for idx, pid in enumerate(_peer_id_list(getattr(active_filter, "pinned_peers", None))):
                pinned_order[pid] = idx
            for dlg in dialogs:
                ok_match, is_pinned = _dialog_matches_filter(dlg, active_filter)
                if ok_match:
                    matched.append((dlg, is_pinned))
        else:
            for dlg in dialogs:
                if _dialog_matches_virtual_folder(dlg, folder_id):
                    matched.append((dlg, _is_dialog_pinned(dlg)))

        # Sort pinned dialogs first (preserving pinned_peers order for custom folders)
        pinned_entries = [item for item in matched if item[1]]
        unpinned_entries = [item for item in matched if not item[1]]
        if pinned_order:
            pinned_entries.sort(key=lambda pair: pinned_order.get(int(getattr(pair[0], "id", 0)), 10**9))
        ordered = pinned_entries + unpinned_entries

        has_more = len(ordered) > offset + limit
        page_dialogs = ordered[offset : offset + limit]

        items: list[dict[str, Any]] = []
        for dlg, is_pinned in page_dialogs:
            chat_id = str(getattr(dlg, "id", 0))
            title = str(getattr(dlg, "name", "") or getattr(dlg, "title", "") or chat_id)
            dlg_type, can_reply = _dialog_type_and_reply(dlg)
            unread = int(getattr(dlg, "unread_count", 0) or 0)
            msg = getattr(dlg, "message", None)
            date_str = _format_dialog_date(getattr(msg, "date", None) or getattr(dlg, "date", None))
            raw_preview = ""
            if msg is not None:
                media_tag = _detect_media_tag(msg)
                msg_text = getattr(msg, "message", None) or getattr(msg, "text", None) or ""
                if media_tag and msg_text:
                    raw_preview = f"{media_tag} {msg_text}"
                else:
                    raw_preview = media_tag or msg_text
            items.append(
                {
                    "chat_id": chat_id,
                    "title": truncate_single_line(title, 64),
                    "type": dlg_type,
                    "unread": unread,
                    "date": date_str,
                    "preview": truncate_single_line(raw_preview, PREVIEW_MAX_CHARS),
                    "can_reply": can_reply,
                    "pinned": is_pinned,
                }
            )

        return {
            "ok": True,
            "folder_id": folder_id,
            "offset": offset,
            "limit": limit,
            "has_more": has_more,
            "items": items,
        }

    async def _resolve_entity_info(self, client: Any, peer_id: int) -> tuple[Any, str, bool]:
        try:
            entity = await client.get_entity(peer_id)
        except ValueError as exc:
            raise ApiError(404, "NOT_FOUND", f"Чат {peer_id} не найден") from exc
        except OSError as exc:
            self._online = False
            raise ApiError(503, "TG_OFFLINE", f"Нет связи с Telegram: {exc}") from exc
        except Exception as exc:
            raise ApiError(404, "NOT_FOUND", f"Не удалось получить чат {peer_id}: {exc}") from exc

        title = _entity_display_name(entity, str(peer_id))
        broadcast = bool(getattr(entity, "broadcast", False))
        if broadcast:
            can_reply = bool(
                getattr(entity, "creator", False)
                or (
                    getattr(entity, "admin_rights", None) is not None
                    and getattr(entity.admin_rights, "post_messages", False)
                )
            )
        else:
            can_reply = True
        return entity, title, can_reply

    async def list_messages(
        self,
        *,
        chat_id: str,
        before_id: str = "0",
        limit: int = 8,
        mark_read: bool = True,
    ) -> dict[str, Any]:
        client = await self._ensure_ready()
        peer_id = self._parse_int_id(chat_id, "chat_id")
        max_id = self._parse_int_id(before_id, "before_id") if str(before_id).strip() not in ("", "0") else 0
        limit = max(1, min(20, int(limit)))

        entity, chat_title, can_reply = await self._resolve_entity_info(client, peer_id)

        kwargs: dict[str, Any] = {"limit": limit + 1}
        if max_id > 0:
            kwargs["max_id"] = max_id

        try:
            messages = await client.get_messages(entity, **kwargs)
        except OSError as exc:
            self._online = False
            raise ApiError(503, "TG_OFFLINE", f"Нет связи с Telegram: {exc}") from exc
        except Exception as exc:
            raise ApiError(503, "TG_OFFLINE", f"Ошибка загрузки сообщений: {exc}") from exc

        has_older = len(messages) > limit
        page_msgs = list(messages[:limit])

        items: list[dict[str, Any]] = []
        for msg in page_msgs:
            mid = str(getattr(msg, "id", 0))
            sender_obj = getattr(msg, "sender", None)
            is_out = bool(getattr(msg, "out", False))
            if is_out:
                sender_name = "Вы"
            else:
                sender_name = _entity_display_name(sender_obj, chat_title)
            reply_to_obj = getattr(msg, "reply_to", None)
            reply_to_id = ""
            if reply_to_obj is not None:
                rtm = getattr(reply_to_obj, "reply_to_msg_id", None)
                if rtm:
                    reply_to_id = str(rtm)
            elif getattr(msg, "reply_to_msg_id", None):
                reply_to_id = str(msg.reply_to_msg_id)

            media_tag = _detect_media_tag(msg)
            full_text = normalize_text(getattr(msg, "message", None) or getattr(msg, "text", None) or "")
            truncated = len(full_text) > INLINE_MESSAGE_MAX_CHARS
            display_text = (
                full_text[: INLINE_MESSAGE_MAX_CHARS - 1].rstrip() + "…" if truncated else full_text
            )
            total_pages = len(paginate_text(full_text, 1600)) if full_text else 1

            items.append(
                {
                    "msg_id": mid,
                    "sender": truncate_single_line(sender_name, 48),
                    "out": is_out,
                    "date": _format_msg_date(getattr(msg, "date", None)),
                    "reply_to": reply_to_id,
                    "media": media_tag,
                    "text": display_text,
                    "truncated": truncated,
                    "total_pages": total_pages,
                }
            )

        if mark_read and page_msgs and hasattr(client, "send_read_acknowledge"):
            try:
                await client.send_read_acknowledge(entity, page_msgs[0])
            except Exception as exc:
                logger.debug("send_read_acknowledge failed for %s: %s", chat_id, exc)

        next_before_id = items[-1]["msg_id"] if (has_older and items) else ""
        return {
            "ok": True,
            "chat_id": str(peer_id),
            "chat_title": truncate_single_line(chat_title, 64),
            "can_reply": can_reply,
            "has_older": has_older,
            "next_before_id": next_before_id,
            "items": items,
        }

    async def get_message_page(
        self,
        *,
        chat_id: str,
        msg_id: str,
        page: int = 0,
        page_chars: int = 1600,
    ) -> dict[str, Any]:
        client = await self._ensure_ready()
        peer_id = self._parse_int_id(chat_id, "chat_id")
        target_msg_id = self._parse_int_id(msg_id, "msg_id")
        page_chars = max(400, min(4000, int(page_chars)))
        page = max(0, int(page))

        entity, chat_title, can_reply = await self._resolve_entity_info(client, peer_id)
        try:
            msg = await client.get_messages(entity, ids=target_msg_id)
        except OSError as exc:
            self._online = False
            raise ApiError(503, "TG_OFFLINE", f"Нет связи с Telegram: {exc}") from exc
        except Exception as exc:
            raise ApiError(503, "TG_OFFLINE", f"Ошибка загрузки сообщения: {exc}") from exc

        if msg is None:
            raise ApiError(404, "NOT_FOUND", f"Сообщение {msg_id} не найдено")

        sender_obj = getattr(msg, "sender", None)
        is_out = bool(getattr(msg, "out", False))
        sender_name = "Вы" if is_out else _entity_display_name(sender_obj, chat_title)
        date_str = _format_msg_date(getattr(msg, "date", None))
        media_tag = _detect_media_tag(msg)
        raw_text = normalize_text(getattr(msg, "message", None) or getattr(msg, "text", None) or "")
        combined = f"{media_tag}\n\n{raw_text}".strip() if (media_tag and raw_text) else (media_tag or raw_text)

        pages = paginate_text(combined, page_chars)
        total_pages = len(pages)
        clamped_page = min(page, total_pages - 1)
        title = f"{truncate_single_line(sender_name, 36)} — {date_str}".strip(" —")

        return {
            "ok": True,
            "chat_id": str(peer_id),
            "msg_id": str(target_msg_id),
            "title": title,
            "sender": truncate_single_line(sender_name, 48),
            "date": date_str,
            "can_reply": can_reply,
            "page": clamped_page,
            "total_pages": total_pages,
            "page_chars": page_chars,
            "text": pages[clamped_page],
        }

    async def send_quick_reply(
        self,
        *,
        chat_id: str,
        template_id: int,
        reply_to_msg_id: str | None = None,
    ) -> dict[str, Any]:
        client = await self._ensure_ready()
        peer_id = self._parse_int_id(chat_id, "chat_id")

        templates = {t["id"]: t for t in self.list_templates()}
        if template_id not in templates:
            raise ApiError(400, "BAD_REQUEST", f"Неизвестный template_id: {template_id}")
        reply_text = templates[template_id]["text"]

        reply_to: int | None = None
        if reply_to_msg_id and str(reply_to_msg_id).strip():
            reply_to = self._parse_int_id(str(reply_to_msg_id), "reply_to_msg_id")

        entity, _, can_reply = await self._resolve_entity_info(client, peer_id)
        if not can_reply:
            raise ApiError(403, "BAD_REQUEST", "В этот канал нельзя отправлять ответы")

        try:
            sent = await client.send_message(entity, reply_text, reply_to=reply_to)
        except OSError as exc:
            self._online = False
            raise ApiError(503, "TG_OFFLINE", f"Нет связи с Telegram: {exc}") from exc
        except Exception as exc:
            raise ApiError(503, "TG_OFFLINE", f"Не удалось отправить сообщение: {exc}") from exc

        return {
            "ok": True,
            "chat_id": str(peer_id),
            "sent_msg_id": str(getattr(sent, "id", 0)),
            "text": reply_text,
            "date": _format_msg_date(getattr(sent, "date", None) or datetime.now()),
        }
