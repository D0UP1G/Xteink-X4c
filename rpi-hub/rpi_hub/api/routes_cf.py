"""Codeforces EDU study-materials endpoints matching locked #49/#50 contract."""

from __future__ import annotations

import base64
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel

from rpi_hub.api.deps import require_auth

router = APIRouter(
    prefix="/api/v1/cf",
    tags=["codeforces"],
    dependencies=[Depends(require_auth)],
)


class CfLoginBody(BaseModel):
    handle: str | None = None
    password: str | None = None
    cookies: dict[str, str] | None = None
    cookie_header: str | None = None


def _download_headers(filename: str, byte_len: int) -> dict[str, str]:
    ascii_name = filename.encode("ascii", errors="replace").decode("ascii").replace('"', "_")
    utf8_quoted = quote(filename, safe="")
    return {
        "Content-Length": str(byte_len),
        "X-Suggested-Filename": filename if filename.isascii() else utf8_quoted,
        "Content-Disposition": f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{utf8_quoted}',
    }


@router.get("/auth/status")
async def get_cf_auth_status(request: Request) -> dict[str, Any]:
    return await request.app.state.cf_service.get_auth_status()


@router.post("/auth/login")
async def post_cf_auth_login(body: CfLoginBody, request: Request) -> dict[str, Any]:
    return await request.app.state.cf_service.login(
        handle=body.handle,
        password=body.password,
        cookies=body.cookies,
        cookie_header=body.cookie_header,
    )


@router.post("/auth/logout")
async def post_cf_auth_logout(request: Request) -> dict[str, Any]:
    return await request.app.state.cf_service.logout()


@router.get("/courses")
async def get_cf_courses(request: Request) -> dict[str, Any]:
    return await request.app.state.cf_service.list_courses()


@router.get("/courses/{course_id}/lessons")
async def get_cf_course_lessons(course_id: str, request: Request) -> dict[str, Any]:
    return await request.app.state.cf_service.list_lessons(course_id)


@router.get("/materials/{material_id}")
async def get_cf_material(
    material_id: str,
    request: Request,
    page: int = Query(default=0, ge=0),
    page_chars: int = Query(default=1800, ge=400, le=4000),
) -> dict[str, Any]:
    return await request.app.state.cf_service.get_material_page(
        material_id,
        page=page,
        page_chars=page_chars,
    )


@router.get("/materials/{material_id}/download")
async def get_cf_material_download(
    material_id: str,
    request: Request,
    format: str = Query(default="epub"),
) -> Response:
    filename, content_type, data = await request.app.state.cf_service.export_material(
        material_id,
        fmt=format,
    )
    return Response(
        content=data,
        media_type=content_type,
        headers=_download_headers(filename, len(data)),
    )


@router.get("/materials/{material_id}/chunk")
async def get_cf_material_chunk(
    material_id: str,
    request: Request,
    format: str = Query(default="epub"),
    offset: int = Query(default=0, ge=0),
    length: int = Query(default=4096, ge=512, le=8192),
) -> dict[str, Any]:
    filename, _, data = await request.app.state.cf_service.export_material(
        material_id,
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
