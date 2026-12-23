"""Codeforces EDU study-materials service (NO tasks/problems) + session auth.

Supports:
- Session authentication via user-exported cookies (JSESSIONID, 39ce7) or standard
  /enter handle+password form login with CSRF token.
- Strict Cloudflare / CAPTCHA challenge detection: never attempts to bypass gates;
  returns structured ApiError(403, "CF_CHALLENGE", ...) instead.
- Local offline EDU HTML/Markdown/TXT directories (`local_edu_dir`) with sandboxed
  path resolution (rejects traversal and symlink escapes).
- Online Codeforces EDU course/lesson/theory-step parsing (filters out practice,
  problems, contests, submissions, and standings).
- Math conversion to UTF-8 Unicode (or ASCII fallback) via `cf_math`.
- Clean EPUB and TXT export for e-ink reading and chunked BLE downloads.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup, NavigableString, Tag

from rpi_hub.api.deps import ApiError
from rpi_hub.config import CodeforcesConfig
from rpi_hub.services.cf_math import convert_html_math, convert_text_math
from rpi_hub.services.epub_builder import build_epub_bytes
from rpi_hub.services.paginator import normalize_text, paginate_text, truncate_single_line

logger = logging.getLogger(__name__)

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) X4C-RPi-Hub/2.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru,en;q=0.8",
}

_DOWNLOAD_FORMATS = ["epub", "txt"]
_SUPPORTED_LOCAL_EXTS = {".html", ".htm", ".md", ".markdown", ".txt"}

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_ONLINE_MATERIAL_RE = re.compile(r"^c(\d+)-l(\d+)-(\d+)(?:-s(\d+))?$")
_COURSE_LINK_RE = re.compile(r"^/edu/course/(\d+)(?:[/?#]|$)")
_LESSON_LINK_RE = re.compile(r"^/edu/course/(\d+)/lesson/(\d+)/(\d+)(?:/(\d+))?(?:[/?#]|$)")
_PROFILE_IN_HEADER_RE = re.compile(
    r'<a[^>]+href=["\']/profile/([A-Za-z0-9_.-]{1,64})["\'][^>]*>([^<]+)</a>',
    re.IGNORECASE,
)
_CSRF_INPUT_RE = re.compile(
    r'name=["\']csrf_token["\'][^>]*value=["\']([^"\']+)["\']|'
    r'value=["\']([^"\']+)["\'][^>]*name=["\']csrf_token["\']',
    re.IGNORECASE,
)
_CSRF_META_RE = re.compile(
    r'<meta[^>]+name=["\']X-Csrf-Token["\'][^>]*content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_TTA_INPUT_RE = re.compile(
    r'name=["\']_tta["\'][^>]*value=["\']([^"\']+)["\']',
    re.IGNORECASE,
)

# Keywords indicating practice / problem / contest items that MUST be excluded.
_EXCLUDED_SEGMENTS = {
    "practice",
    "problem",
    "problems",
    "task",
    "tasks",
    "contest",
    "contests",
    "submit",
    "submission",
    "submissions",
    "standings",
    "status",
    "my",
    "задачи",
    "практика",
    "посылки",
    "положение",
    "решения",
}

_EXCLUDED_TITLE_RE = re.compile(
    r"(?:\bpractice\b|\bproblems?\b|\btasks?\b|\bstandings\b|\bsubmissions?\b|\bsubmit\b|"
    r"практик[аиеу]?|задач[аиеу]?|посылк[аиеу]?|положени[ея]|решени[яй])",
    re.IGNORECASE,
)

_CHALLENGE_BODY_MARKERS = (
    "cf-challenge",
    "challenge-platform",
    "cf_chl_",
    "just a moment",
    "verify you are human",
    "checking your browser",
    "attention required! | cloudflare",
    "enable javascript and cookies to continue",
    "g-recaptcha",
    "h-captcha",
    "cf-turnstile",
    "recaptcha/api.js",
    "hcaptcha.com/1/api.js",
    "challenges.cloudflare.com/turnstile",
)

_LOGIN_ERROR_MARKERS = (
    "invalid handle/email or password",
    "invalid handle or password",
    "неверный хэндл/email или пароль",
    "неверный хэндл или пароль",
    "wrong password",
)

_NOISE_TAGS = (
    "script",
    "style",
    "noscript",
    "nav",
    "footer",
    "aside",
    "form",
    "svg",
    "button",
)


def _slugify(value: str, fallback: str = "item") -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", (value or "").strip().lower()).strip("-")
    if slug:
        return slug[:48]
    digest = hashlib.sha256((value or fallback).encode("utf-8")).hexdigest()[:10]
    return f"{fallback}-{digest}"


def _is_excluded_name(text: str) -> bool:
    raw = (text or "").strip().lower()
    if not raw:
        return False
    tokens = [tok for tok in re.split(r"[^a-zа-яё0-9]+", raw) if tok]
    return any(tok in _EXCLUDED_SEGMENTS for tok in tokens)


def _is_excluded_url(href: str) -> bool:
    parsed = urlparse(href or "")
    path_lower = parsed.path.lower()
    parts = [p for p in path_lower.split("/") if p]
    if any(p in ("practice", "problem", "problems", "submit", "standings", "status") for p in parts):
        return True
    if "contest" in parts and "edu" not in parts:
        return True
    return False


def parse_cookie_header(cookie_header: str) -> dict[str, str]:
    """Safely parse a standard HTTP Cookie header string into a dict."""
    cookies: dict[str, str] = {}
    if not cookie_header:
        return cookies
    for part in cookie_header.split(";"):
        chunk = part.strip()
        if not chunk or "=" not in chunk:
            continue
        name, value = chunk.split("=", 1)
        clean_name = name.strip()
        clean_value = value.strip()
        if len(clean_value) >= 2 and clean_value[0] == '"' and clean_value[-1] == '"':
            clean_value = clean_value[1:-1]
        if not clean_name:
            continue
        if any(ord(c) < 32 or ord(c) == 127 for c in clean_name + clean_value):
            raise ApiError(400, "BAD_REQUEST", "Некорректные символы в cookies")
        cookies[clean_name] = clean_value
    return cookies


def detect_cf_challenge(status_code: int, headers: httpx.Headers | dict[str, str], body: str) -> bool:
    """Detect Cloudflare interstitial or CAPTCHA gate without attempting to bypass it."""
    hdr_lower = {k.lower(): str(v).lower() for k, v in headers.items()}
    if hdr_lower.get("cf-mitigated") == "challenge":
        return True

    body_lower = (body or "").lower()
    if any(marker in body_lower for marker in _CHALLENGE_BODY_MARKERS):
        return True

    if status_code in (403, 503):
        server = hdr_lower.get("server", "")
        if "cloudflare" in server and (
            "challenge" in body_lower
            or "ray id" in body_lower
            or "captcha" in body_lower
            or "__cf_chl" in body_lower
        ):
            return True

    if 'name="captcha"' in body_lower or "name='captcha'" in body_lower:
        return True

    return False


def _challenge_error() -> ApiError:
    return ApiError(
        403,
        "CF_CHALLENGE",
        "Codeforces/Cloudflare запросил проверку в браузере (CAPTCHA/JS challenge). "
        "Войдите в браузере и экспортируйте cookies (JSESSIONID, 39ce7) через "
        "python -m rpi_hub.cf_login или вкладку Аккаунт.",
    )


def _extract_logged_in_handle(html_text: str) -> str:
    """Extract canonical Codeforces handle from page header when authenticated."""
    if not html_text:
        return ""
    if "logout" not in html_text.lower() and "выйти" not in html_text.lower():
        return ""
    # Prefer header box handle link near logout
    soup = BeautifulSoup(html_text, "lxml")
    header = soup.find(id="header") or soup.find("header") or soup
    logout_link = header.find("a", href=re.compile(r"logout", re.IGNORECASE))
    scope = logout_link.parent if logout_link and logout_link.parent else header
    for container in (scope, header):
        for link in container.find_all("a", href=re.compile(r"^/profile/[A-Za-z0-9_.-]+$")):
            href = str(link.get("href") or "")
            m = re.match(r"^/profile/([A-Za-z0-9_.-]+)$", href)
            if m:
                return m.group(1)
    # Fallback regex across whole document
    m2 = _PROFILE_IN_HEADER_RE.search(html_text)
    return m2.group(1) if m2 else ""


def _extract_csrf_token(html_text: str) -> str:
    m = _CSRF_META_RE.search(html_text or "")
    if m:
        return m.group(1).strip()
    m2 = _CSRF_INPUT_RE.search(html_text or "")
    if m2:
        return (m2.group(1) or m2.group(2) or "").strip()
    return ""


def _render_html_to_eink_text(raw_html: str, math_mode: str) -> tuple[str, str]:
    """Extract (title, clean_text) from HTML, preserving code blocks and converting math."""
    soup = BeautifulSoup(raw_html or "", "lxml")

    title = ""
    h1 = soup.find("h1")
    if h1 is not None:
        title = truncate_single_line(h1.get_text(" "), 120)
    if not title and soup.title is not None:
        title = truncate_single_line(soup.title.get_text(" "), 120)

    # Remove script/noise and competitive problem statement fragments if any
    for tag in soup.find_all(_NOISE_TAGS):
        tag.decompose()
    for selector in (
        ".problem-statement",
        ".sample-tests",
        ".input-output-copier",
        ".property-title",
        ".time-limit",
        ".memory-limit",
        ".input-file",
        ".output-file",
        ".edu-practice",
    ):
        for tag in soup.select(selector):
            tag.decompose()

    # Pick main theory container
    root: Tag = (
        soup.select_one(".edu-theory")
        or soup.select_one(".ttypography")
        or soup.select_one("article")
        or soup.select_one("main")
        or soup.body
        or soup
    )

    # Replace code blocks with placeholders BEFORE math conversion so C++/Python
    # identifiers like `a_i` or `$$` are never mangled.
    code_placeholders: dict[str, str] = {}
    for idx, pre in enumerate(root.find_all("pre")):
        code_text = pre.get_text("")
        token = f"__X4C_CODE_BLOCK_{idx}__"
        code_placeholders[token] = code_text.strip("\n")
        pre.replace_with(NavigableString(f"\n\n{token}\n\n"))

    # Convert inline `.tex-span` and math elements directly in DOM
    for span in list(root.select(".tex-span, .tex-formula, .math-tex, .katex")):
        inner = span.decode_contents()
        converted = convert_html_math(f'<span class="tex-span">{inner}</span>', math_mode)
        # convert_html_math HTML-escapes the tex-span result; unescape for plain text
        from html import unescape as html_unescape

        span.replace_with(NavigableString(html_unescape(converted)))

    # Add structural line breaks for block elements
    blocks: list[str] = []

    def _walk(node: Tag | NavigableString) -> None:
        if isinstance(node, NavigableString):
            txt = str(node)
            if txt.strip():
                blocks.append(txt)
            return
        if not isinstance(node, Tag):
            return
        name = node.name.lower()
        if name in ("h1", "h2", "h3", "h4"):
            heading = node.get_text(" ").strip()
            if heading:
                blocks.append(f"\n\n{heading}\n\n")
            return
        if name == "li":
            item_txt = node.get_text(" ").strip()
            if item_txt:
                blocks.append(f"\n• {item_txt}")
            return
        if name == "br":
            blocks.append("\n")
            return
        if name in ("p", "div", "blockquote", "section", "ul", "ol", "tr"):
            blocks.append("\n\n")
            for child in node.children:
                _walk(child)
            blocks.append("\n\n")
            return
        for child in node.children:
            _walk(child)

    _walk(root)
    raw_text = "".join(blocks)
    # Convert LaTeX delimiters ($$$...$$$, $$...$$, \[...\], \(...\)) in prose only
    converted_text = convert_text_math(raw_text, math_mode)

    # Restore untouched code blocks
    for token, code_body in code_placeholders.items():
        if token in converted_text:
            converted_text = converted_text.replace(token, f"```\n{code_body}\n```")

    return title, normalize_text(converted_text)


def _render_markdown_to_eink_text(raw_md: str, math_mode: str) -> tuple[str, str]:
    """Extract (title, clean_text) from Markdown/TXT, preserving fenced code blocks."""
    text = (raw_md or "").replace("\r\n", "\n").replace("\r", "\n")
    title = ""
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith("# "):
            title = truncate_single_line(stripped[2:].strip(), 120)
            break

    # Split around fenced code blocks so code stays verbatim
    parts = re.split(r"(```[\s\S]*?```)", text)
    rendered_parts: list[str] = []
    for part in parts:
        if part.startswith("```") and part.endswith("```"):
            rendered_parts.append(part)
        else:
            rendered_parts.append(convert_text_math(part, math_mode))

    combined = "".join(rendered_parts)
    return title, normalize_text(combined)


@dataclass
class _LocalMaterial:
    id: str
    course_id: str
    course_title: str
    lesson_id: str
    lesson_title: str
    module: str
    title: str
    kind: str
    path: Path


@dataclass
class _LocalLesson:
    id: str
    title: str
    module: str
    order: int
    materials: list[_LocalMaterial] = field(default_factory=list)


@dataclass
class _LocalCourse:
    id: str
    title: str
    subtitle: str
    lessons: list[_LocalLesson] = field(default_factory=list)

    @property
    def materials_count(self) -> int:
        return sum(len(lesson.materials) for lesson in self.lessons)


@dataclass
class _CachedMaterial:
    fetched_at: float
    id: str
    course_id: str
    course_title: str
    lesson_id: str
    lesson_title: str
    module: str
    title: str
    text: str
    source: str
    cached_on_rpi: bool


class CodeforcesEduService:
    """Service providing Codeforces EDU study materials (NO problems) and session auth."""

    def __init__(
        self,
        config: CodeforcesConfig,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._config = config
        self._injected_client = client
        self._cookies: dict[str, str] = {}
        self._handle: str = ""
        self._mode: str = "none"
        self._updated_at: str = ""
        self._material_cache: dict[str, _CachedMaterial] = {}
        self._export_cache: dict[tuple[str, str], tuple[str, bytes]] = {}
        self._online_course_meta: dict[str, dict[str, str]] = {}
        self._online_material_meta: dict[str, dict[str, str]] = {}
        self._last_jar_cookies: dict[str, str] = {}

        self._load_initial_session()

    # ------------------------------------------------------------------
    # Session persistence
    # ------------------------------------------------------------------

    def _load_initial_session(self) -> None:
        session_path = self._config.resolved_session_path
        if session_path.is_file():
            try:
                raw = json.loads(session_path.read_text(encoding="utf-8"))
                cookies = raw.get("cookies")
                if isinstance(cookies, dict) and cookies:
                    self._cookies = {str(k): str(v) for k, v in cookies.items() if str(k).strip()}
                    self._handle = str(raw.get("handle") or "").strip()
                    self._mode = str(raw.get("mode") or "cookies").strip() or "cookies"
                    self._updated_at = str(raw.get("updated_at") or "").strip()
                    return
            except Exception as exc:
                logger.warning("Failed to load CF session file %s: %s", session_path, exc)

        if self._config.cookies:
            self._cookies = {
                str(k): str(v) for k, v in self._config.cookies.items() if str(k).strip()
            }
            self._handle = (self._config.handle or "").strip()
            self._mode = "cookies"

    def _save_session(self, *, cookies: dict[str, str], handle: str, mode: str) -> None:
        self._cookies = dict(cookies)
        self._handle = handle.strip()
        self._mode = mode
        self._updated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        session_path = self._config.resolved_session_path
        session_path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "handle": self._handle,
                "mode": self._mode,
                "updated_at": self._updated_at,
                "cookies": self._cookies,
            },
            ensure_ascii=False,
            indent=2,
        )
        fd, tmp_name = tempfile.mkstemp(prefix=".cf_session_", dir=str(session_path.parent))
        try:
            os.chmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_name, session_path)
            os.chmod(session_path, 0o600)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _clear_session(self) -> None:
        self._cookies = {}
        self._handle = ""
        self._mode = "none"
        self._updated_at = ""
        session_path = self._config.resolved_session_path
        if session_path.exists():
            try:
                session_path.unlink()
            except OSError as exc:
                logger.warning("Could not delete CF session file %s: %s", session_path, exc)

    def _base_url(self) -> str:
        return (self._config.base_url or "https://codeforces.com").rstrip("/")

    def _math_mode(self) -> str:
        return "ascii" if (self._config.math_mode or "").lower() == "ascii" else "unicode"

    def _make_client(self, cookies: dict[str, str] | None = None) -> tuple[httpx.AsyncClient, bool]:
        """Return (client, should_close). Reuses injected client in tests when provided."""
        if self._injected_client is not None:
            return self._injected_client, False
        client = httpx.AsyncClient(
            headers=_DEFAULT_HEADERS,
            cookies=cookies if cookies is not None else self._cookies,
            timeout=self._config.timeout_sec,
            follow_redirects=True,
        )
        return client, True

    async def _http_get(
        self,
        url: str,
        *,
        cookies: dict[str, str] | None = None,
    ) -> httpx.Response:
        client, should_close = self._make_client(cookies=cookies)
        req_cookies = cookies if cookies is not None else self._cookies
        try:
            # Build explicit Cookie header to avoid httpx per-request cookies deprecation
            # and keep injected test clients isolated across calls.
            hdrs = dict(_DEFAULT_HEADERS)
            if req_cookies:
                hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in req_cookies.items())
            if self._injected_client is None:
                client.cookies.clear()
                for ck, cv in req_cookies.items():
                    client.cookies.set(ck, cv)
            resp = await client.get(url, headers=hdrs)
            # Capture any cookies set across redirects on the client jar too
            jar_cookies = {k: v for k, v in client.cookies.items()}
        except (httpx.HTTPError, OSError) as exc:
            raise ApiError(503, "CF_OFFLINE", f"Нет связи с Codeforces: {exc}") from exc
        finally:
            if should_close:
                await client.aclose()

        if detect_cf_challenge(resp.status_code, resp.headers, resp.text):
            raise _challenge_error()
        self._last_jar_cookies = jar_cookies
        return resp

    async def _http_post(
        self,
        url: str,
        *,
        data: dict[str, str],
        cookies: dict[str, str] | None = None,
    ) -> httpx.Response:
        client, should_close = self._make_client(cookies=cookies)
        req_cookies = cookies if cookies is not None else self._cookies
        try:
            hdrs = {**_DEFAULT_HEADERS, "Referer": url}
            if req_cookies:
                hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in req_cookies.items())
            if self._injected_client is None:
                client.cookies.clear()
                for ck, cv in req_cookies.items():
                    client.cookies.set(ck, cv)
            resp = await client.post(url, data=data, headers=hdrs)
            jar_cookies = {k: v for k, v in client.cookies.items()}
        except (httpx.HTTPError, OSError) as exc:
            raise ApiError(503, "CF_OFFLINE", f"Нет связи с Codeforces: {exc}") from exc
        finally:
            if should_close:
                await client.aclose()

        if detect_cf_challenge(resp.status_code, resp.headers, resp.text):
            raise _challenge_error()
        self._last_jar_cookies = jar_cookies
        return resp

    # ------------------------------------------------------------------
    # Auth endpoints
    # ------------------------------------------------------------------

    async def get_auth_status(self) -> dict[str, Any]:
        logged_in = bool(self._cookies)
        if logged_in:
            handle_label = f"@{self._handle}" if self._handle else "активен"
            message = f"Вход выполнен ({handle_label})"
        else:
            message = "Требуется вход в Codeforces"
        return {
            "ok": True,
            "logged_in": logged_in,
            "handle": self._handle,
            "mode": self._mode if logged_in else "none",
            "message": message,
        }

    async def login(
        self,
        *,
        handle: str | None = None,
        password: str | None = None,
        cookies: dict[str, str] | None = None,
        cookie_header: str | None = None,
    ) -> dict[str, Any]:
        merged_cookies: dict[str, str] = {}
        if cookie_header:
            merged_cookies.update(parse_cookie_header(cookie_header))
        if cookies:
            for k, v in cookies.items():
                ck = str(k).strip()
                cv = str(v).strip()
                if not ck:
                    continue
                if any(ord(c) < 32 or ord(c) == 127 for c in ck + cv):
                    raise ApiError(400, "BAD_REQUEST", "Некорректные символы в cookies")
                merged_cookies[ck] = cv

        base = self._base_url()

        # Path 1: cookie-based authentication (recommended when CF uses browser challenges)
        if merged_cookies:
            verify_url = f"{base}/edu/courses?locale={self._config.locale}"
            resp = await self._http_get(verify_url, cookies=merged_cookies)
            if resp.status_code >= 400:
                raise ApiError(
                    401,
                    "CF_UNAUTHORIZED",
                    f"Codeforces отклонил cookies (HTTP {resp.status_code})",
                )
            extracted = _extract_logged_in_handle(resp.text)
            if not extracted:
                raise ApiError(
                    401,
                    "CF_UNAUTHORIZED",
                    "Cookies недействительны или сессия Codeforces истекла",
                )
            final_cookies = dict(merged_cookies)
            final_cookies.update(self._last_jar_cookies)
            for ck, cv in resp.cookies.items():
                final_cookies[ck] = cv
            self._save_session(cookies=final_cookies, handle=extracted, mode="cookies")
            return await self.get_auth_status()

        # Path 2: standard handle/email + password login on /enter
        clean_handle = (handle or "").strip()
        clean_password = password or ""
        if not clean_handle or not clean_password:
            raise ApiError(
                400,
                "BAD_REQUEST",
                "Укажите cookies / cookie_header либо handle и password",
            )

        enter_url = f"{base}/enter"
        get_resp = await self._http_get(enter_url, cookies={})
        if get_resp.status_code >= 400:
            raise ApiError(503, "CF_OFFLINE", f"Не удалось открыть /enter (HTTP {get_resp.status_code})")

        csrf_token = _extract_csrf_token(get_resp.text)
        if not csrf_token:
            raise ApiError(
                502,
                "PARSE_ERROR",
                "Не найден CSRF-токен на странице входа Codeforces",
            )

        form_data: dict[str, str] = {
            "csrf_token": csrf_token,
            "action": "enter",
            "handleOrEmail": clean_handle,
            "password": clean_password,
            "remember": "on",
        }
        tta_match = _TTA_INPUT_RE.search(get_resp.text)
        if tta_match:
            form_data["_tta"] = tta_match.group(1)

        jar = {k: v for k, v in self._last_jar_cookies.items()}
        for ck, cv in get_resp.cookies.items():
            jar[ck] = cv
        post_resp = await self._http_post(enter_url, data=form_data, cookies=jar)
        body_lower = post_resp.text.lower()
        if any(err in body_lower for err in _LOGIN_ERROR_MARKERS):
            raise ApiError(401, "CF_UNAUTHORIZED", "Неверный логин/email или пароль Codeforces")

        extracted = _extract_logged_in_handle(post_resp.text)
        if not extracted:
            raise ApiError(
                401,
                "CF_UNAUTHORIZED",
                "Вход не подтверждён (проверьте логин/пароль или используйте cookies из браузера)",
            )

        final_cookies = dict(jar)
        final_cookies.update(self._last_jar_cookies)
        for ck, cv in post_resp.cookies.items():
            final_cookies[ck] = cv
        self._save_session(cookies=final_cookies, handle=extracted, mode="password")
        return await self.get_auth_status()

    async def logout(self) -> dict[str, Any]:
        self._clear_session()
        return {
            "ok": True,
            "logged_in": False,
            "handle": "",
            "mode": "none",
            "message": "Вы вышли из аккаунта Codeforces",
        }

    # ------------------------------------------------------------------
    # Local offline EDU directory scanner (sandboxed)
    # ------------------------------------------------------------------

    def _safe_local_root(self) -> Path | None:
        root = self._config.resolved_local_edu_dir
        if root is None:
            return None
        try:
            resolved = root.resolve(strict=True)
        except OSError:
            return None
        return resolved if resolved.is_dir() else None

    def _is_within_root(self, candidate: Path, root: Path) -> bool:
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            return False
        return resolved.is_relative_to(root)

    def _read_json_meta(self, meta_path: Path, root: Path) -> dict[str, Any]:
        if not meta_path.is_file() or not self._is_within_root(meta_path, root):
            return {}
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _peek_local_title(self, file_path: Path) -> str:
        ext = file_path.suffix.lower()
        try:
            snippet = file_path.read_text(encoding="utf-8", errors="replace")[:8192]
        except OSError:
            return file_path.stem
        if ext in (".html", ".htm"):
            soup = BeautifulSoup(snippet, "lxml")
            h1 = soup.find("h1")
            if h1:
                t = truncate_single_line(h1.get_text(" "), 120)
                if t:
                    return t
            if soup.title:
                t = truncate_single_line(soup.title.get_text(" "), 120)
                if t:
                    return t
        else:
            for line in snippet.splitlines():
                s = line.strip()
                if s.startswith("# "):
                    return truncate_single_line(s[2:].strip(), 120)
        return truncate_single_line(file_path.stem.replace("_", " ").replace("-", " "), 120)

    def _scan_local_courses(self) -> tuple[list[_LocalCourse], dict[str, _LocalMaterial]]:
        root = self._safe_local_root()
        if root is None:
            return [], {}

        courses: list[_LocalCourse] = []
        materials_by_id: dict[str, _LocalMaterial] = {}

        for course_dir in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if course_dir.name.startswith("."):
                continue
            if not self._is_within_root(course_dir, root):
                continue
            resolved_course = course_dir.resolve()
            if not resolved_course.is_dir():
                continue

            raw_slug = _slugify(course_dir.name, "course")
            course_id = f"local-{raw_slug}" if raw_slug.isdigit() or raw_slug.startswith("c") else raw_slug
            cmeta = self._read_json_meta(course_dir / "course.json", root)
            course_title = str(cmeta.get("title") or course_dir.name.replace("_", " ").replace("-", " ")).strip()
            course_subtitle = str(cmeta.get("subtitle") or "Офлайн курс EDU").strip()

            lessons: list[_LocalLesson] = []
            # Subdirectories -> lessons
            sub_dirs = [
                p
                for p in sorted(resolved_course.iterdir(), key=lambda p: p.name.lower())
                if not p.name.startswith(".")
                and self._is_within_root(p, root)
                and p.resolve().is_dir()
            ]
            # Direct material files inside course_dir -> implicit lesson 1
            direct_files = [
                p
                for p in sorted(resolved_course.iterdir(), key=lambda p: p.name.lower())
                if not p.name.startswith(".")
                and self._is_within_root(p, root)
                and p.resolve().is_file()
                and p.suffix.lower() in _SUPPORTED_LOCAL_EXTS
            ]

            order = 1
            for ldir in sub_dirs:
                if _is_excluded_name(ldir.name):
                    continue
                lmeta = self._read_json_meta(ldir / "lesson.json", root)
                lesson_slug = _slugify(ldir.name, f"lesson{order}")
                lesson_id = f"local-{raw_slug}-{lesson_slug}"
                lesson_title = str(lmeta.get("title") or ldir.name.replace("_", " ").replace("-", " ")).strip()
                module_name = str(lmeta.get("module") or "").strip()

                lesson = _LocalLesson(id=lesson_id, title=lesson_title, module=module_name, order=order)
                for fpath in sorted(ldir.resolve().iterdir(), key=lambda p: p.name.lower()):
                    if fpath.name.startswith(".") or not self._is_within_root(fpath, root):
                        continue
                    if not fpath.resolve().is_file() or fpath.suffix.lower() not in _SUPPORTED_LOCAL_EXTS:
                        continue
                    if _is_excluded_name(fpath.stem):
                        continue
                    fslug = _slugify(fpath.stem, "step")
                    mat_id = f"local-{raw_slug}-{lesson_slug}-{fslug}"
                    mat_title = self._peek_local_title(fpath)
                    if _EXCLUDED_TITLE_RE.search(mat_title) and _is_excluded_name(fpath.stem):
                        continue
                    mat = _LocalMaterial(
                        id=mat_id,
                        course_id=course_id,
                        course_title=course_title,
                        lesson_id=lesson_id,
                        lesson_title=lesson_title,
                        module=module_name,
                        title=mat_title,
                        kind="theory",
                        path=fpath.resolve(),
                    )
                    lesson.materials.append(mat)
                    materials_by_id[mat_id] = mat

                if lesson.materials:
                    lessons.append(lesson)
                    order += 1

            if direct_files:
                lesson_id = f"local-{raw_slug}-main"
                lesson = _LocalLesson(id=lesson_id, title="Урок 1", module="", order=order)
                for fpath in direct_files:
                    if _is_excluded_name(fpath.stem):
                        continue
                    fslug = _slugify(fpath.stem, "step")
                    mat_id = f"local-{raw_slug}-main-{fslug}"
                    mat_title = self._peek_local_title(fpath)
                    mat = _LocalMaterial(
                        id=mat_id,
                        course_id=course_id,
                        course_title=course_title,
                        lesson_id=lesson_id,
                        lesson_title=lesson.title,
                        module="",
                        title=mat_title,
                        kind="theory",
                        path=fpath.resolve(),
                    )
                    lesson.materials.append(mat)
                    materials_by_id[mat_id] = mat
                if lesson.materials:
                    lessons.append(lesson)

            if lessons:
                courses.append(
                    _LocalCourse(
                        id=course_id,
                        title=course_title,
                        subtitle=course_subtitle,
                        lessons=lessons,
                    )
                )

        return courses, materials_by_id

    # ------------------------------------------------------------------
    # Online EDU HTML parsers (NO tasks/problems)
    # ------------------------------------------------------------------

    def _parse_online_courses_html(self, html_text: str) -> list[dict[str, Any]]:
        soup = BeautifulSoup(html_text or "", "lxml")
        seen: dict[str, dict[str, Any]] = {}
        for link in soup.find_all("a", href=True):
            href = str(link.get("href") or "").strip()
            if _is_excluded_url(href):
                continue
            parsed = urlparse(href)
            m = _COURSE_LINK_RE.match(parsed.path)
            if not m:
                continue
            cid = m.group(1)
            title = truncate_single_line(link.get_text(" "), 120)
            if not title or len(title) < 2:
                continue
            if _EXCLUDED_TITLE_RE.search(title) and "курс" not in title.lower() and "course" not in title.lower():
                continue
            if cid in seen:
                continue
            subtitle = ""
            container = link.find_parent(["div", "tr", "li"])
            if container is not None:
                desc = container.select_one(".edu-course-description, .course-description, p")
                if desc is not None:
                    subtitle = truncate_single_line(desc.get_text(" "), 140)
            entry = {
                "id": cid,
                "title": title,
                "subtitle": subtitle,
                "lessons_count": 0,
                "materials_count": 0,
                "source": "online",
                "cached_on_rpi": False,
            }
            seen[cid] = entry
            self._online_course_meta[cid] = {"title": title, "subtitle": subtitle}
        return list(seen.values())

    def _parse_online_lessons_html(self, course_id: str, html_text: str) -> tuple[str, list[dict[str, Any]]]:
        soup = BeautifulSoup(html_text or "", "lxml")
        course_title = self._online_course_meta.get(course_id, {}).get("title") or f"Курс #{course_id}"
        h1 = soup.find("h1")
        if h1 is not None:
            cand = truncate_single_line(h1.get_text(" "), 120)
            if cand:
                course_title = cand
                self._online_course_meta[course_id] = {
                    "title": course_title,
                    "subtitle": self._online_course_meta.get(course_id, {}).get("subtitle", ""),
                }

        lessons_map: dict[str, dict[str, Any]] = {}
        current_module = ""
        order = 1

        content = soup.select_one("#pageContent") or soup.body or soup
        for el in content.find_all(["h2", "h3", "div", "a"]):
            if el.name in ("h2", "h3"):
                mod = truncate_single_line(el.get_text(" "), 100)
                if mod and not _EXCLUDED_TITLE_RE.search(mod):
                    current_module = mod
                continue
            if el.name == "div" and any(
                cls in (el.get("class") or []) for cls in ("edu-topic-title", "edu-module-title")
            ):
                mod = truncate_single_line(el.get_text(" "), 100)
                if mod:
                    current_module = mod
                continue
            if el.name != "a" or not el.has_attr("href"):
                continue

            href = str(el.get("href") or "").strip()
            if _is_excluded_url(href):
                continue
            parsed = urlparse(href)
            m = _LESSON_LINK_RE.match(parsed.path)
            if not m:
                continue
            link_cid, lesson_num, part_num, step_num = m.groups()
            if link_cid != course_id:
                continue

            title = truncate_single_line(el.get_text(" "), 120)
            if not title or _EXCLUDED_TITLE_RE.search(title):
                continue

            lesson_id = f"c{course_id}-l{lesson_num}-{part_num}"
            if lesson_id not in lessons_map:
                lessons_map[lesson_id] = {
                    "id": lesson_id,
                    "title": title,
                    "module": current_module,
                    "order": order,
                    "materials": [],
                }
                order += 1

            step_str = step_num or "1"
            mat_id = f"{lesson_id}-s{step_str}"
            existing_ids = {mat["id"] for mat in lessons_map[lesson_id]["materials"]}
            if mat_id not in existing_ids:
                mat_title = title if step_num is None else f"{title}"
                cached = mat_id in self._material_cache
                lessons_map[lesson_id]["materials"].append(
                    {
                        "id": mat_id,
                        "lesson_id": lesson_id,
                        "title": mat_title,
                        "kind": "theory",
                        "source": "cache" if cached else "online",
                        "cached_on_rpi": cached,
                        "download_formats": list(_DOWNLOAD_FORMATS),
                    }
                )
                self._online_material_meta[mat_id] = {
                    "course_id": course_id,
                    "course_title": course_title,
                    "lesson_id": lesson_id,
                    "lesson_title": lessons_map[lesson_id]["title"],
                    "module": lessons_map[lesson_id]["module"],
                    "title": mat_title,
                }

        return course_title, list(lessons_map.values())

    # ------------------------------------------------------------------
    # Public catalog / reader / export API
    # ------------------------------------------------------------------

    async def list_courses(self) -> dict[str, Any]:
        local_courses, _ = self._scan_local_courses()
        items: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        for lc in local_courses:
            items.append(
                {
                    "id": lc.id,
                    "title": lc.title,
                    "subtitle": lc.subtitle,
                    "lessons_count": len(lc.lessons),
                    "materials_count": lc.materials_count,
                    "source": "local",
                    "cached_on_rpi": True,
                }
            )
            seen_ids.add(lc.id)

        should_fetch_online = self._config.enabled and (
            bool(self._cookies) or self._injected_client is not None
        )
        if should_fetch_online:
            url = f"{self._base_url()}/edu/courses?locale={self._config.locale}"
            try:
                resp = await self._http_get(url)
                if resp.status_code < 400:
                    for oc in self._parse_online_courses_html(resp.text):
                        if oc["id"] not in seen_ids:
                            items.append(oc)
                            seen_ids.add(oc["id"])
                elif not items:
                    raise ApiError(
                        502,
                        "CF_OFFLINE",
                        f"Codeforces вернул HTTP {resp.status_code} при загрузке курсов",
                    )
            except ApiError:
                if not items:
                    raise

        return {"ok": True, "items": items}

    async def list_lessons(self, course_id: str) -> dict[str, Any]:
        cid = (course_id or "").strip()
        if not _SAFE_ID_RE.match(cid):
            raise ApiError(400, "BAD_REQUEST", "Некорректный ID курса")

        local_courses, _ = self._scan_local_courses()
        for lc in local_courses:
            if lc.id == cid:
                return {
                    "ok": True,
                    "course_id": lc.id,
                    "course_title": lc.title,
                    "items": [
                        {
                            "id": lesson.id,
                            "title": lesson.title,
                            "module": lesson.module,
                            "order": lesson.order,
                            "materials": [
                                {
                                    "id": mat.id,
                                    "lesson_id": mat.lesson_id,
                                    "title": mat.title,
                                    "kind": mat.kind,
                                    "source": "local",
                                    "cached_on_rpi": True,
                                    "download_formats": list(_DOWNLOAD_FORMATS),
                                }
                                for mat in lesson.materials
                            ],
                        }
                        for lesson in lc.lessons
                    ],
                }

        if not cid.isdigit():
            raise ApiError(404, "NOT_FOUND", f"Курс '{cid}' не найден")

        url = f"{self._base_url()}/edu/course/{cid}?locale={self._config.locale}"
        resp = await self._http_get(url)
        if resp.status_code == 404:
            raise ApiError(404, "NOT_FOUND", f"Курс EDU #{cid} не найден")
        if resp.status_code >= 400:
            raise ApiError(502, "CF_OFFLINE", f"Ошибка загрузки курса EDU #{cid} (HTTP {resp.status_code})")

        course_title, lessons = self._parse_online_lessons_html(cid, resp.text)
        return {
            "ok": True,
            "course_id": cid,
            "course_title": course_title,
            "items": lessons,
        }

    async def _load_material(self, material_id: str) -> _CachedMaterial:
        mid = (material_id or "").strip()
        if not _SAFE_ID_RE.match(mid):
            raise ApiError(400, "BAD_REQUEST", "Некорректный ID материала")

        # 1. Local offline EDU file (always read fresh and re-verify sandbox boundary)
        root = self._safe_local_root()
        if root is not None:
            _, materials_by_id = self._scan_local_courses()
            local_mat = materials_by_id.get(mid)
            if local_mat is not None:
                if not self._is_within_root(local_mat.path, root):
                    raise ApiError(403, "PATH_DENIED", "Доступ к файлу за пределами local_edu_dir запрещён")
                raw = local_mat.path.read_text(encoding="utf-8", errors="replace")
                ext = local_mat.path.suffix.lower()
                if ext in (".html", ".htm"):
                    extracted_title, text = _render_html_to_eink_text(raw, self._math_mode())
                else:
                    extracted_title, text = _render_markdown_to_eink_text(raw, self._math_mode())
                final_title = extracted_title or local_mat.title
                mat = _CachedMaterial(
                    fetched_at=time.monotonic(),
                    id=local_mat.id,
                    course_id=local_mat.course_id,
                    course_title=local_mat.course_title,
                    lesson_id=local_mat.lesson_id,
                    lesson_title=local_mat.lesson_title,
                    module=local_mat.module,
                    title=final_title,
                    text=text,
                    source="local",
                    cached_on_rpi=True,
                )
                self._material_cache[mid] = mat
                for fmt in _DOWNLOAD_FORMATS:
                    self._export_cache.pop((mid, fmt), None)
                return mat

        # 2. Cached online material
        cached = self._material_cache.get(mid)
        if cached is not None and cached.source != "local":
            return cached

        # 3. Online CF EDU theory step
        m = _ONLINE_MATERIAL_RE.match(mid)
        if not m:
            raise ApiError(404, "NOT_FOUND", f"Материал '{mid}' не найден")

        cid, lesson_num, part_num, step_num = m.groups()
        step_path = f"/{step_num}" if step_num else ""
        url = (
            f"{self._base_url()}/edu/course/{cid}/lesson/{lesson_num}/{part_num}"
            f"{step_path}?locale={self._config.locale}"
        )
        resp = await self._http_get(url)
        if resp.status_code == 404:
            raise ApiError(404, "NOT_FOUND", f"Материал '{mid}' не найден на Codeforces EDU")
        if resp.status_code >= 400:
            raise ApiError(502, "CF_OFFLINE", f"Ошибка загрузки материала EDU (HTTP {resp.status_code})")

        meta = self._online_material_meta.get(mid, {})
        extracted_title, text = _render_html_to_eink_text(resp.text, self._math_mode())
        if not text:
            raise ApiError(500, "PARSE_ERROR", "Не удалось извлечь текст учебного материала")

        lesson_id = meta.get("lesson_id") or f"c{cid}-l{lesson_num}-{part_num}"
        mat = _CachedMaterial(
            fetched_at=time.monotonic(),
            id=mid,
            course_id=meta.get("course_id") or cid,
            course_title=meta.get("course_title") or self._online_course_meta.get(cid, {}).get("title") or f"Курс #{cid}",
            lesson_id=lesson_id,
            lesson_title=meta.get("lesson_title") or extracted_title or f"Урок {lesson_num}.{part_num}",
            module=meta.get("module") or "",
            title=extracted_title or meta.get("title") or f"Конспект {lesson_num}.{part_num}",
            text=text,
            source="online",
            cached_on_rpi=True,
        )
        self._material_cache[mid] = mat
        for fmt in _DOWNLOAD_FORMATS:
            self._export_cache.pop((mid, fmt), None)
        return mat

    async def get_material_page(
        self,
        material_id: str,
        *,
        page: int = 0,
        page_chars: int = 1800,
    ) -> dict[str, Any]:
        page = max(0, int(page))
        page_chars = max(400, min(4000, int(page_chars)))
        mat = await self._load_material(material_id)
        pages = paginate_text(mat.text, page_chars)
        total_pages = len(pages)
        clamped = min(page, total_pages - 1)

        return {
            "ok": True,
            "id": mat.id,
            "course_id": mat.course_id,
            "course_title": mat.course_title,
            "lesson_id": mat.lesson_id,
            "lesson_title": mat.lesson_title,
            "module": mat.module,
            "title": mat.title,
            "page": clamped,
            "total_pages": total_pages,
            "page_chars": page_chars,
            "text": pages[clamped],
            "cached_on_rpi": mat.cached_on_rpi,
            "download_formats": list(_DOWNLOAD_FORMATS),
        }

    async def export_material(
        self,
        material_id: str,
        *,
        fmt: str = "epub",
    ) -> tuple[str, str, bytes]:
        norm_fmt = (fmt or "epub").strip().lower()
        if norm_fmt not in _DOWNLOAD_FORMATS:
            raise ApiError(415, "UNSUPPORTED_FORMAT", f"Неподдерживаемый формат экспорта: {norm_fmt}")

        mat = await self._load_material(material_id)
        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "_", mat.id)
        filename = f"cf_{safe_id}.{norm_fmt}"
        content_type = (
            "application/epub+zip" if norm_fmt == "epub" else "text/plain; charset=utf-8"
        )

        export_key = (mat.id, norm_fmt)
        cached = self._export_cache.get(export_key)
        if cached is not None:
            return cached[0], content_type, cached[1]

        if norm_fmt == "txt":
            header_lines = [mat.title]
            meta_line = " — ".join(p for p in (mat.course_title, mat.module, mat.lesson_title) if p)
            if meta_line:
                header_lines.append(meta_line)
            body = "\n".join(header_lines) + "\n\n" + mat.text + "\n"
            data = body.encode("utf-8")
        else:
            author = " · ".join(p for p in ("Codeforces EDU", mat.course_title) if p)
            data = build_epub_bytes(
                title=mat.title,
                text=mat.text,
                author=author,
                identifier=f"urn:x4c-cf-edu:{mat.id}",
            )

        self._export_cache[export_key] = (filename, data)
        return filename, content_type, data
