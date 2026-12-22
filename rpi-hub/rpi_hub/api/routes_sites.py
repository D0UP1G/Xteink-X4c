"""Preset websites & RSS endpoints matching docs/protocol.md §3.4."""

from __future__ import annotations

import base64
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response

from rpi_hub.api.deps import require_auth

router = APIRouter(
    prefix="/api/v1/sites",
    tags=["sites"],
    dependencies=[Depends(require_auth)],
)


def _download_headers(filename: str, byte_len: int) -> dict[str, str]:
    ascii_name = filename.encode("ascii", errors="replace").decode("ascii").replace('"', "_")
    utf8_quoted = quote(filename, safe="")
    return {
        "Content-Length": str(byte_len),
        "X-Suggested-Filename": filename if filename.isascii() else utf8_quoted,
        "Content-Disposition": f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_quoted}',
    }


@router.get("/list")
async def get_sites_list(request: Request) -> dict[str, Any]:
    return {"ok": True, "sites": request.app.state.sites_service.list_sites()}


@router.get("/items")
async def get_sites_items(
    request: Request,
    site_id: str = Query(..., min_length=1),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=15, ge=1, le=30),
    refresh: int = Query(default=0, ge=0, le=1),
) -> dict[str, Any]:
    return await request.app.state.sites_service.list_items(
        site_id=site_id,
        offset=offset,
        limit=limit,
        refresh=bool(refresh),
    )


@router.get("/article")
async def get_sites_article(
    request: Request,
    site_id: str = Query(..., min_length=1),
    item_id: str = Query(..., min_length=1),
    page: int = Query(default=0, ge=0),
    page_chars: int = Query(default=1800, ge=400, le=4000),
) -> dict[str, Any]:
    return await request.app.state.sites_service.get_article_page(
        site_id=site_id,
        item_id=item_id,
        page=page,
        page_chars=page_chars,
    )


@router.get("/article/download")
async def get_sites_article_download(
    request: Request,
    site_id: str = Query(..., min_length=1),
    item_id: str = Query(..., min_length=1),
    format: str = Query(default="epub"),
) -> Response:
    filename, content_type, data = await request.app.state.sites_service.export_article(
        site_id=site_id,
        item_id=item_id,
        fmt=format,
    )
    return Response(
        content=data,
        media_type=content_type,
        headers=_download_headers(filename, len(data)),
    )


@router.get("/article/chunk")
async def get_sites_article_chunk(
    request: Request,
    site_id: str = Query(..., min_length=1),
    item_id: str = Query(..., min_length=1),
    format: str = Query(default="epub"),
    offset: int = Query(default=0, ge=0),
    length: int = Query(default=4096, ge=512, le=8192),
) -> dict[str, Any]:
    filename, _, data = await request.app.state.sites_service.export_article(
        site_id=site_id,
        item_id=item_id,
        fmt=format,
    )
    total_bytes = len(data)
    slice_bytes = data[offset : offset + length]
    eof = (offset + len(slice_bytes)) >= total_bytes
    return {
        "ok": True,
        "filename": filename,
        "total_bytes": total_bytes,
        "offset": offset,
        "length": len(slice_bytes),
        "eof": eof,
        "data_b64": base64.b64encode(slice_bytes).decode("ascii"),
    }
