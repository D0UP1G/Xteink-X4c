"""RPi files browser, online reader, and download/convert endpoints (docs/protocol.md §3.5)."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, Response

from rpi_hub.api.deps import require_auth

router = APIRouter(
    prefix="/api/v1/files",
    tags=["files"],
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


@router.get("/roots")
async def get_file_roots(request: Request) -> dict[str, Any]:
    return {"ok": True, "roots": request.app.state.files_service.list_roots()}


@router.get("/list")
async def get_files_list(
    request: Request,
    root: str = Query(..., min_length=1),
    path: str = Query(default=""),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=25, ge=1, le=50),
) -> dict[str, Any]:
    return request.app.state.files_service.list_dir(
        root_id=root,
        rel_path=path,
        offset=offset,
        limit=limit,
    )


@router.get("/read")
async def get_files_read(
    request: Request,
    root: str = Query(..., min_length=1),
    path: str = Query(..., min_length=1),
    page: int = Query(default=0, ge=0),
    page_chars: int = Query(default=1800, ge=400, le=4000),
) -> dict[str, Any]:
    return request.app.state.files_service.read_page(
        root_id=root,
        rel_path=path,
        page=page,
        page_chars=page_chars,
    )


@router.get("/download")
async def get_files_download(
    request: Request,
    root: str = Query(..., min_length=1),
    path: str = Query(..., min_length=1),
    format: str = Query(default="raw"),
) -> Response:
    filename, content_type, payload = request.app.state.files_service.prepare_download(
        root_id=root,
        rel_path=path,
        fmt=format,
    )
    if isinstance(payload, Path):
        size = payload.stat().st_size
        return FileResponse(
            path=str(payload),
            media_type=content_type,
            headers=_download_headers(filename, size),
        )
    return Response(
        content=payload,
        media_type=content_type,
        headers=_download_headers(filename, len(payload)),
    )


@router.get("/chunk")
async def get_files_chunk(
    request: Request,
    root: str = Query(..., min_length=1),
    path: str = Query(..., min_length=1),
    format: str = Query(default="epub"),
    offset: int = Query(default=0, ge=0),
    length: int = Query(default=4096, ge=512, le=8192),
) -> dict[str, Any]:
    max_bytes = request.app.state.config.ble.max_download_bytes
    filename, total_bytes, chunk = request.app.state.files_service.read_chunk(
        root_id=root,
        rel_path=path,
        fmt=format,
        offset=offset,
        length=length,
        max_download_bytes=max_bytes,
    )
    eof = (offset + len(chunk)) >= total_bytes
    return {
        "ok": True,
        "filename": filename,
        "total_bytes": total_bytes,
        "offset": offset,
        "length": len(chunk),
        "eof": eof,
        "data_b64": base64.b64encode(chunk).decode("ascii"),
    }
