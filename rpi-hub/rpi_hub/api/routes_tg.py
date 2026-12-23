"""Telegram endpoints matching docs/protocol.md §3.3."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel

from rpi_hub.api.deps import require_auth

router = APIRouter(
    prefix="/api/v1/tg",
    tags=["telegram"],
    dependencies=[Depends(require_auth)],
)


class TgReplyBody(BaseModel):
    chat_id: str
    template_id: int
    reply_to_msg_id: str | None = None


@router.get("/folders")
async def get_tg_folders(request: Request) -> dict[str, Any]:
    return await request.app.state.tg_service.list_folders()


@router.get("/dialogs")
async def get_tg_dialogs(
    request: Request,
    folder_id: int = Query(default=0),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=15, ge=1, le=30),
) -> dict[str, Any]:
    return await request.app.state.tg_service.list_dialogs(
        folder_id=folder_id,
        offset=offset,
        limit=limit,
    )


@router.get("/messages")
async def get_tg_messages(
    request: Request,
    chat_id: str = Query(..., min_length=1),
    before_id: str = Query(default="0"),
    limit: int = Query(default=8, ge=1, le=20),
    mark_read: int = Query(default=1, ge=0, le=1),
) -> dict[str, Any]:
    return await request.app.state.tg_service.list_messages(
        chat_id=chat_id,
        before_id=before_id,
        limit=limit,
        mark_read=bool(mark_read),
    )


@router.get("/message_page")
async def get_tg_message_page(
    request: Request,
    chat_id: str = Query(..., min_length=1),
    msg_id: str = Query(..., min_length=1),
    page: int = Query(default=0, ge=0),
    page_chars: int = Query(default=1600, ge=400, le=4000),
) -> dict[str, Any]:
    return await request.app.state.tg_service.get_message_page(
        chat_id=chat_id,
        msg_id=msg_id,
        page=page,
        page_chars=page_chars,
    )


@router.get("/templates")
async def get_tg_templates(request: Request) -> dict[str, Any]:
    return {"ok": True, "templates": request.app.state.tg_service.list_templates()}


@router.post("/reply")
async def post_tg_reply(body: TgReplyBody, request: Request) -> dict[str, Any]:
    return await request.app.state.tg_service.send_quick_reply(
        chat_id=body.chat_id,
        template_id=body.template_id,
        reply_to_msg_id=body.reply_to_msg_id,
    )
