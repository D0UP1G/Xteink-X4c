"""Domain service exception and FastAPI auth/error dependencies."""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse


class ApiError(Exception):
    """Structured API error matching docs/protocol.md §2."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message

    def to_body(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": {
                "code": self.code,
                "message": self.message,
            },
        }


def error_response(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"ok": False, "error": {"code": code, "message": message}},
    )


def extract_request_token(request: Request) -> str | None:
    """Extract bearer token from Authorization header or X-Hub-Token alias."""
    auth_header = request.headers.get("authorization") or ""
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    x_token = request.headers.get("x-hub-token")
    if x_token is not None:
        return x_token.strip()
    return None


def verify_token_value(provided: str | None, expected: str) -> bool:
    """Constant-time token check. Empty expected token disables auth."""
    if not expected:
        return True
    if not provided:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def require_auth(request: Request) -> None:
    """FastAPI dependency enforcing server.auth_token on protected endpoints."""
    expected: str = request.app.state.config.server.auth_token
    if not expected:
        return
    provided = extract_request_token(request)
    if not verify_token_value(provided, expected):
        raise ApiError(401, "UNAUTHORIZED", "Требуется действительный токен авторизации")


def is_ble_transport(request: Request) -> bool:
    return (request.headers.get("x-transport") or "").strip().lower() == "ble"


def map_http_exception(exc: HTTPException) -> JSONResponse:
    status = exc.status_code
    code_map = {
        400: "BAD_REQUEST",
        401: "UNAUTHORIZED",
        403: "PATH_DENIED",
        404: "NOT_FOUND",
        413: "FILE_TOO_LARGE_FOR_BLE",
        415: "UNSUPPORTED_FORMAT",
        502: "NET_ERROR",
        503: "TG_OFFLINE",
    }
    code = code_map.get(status, "INTERNAL_ERROR" if status >= 500 else "BAD_REQUEST")
    msg = str(exc.detail) if exc.detail else code
    return error_response(status, code, msg)
