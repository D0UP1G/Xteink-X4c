"""In-process ASGI bridge dispatching BLE JSON envelopes into the FastAPI app."""

from __future__ import annotations

import hmac
import json
import logging
from typing import Any
from urllib.parse import urlsplit

import httpx

from .framing import MAX_REQUEST_BYTES, MAX_RESPONSE_BYTES

logger = logging.getLogger(__name__)

_ALLOWED_METHODS = {"GET", "POST"}
_PUBLIC_PATHS = {("GET", "/api/v1/health")}


def _encode_envelope(status_code: int, body: dict[str, Any]) -> bytes:
    """Serialize BLE response envelope as compact UTF-8 JSON (preserving raw Cyrillic)."""
    return json.dumps(
        {"s": int(status_code), "d": body},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _error_envelope(status_code: int, code: str, message: str) -> bytes:
    return _encode_envelope(
        status_code,
        {"ok": False, "error": {"code": code, "message": message}},
    )


def _normalize_query(raw_query: Any) -> dict[str, str] | None:
    if raw_query is None:
        return {}
    if not isinstance(raw_query, dict):
        return None
    params: dict[str, str] = {}
    for key, value in raw_query.items():
        if not isinstance(key, str) or not key or len(key) > 64:
            return None
        if value is None:
            continue
        if isinstance(value, bool):
            params[key] = "1" if value else "0"
        elif isinstance(value, (str, int, float)):
            params[key] = str(value)
        else:
            return None
    return params


def _validate_path(path: Any) -> str | None:
    if not isinstance(path, str) or not path.startswith("/api/v1/"):
        return None
    if len(path) > 128:
        return None
    if any(ch in path for ch in ("\x00", "\r", "\n", "?", "#")):
        return None
    parsed = urlsplit(path)
    if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment:
        return None
    if ".." in parsed.path.split("/"):
        return None
    return parsed.path


class BleApiBridge:
    """Dispatches reassembled BLE JSON envelopes to the shared FastAPI ASGI app."""

    def __init__(
        self,
        app: Any,
        auth_token: str = "",
        max_req_bytes: int = MAX_REQUEST_BYTES,
        *,
        max_resp_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        self.app = app
        self.auth_token = auth_token or ""
        self.max_req_bytes = int(max_req_bytes)
        self.max_resp_bytes = int(max_resp_bytes)
        self._authenticated_sessions: set[str] = set()

    def clear_session(self, session_id: str) -> None:
        """Drop authentication state for a disconnected BLE central."""
        self._authenticated_sessions.discard(session_id)

    def is_session_authenticated(self, session_id: str) -> bool:
        return session_id in self._authenticated_sessions

    def make_frame_error_response(self, message: str = "Invalid BLE frame") -> bytes:
        return _error_envelope(400, "FRAME_ERROR", message)

    def _token_matches(self, candidate: str) -> bool:
        return hmac.compare_digest(candidate.encode("utf-8"), self.auth_token.encode("utf-8"))

    async def handle_json_message(
        self,
        raw_request: bytes | str,
        session_id: str = "default",
    ) -> bytes:
        """Validate, authenticate, dispatch, and encode one BLE JSON RPC message."""
        raw_bytes = raw_request.encode("utf-8") if isinstance(raw_request, str) else bytes(raw_request)
        if not raw_bytes or len(raw_bytes) > self.max_req_bytes:
            return _error_envelope(400, "FRAME_ERROR", "BLE request payload size out of bounds")

        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return _error_envelope(400, "FRAME_ERROR", "BLE request is not valid UTF-8")

        try:
            envelope = json.loads(text)
        except json.JSONDecodeError:
            return _error_envelope(400, "FRAME_ERROR", "BLE request is not valid JSON")

        if not isinstance(envelope, dict):
            return _error_envelope(400, "FRAME_ERROR", "BLE request envelope must be a JSON object")

        raw_method = envelope.get("m")
        if not isinstance(raw_method, str):
            return _error_envelope(400, "BAD_REQUEST", "Missing or invalid 'm' field")
        method = raw_method.upper()
        if method not in _ALLOWED_METHODS:
            return _error_envelope(400, "BAD_REQUEST", f"Unsupported method: {raw_method}")

        path = _validate_path(envelope.get("p"))
        if path is None:
            return _error_envelope(400, "BAD_REQUEST", "Invalid API path 'p'")

        query = _normalize_query(envelope.get("q"))
        if query is None:
            return _error_envelope(400, "BAD_REQUEST", "Invalid query params 'q'")

        body = envelope.get("b")
        if body is not None and not isinstance(body, dict):
            return _error_envelope(400, "BAD_REQUEST", "Request body 'b' must be an object or null")

        env_token_raw = envelope.get("t")
        if env_token_raw is not None and not isinstance(env_token_raw, str):
            return _error_envelope(400, "BAD_REQUEST", "Auth token 't' must be a string")
        env_token = env_token_raw or ""

        headers: dict[str, str] = {"X-Transport": "ble"}

        is_public = (method, path) in _PUBLIC_PATHS
        is_hello = method == "POST" and path == "/api/v1/auth/hello"

        if self.auth_token:
            if is_public:
                pass
            elif is_hello:
                body_token = ""
                if isinstance(body, dict) and isinstance(body.get("token"), str):
                    body_token = body["token"]
                candidate = env_token or body_token
                if not candidate or not self._token_matches(candidate):
                    return _error_envelope(401, "UNAUTHORIZED", "Invalid or missing auth token")
                self._authenticated_sessions.add(session_id)
                headers["Authorization"] = f"Bearer {self.auth_token}"
            else:
                if env_token:
                    if not self._token_matches(env_token):
                        return _error_envelope(401, "UNAUTHORIZED", "Invalid auth token")
                    self._authenticated_sessions.add(session_id)
                    headers["Authorization"] = f"Bearer {self.auth_token}"
                elif session_id in self._authenticated_sessions:
                    headers["Authorization"] = f"Bearer {self.auth_token}"
                else:
                    return _error_envelope(401, "UNAUTHORIZED", "Authentication required")
        elif env_token:
            headers["Authorization"] = f"Bearer {env_token}"

        logger.debug("BLE RPC %s %s (session=%s)", method, path, session_id)

        try:
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://ble.local") as client:
                if method == "GET":
                    resp = await client.get(path, params=query, headers=headers)
                else:
                    resp = await client.post(
                        path,
                        params=query,
                        json=body if body is not None else {},
                        headers=headers,
                    )
        except Exception:
            logger.exception("BLE RPC dispatch failed for %s %s", method, path)
            return _error_envelope(500, "INTERNAL_ERROR", "Internal server error")

        try:
            data = resp.json()
        except ValueError:
            return _error_envelope(
                400,
                "BAD_REQUEST",
                "Endpoint did not return JSON; use /chunk endpoints over BLE",
            )

        if not isinstance(data, dict):
            return _error_envelope(500, "INTERNAL_ERROR", "Unexpected non-object JSON response")

        encoded = _encode_envelope(resp.status_code, data)
        if len(encoded) > self.max_resp_bytes:
            return _error_envelope(
                413,
                "FILE_TOO_LARGE_FOR_BLE",
                "Response exceeds BLE payload limit",
            )
        return encoded
