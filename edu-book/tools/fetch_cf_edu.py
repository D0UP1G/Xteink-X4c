#!/usr/bin/env python3
"""Codeforces EDU Theory Fetcher & Asset Filler (zero-bypass, user-session only).

Supports two clean workflows:

1. Direct authenticated fetch using your existing Codeforces cookies or
   rpi-hub session file (`~/.local/share/x4c-rpi-hub/cf_session.json`):
     python3 edu-book/tools/fetch_cf_edu.py --cookie-header "JSESSIONID=...; 39ce7=..."
     python3 edu-book/tools/fetch_cf_edu.py --session-file ~/.local/share/x4c-rpi-hub/cf_session.json

2. Fill CORS-blocked CDN images / attached slide PDFs after running
   `edu-book/tools/browser_export_cf_edu.js` in Chrome/Firefox DevTools:
     python3 edu-book/tools/fetch_cf_edu.py --fill-images edu-book/data/cf_edu_raw_dump.json

STRICT SAFETY: Detects Cloudflare / CAPTCHA / HTTP 403/429 challenges and
aborts cleanly with instructions to use `browser_export_cf_edu.js`. Never
attempts to bypass any access control or anti-bot gate.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

_TOOLS_DIR = Path(__file__).resolve().parent
_EDU_BOOK_ROOT = _TOOLS_DIR.parent
_SRC_DIR = _EDU_BOOK_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

import cf_parser  # noqa: E402
import corpus_builder  # noqa: E402

DEFAULT_SESSION_FILE = Path.home() / ".local" / "share" / "x4c-rpi-hub" / "cf_session.json"
DEFAULT_OUTPUT_DUMP = _EDU_BOOK_ROOT / "data" / "cf_edu_raw_dump.json"
DEFAULT_ASSETS_DIR = _EDU_BOOK_ROOT / "data" / "assets"
DEFAULT_BASE_URL = "https://codeforces.com"

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru,en;q=0.8",
}

_CHALLENGE_MARKERS = (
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


class ChallengeDetectedError(RuntimeError):
    """Raised when Codeforces/Cloudflare returns a security challenge or 403/429 gate."""


class AuthenticationRequiredError(RuntimeError):
    """Raised when Codeforces redirects to /enter because session cookies are missing or expired."""


_ENTER_FORM_RE = re.compile(r"""id\s*=\s*["']enterForm["']""", re.IGNORECASE)


def is_login_redirect(final_url: str, body: str = "") -> bool:
    """Detect silent HTTP 200 redirect to /enter login page when cookies are invalid/expired."""
    path = (urlparse(final_url or "").path or "").lower().rstrip("/")
    if path == "/enter" or path.startswith("/enter/"):
        return True
    if body and _ENTER_FORM_RE.search(body):
        return True
    return False


def _step_sort_tuple(url: str) -> tuple[int, int]:
    """Return numeric `(part_num, step_num)` for canonical step dedupe & numeric sorting."""
    ids = cf_parser.extract_codeforces_ids_from_url(url)
    p = int(ids["part_num"]) if ids.get("part_num", "").isdigit() else 999999
    s = int(ids["step_num"]) if ids.get("step_num", "").isdigit() else 0
    return (p, s)


def detect_cf_challenge(
    status_code: int,
    headers: httpx.Headers | dict[str, str],
    body: str,
) -> bool:
    """Strictly detect Cloudflare / CAPTCHA / rate-limit gates without bypassing."""
    hdr_lower = {k.lower(): str(v).lower() for k, v in headers.items()}
    if hdr_lower.get("cf-mitigated") == "challenge":
        return True
    if status_code in (403, 429, 503):
        return True
    body_lower = (body or "").lower()
    if any(marker in body_lower for marker in _CHALLENGE_MARKERS):
        return True
    if 'name="captcha"' in body_lower or "name='captcha'" in body_lower:
        return True
    return False


def parse_cookie_header(cookie_header: str) -> dict[str, str]:
    """Parse a standard HTTP `Cookie` header string into `{name: value}`."""
    cookies: dict[str, str] = {}
    if not cookie_header:
        return cookies
    for chunk in cookie_header.split(";"):
        part = chunk.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        clean_name = name.strip()
        clean_value = value.strip()
        if len(clean_value) >= 2 and clean_value[0] == '"' and clean_value[-1] == '"':
            clean_value = clean_value[1:-1]
        if clean_name:
            cookies[clean_name] = clean_value
    return cookies


def load_cookies(
    *,
    cookie_header: str = "",
    session_file: Path | None = None,
) -> dict[str, str]:
    """Load Codeforces cookies from CLI header and/or rpi-hub session JSON file."""
    cookies: dict[str, str] = {}
    if session_file is not None and session_file.is_file():
        try:
            raw = json.loads(session_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw_ck = raw.get("cookies") if isinstance(raw.get("cookies"), dict) else raw
                if isinstance(raw_ck, dict):
                    for k, v in raw_ck.items():
                        if isinstance(v, str) and str(k).strip():
                            cookies[str(k).strip()] = v.strip()
        except Exception as exc:
            print(f"[warn] Could not read session file {session_file}: {exc}", file=sys.stderr)
    if cookie_header:
        cookies.update(parse_cookie_header(cookie_header))
    return cookies


def _build_cookie_str(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if k)


def _strip_and_wrap_html(raw_html: str, base_url: str) -> tuple[str, list[str], list[dict[str, str]], list[str]]:
    """Keep pristine #pageContent + <title> (raw LaTeX untouched) and collect asset URLs."""
    soup = BeautifulSoup(raw_html or "", cf_parser._BS4_PARSER)
    title = soup.title.get_text(" ").strip() if soup.title else ""
    page = soup.select_one("#pageContent") or soup.body or soup

    # Remove noisy comments/chrome outside theory content while keeping raw text/LaTeX intact
    for sel in (
        ".comments",
        "#comments",
        ".comment-table",
        ".new-comments-box",
        ".comments-container",
        "#sidebar",
        "#header",
        "#footer",
        ".second-level-menu",
        ".problem-statement",
        ".sample-tests",
        ".edu-practice",
        ".eduPractice",
        ".standings",
    ):
        for el in list(page.select(sel)):
            el.decompose()

    # Collect content images
    image_urls: list[str] = []
    seen_imgs: set[str] = set()
    scopes = page.select("._EduResourceTextStudyFrame_content, .ttypography, .edu-theory") or [page]
    for scope in scopes:
        for img in scope.find_all("img"):
            raw_src = str(img.get("src") or img.get("data-src") or img.get("data-original") or "").strip()
            if not raw_src or raw_src.startswith("data:"):
                continue
            abs_url = cf_parser.normalize_cf_url(raw_src, base_url, keep_locale=True)
            if not abs_url or abs_url in seen_imgs:
                continue
            if cf_parser._is_ui_icon_image(abs_url, img):
                continue
            seen_imgs.add(abs_url)
            image_urls.append(abs_url)

    # Collect attached slide PDFs (`._EduFiles_file a` & `.pdf`/`.pptx`)
    file_refs: list[dict[str, str]] = []
    seen_files: set[str] = set()
    for link in page.find_all("a", href=True):
        href = str(link.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        abs_url = cf_parser.normalize_cf_url(href, base_url, keep_locale=True)
        if not abs_url or abs_url in seen_files:
            continue
        link_text = re.sub(r"\s+", " ", link.get_text(" ")).strip()
        in_edu_files = link.find_parent(class_=re.compile(r"_EduFiles_file")) is not None
        is_slide_ext = any(
            urlparse(abs_url).path.lower().endswith(ext) or link_text.lower().endswith(ext)
            for ext in (".pdf", ".pptx", ".ppt", ".key")
        )
        if not in_edu_files and not is_slide_ext:
            continue
        seen_files.add(abs_url)
        fname = link_text or Path(urlparse(abs_url).path).name or "slides.pdf"
        file_refs.append({"url": abs_url, "filename": fname})

    # Collect subtitle tracks
    track_urls: list[str] = []
    for tr in page.find_all("track", src=True):
        src = str(tr.get("src") or "").strip()
        if src:
            abs_u = cf_parser.normalize_cf_url(src, base_url, keep_locale=True)
            if abs_u and abs_u not in track_urls:
                track_urls.append(abs_u)

    esc_title = title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    inner_html = page.decode_contents() if hasattr(page, "decode_contents") else str(page)
    wrapped = (
        f'<!DOCTYPE html><html><head><meta charset="utf-8"><title>{esc_title}</title></head>'
        f'<body><div id="pageContent">{inner_html}</div></body></html>'
    )
    return wrapped, image_urls, file_refs, track_urls


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _make_client(client: httpx.Client | None, timeout: float = 30.0) -> tuple[httpx.Client, bool]:
    if client is not None:
        return client, False
    return (
        httpx.Client(
            headers=dict(_DEFAULT_HEADERS),
            timeout=timeout,
            follow_redirects=True,
        ),
        True,
    )


def _get_guarded(
    client: httpx.Client,
    url: str,
    *,
    cookies: dict[str, str],
    base_host: str,
    expect_binary: bool = False,
) -> httpx.Response:
    hdrs = dict(_DEFAULT_HEADERS)
    req_host = (urlparse(url).hostname or "").lower()
    if cookies and (req_host == base_host or req_host.endswith("." + base_host)):
        hdrs["Cookie"] = _build_cookie_str(cookies)
    if expect_binary:
        hdrs["Accept"] = "*/*"
    resp = client.get(url, headers=hdrs)
    final_url = str(resp.url)
    if not expect_binary and is_login_redirect(final_url, resp.text):
        raise AuthenticationRequiredError(
            f"Not logged in / session expired (redirected to /enter on {url}). "
            "Refresh your Codeforces cookies or use `edu-book/tools/browser_export_cf_edu.js` in your logged-in browser."
        )
    if expect_binary and is_login_redirect(final_url):
        raise AuthenticationRequiredError(
            f"Not logged in / session expired (asset {url} redirected to /enter)."
        )
    if not expect_binary and detect_cf_challenge(resp.status_code, resp.headers, resp.text):
        raise ChallengeDetectedError(
            f"Codeforces/Cloudflare gate detected on {url} (HTTP {resp.status_code}). "
            "Use your logged-in browser with `edu-book/tools/browser_export_cf_edu.js` instead."
        )
    if expect_binary and resp.status_code in (403, 429, 503):
        # For binary assets, check if response is actually HTML challenge
        ctype = (resp.headers.get("content-type") or "").lower()
        snippet = resp.text[:1024] if "text/html" in ctype else ""
        if detect_cf_challenge(resp.status_code, resp.headers, snippet):
            raise ChallengeDetectedError(
                f"Codeforces/Cloudflare gate detected on asset {url} (HTTP {resp.status_code})."
            )
    resp.raise_for_status()
    return resp


def _save_asset_to_disk(raw_bytes: bytes, url: str, content_type: str, assets_dir: Path) -> str:
    images_dir = assets_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    sha = hashlib.sha256(raw_bytes).hexdigest()
    ext, _ = corpus_builder._guess_image_ext(url, mime_type=content_type, raw_bytes=raw_bytes)
    filename = f"img_{sha[:12]}{ext}"
    dest = images_dir / filename
    if not dest.exists():
        dest.write_bytes(raw_bytes)
    return f"assets/images/{filename}"


def fetch_edu_dump(
    *,
    cookies: dict[str, str],
    output_path: Path = DEFAULT_OUTPUT_DUMP,
    course_ids: list[str] | None = None,
    locale: str = "ru",
    delay_sec: float = 0.45,
    base_url: str = DEFAULT_BASE_URL,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Fetch all Codeforces EDU theory courses, steps, diagrams, and slide PDFs."""
    target_ids = [str(c).strip() for c in (course_ids or ["2", "3"]) if str(c).strip()]
    base_host = (urlparse(base_url).hostname or "codeforces.com").lower()
    fallback_by_id = {c["id"]: c for c in cf_parser.KNOWN_EDU_COURSES}

    http_client, should_close = _make_client(client)
    try:
        dump: dict[str, Any] = {
            "schema_version": "1.0",
            "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "exporter": "fetch_cf_edu.py",
            "locale": locale,
            "base_url": base_url.rstrip("/"),
            "courses": [],
            "steps": [],
            "images": {},
            "files": [],
            "subtitles": {},
            "missing_image_urls": [],
            "missing_file_urls": [],
        }

        step_tasks: list[dict[str, Any]] = []
        seen_step_urls: set[str] = set()

        for cid in target_ids:
            fb_course = fallback_by_id.get(cid)
            c_url = f"{base_url.rstrip('/')}/edu/course/{cid}"
            print(f"[fetch] Course {cid}: {c_url}?locale={locale}")
            resp = _get_guarded(
                http_client,
                f"{c_url}?locale={locale}",
                cookies=cookies,
                base_host=base_host,
            )
            wrapped_course, _, _, _ = _strip_and_wrap_html(resp.text, base_url)
            syl = cf_parser.parse_course_syllabus(cid, resp.text, base_url=base_url, course_url=c_url)
            course_title = (
                syl.title
                if not syl.title.startswith("Курс #")
                else (fb_course["title"] if fb_course else syl.title)
            )
            dump["courses"].append(
                {
                    "id": cid,
                    "title": course_title,
                    "subtitle": syl.subtitle,
                    "url": c_url,
                    "html": wrapped_course,
                }
            )

            # Collect dynamically discovered steps grouped by lesson_num
            disc_by_lnum: dict[str, dict[str, Any]] = {}
            disc_order: list[str] = []
            for topic in syl.topics:
                for lesson in topic.lessons:
                    lnum = lesson.lesson_num
                    if not lnum:
                        continue
                    if lnum not in disc_by_lnum:
                        disc_order.append(lnum)
                        disc_by_lnum[lnum] = {
                            "title": topic.title or lesson.title,
                            "step_urls": [],
                        }
                    for sref in lesson.steps:
                        if sref.url not in disc_by_lnum[lnum]["step_urls"]:
                            disc_by_lnum[lnum]["step_urls"].append(sref.url)

            # Merge with canonical order from KNOWN_EDU_COURSES so none of the 44 steps are missed
            ordered_lnums: list[str] = []
            if fb_course:
                ordered_lnums.extend(ls["lesson_num"] for ls in fb_course["lessons"])
            for ln in disc_order:
                if ln not in ordered_lnums:
                    ordered_lnums.append(ln)

            fb_lessons_map = (
                {ls["lesson_num"]: ls for ls in fb_course["lessons"]} if fb_course else {}
            )

            for lnum in ordered_lnums:
                fb_ls = fb_lessons_map.get(lnum)
                disc_ls = disc_by_lnum.get(lnum)
                topic_title = (
                    (disc_ls["title"] if disc_ls and not disc_ls["title"].startswith("Урок ") else "")
                    or (fb_ls["title"] if fb_ls else "")
                    or f"Урок {lnum}"
                )
                urls_by_tuple: dict[tuple[int, int], str] = {}
                covered_parts: set[int] = set()
                if disc_ls:
                    for u in disc_ls["step_urls"]:
                        st = _step_sort_tuple(u)
                        urls_by_tuple.setdefault(st, u)
                        if st[0] < 999999:
                            covered_parts.add(st[0])
                if fb_ls:
                    for s_idx in range(1, int(fb_ls["steps"]) + 1):
                        if s_idx in covered_parts:
                            continue
                        cand = f"{base_url.rstrip('/')}/edu/course/{cid}/lesson/{lnum}/{s_idx}"
                        urls_by_tuple.setdefault((s_idx, 0), cand)

                urls = [urls_by_tuple[k] for k in sorted(urls_by_tuple.keys())]

                for idx, step_url in enumerate(urls, start=1):
                    if step_url in seen_step_urls:
                        continue
                    seen_step_urls.add(step_url)
                    step_tasks.append(
                        {
                            "course_id": cid,
                            "course_title": course_title,
                            "lesson_num": lnum,
                            "topic_title": topic_title,
                            "lesson_title": topic_title,
                            "step_number": idx,
                            "url": step_url,
                        }
                    )

            if delay_sec > 0:
                time.sleep(delay_sec)

        print(f"[fetch] Discovered {len(step_tasks)} theory steps (practice excluded).")

        all_images: list[str] = []
        seen_imgs: set[str] = set()
        all_files: dict[str, dict[str, str]] = {}
        all_tracks: list[tuple[str, str]] = []

        for idx, task in enumerate(step_tasks, start=1):
            step_url = task["url"]
            print(f"[{idx}/{len(step_tasks)}] {task['topic_title']} #{task['step_number']} ({step_url})")
            resp = _get_guarded(
                http_client,
                f"{step_url}?locale={locale}",
                cookies=cookies,
                base_host=base_host,
            )
            wrapped, img_urls, file_refs, track_urls = _strip_and_wrap_html(resp.text, base_url)
            dump["steps"].append(
                {
                    "url": step_url,
                    "course_id": task["course_id"],
                    "course_title": task["course_title"],
                    "lesson_num": task["lesson_num"],
                    "topic_title": task["topic_title"],
                    "lesson_title": task["lesson_title"],
                    "step_number": task["step_number"],
                    "order": task["step_number"],
                    "html": wrapped,
                }
            )
            for u in img_urls:
                if u not in seen_imgs:
                    seen_imgs.add(u)
                    all_images.append(u)
            for fr in file_refs:
                if fr["url"] not in all_files:
                    all_files[fr["url"]] = {**fr, "step_url": step_url}
            for tu in track_urls:
                all_tracks.append((step_url, tu))

            if delay_sec > 0:
                time.sleep(delay_sec)

        # Download content images
        print(f"[fetch] Downloading {len(all_images)} content images...")
        for img_url in all_images:
            try:
                iresp = _get_guarded(
                    http_client,
                    img_url,
                    cookies=cookies,
                    base_host=base_host,
                    expect_binary=True,
                )
                ctype = (iresp.headers.get("content-type") or "image/png").split(";", 1)[0].strip()
                dump["images"][img_url] = {
                    "data_b64": base64.b64encode(iresp.content).decode("ascii"),
                    "content_type": ctype,
                }
            except ChallengeDetectedError:
                raise
            except Exception as exc:
                print(f"[warn] Failed to download image {img_url}: {exc}", file=sys.stderr)
                dump["missing_image_urls"].append(img_url)
            if delay_sec > 0:
                time.sleep(min(delay_sec, 0.15))

        # Download attached slide PDFs
        print(f"[fetch] Downloading {len(all_files)} attached files/PDFs...")
        for fr in all_files.values():
            try:
                fresp = _get_guarded(
                    http_client,
                    fr["url"],
                    cookies=cookies,
                    base_host=base_host,
                    expect_binary=True,
                )
                ctype = (fresp.headers.get("content-type") or "application/pdf").split(";", 1)[0].strip()
                dump["files"].append(
                    {
                        "url": fr["url"],
                        "filename": fr["filename"],
                        "step_url": fr["step_url"],
                        "content_type": ctype,
                        "data_b64": base64.b64encode(fresp.content).decode("ascii"),
                    }
                )
            except ChallengeDetectedError:
                raise
            except Exception as exc:
                print(f"[warn] Failed to download file {fr['url']}: {exc}", file=sys.stderr)
                dump["missing_file_urls"].append(fr)
            if delay_sec > 0:
                time.sleep(min(delay_sec, 0.25))

        # Download subtitle tracks
        for step_url, track_url in all_tracks:
            try:
                tresp = _get_guarded(
                    http_client,
                    track_url,
                    cookies=cookies,
                    base_host=base_host,
                )
                if tresp.text.strip():
                    dump["subtitles"][step_url] = tresp.text
            except ChallengeDetectedError:
                raise
            except Exception as exc:
                print(f"[warn] Failed to download subtitle track {track_url}: {exc}", file=sys.stderr)

        _atomic_write_json(output_path, dump)
        print(
            f"[fetch] Saved raw dump -> {output_path} "
            f"({len(dump['courses'])} courses, {len(dump['steps'])} steps, "
            f"{len(dump['images'])} images, {len(dump['files'])} files)"
        )
        return dump
    finally:
        if should_close:
            http_client.close()


def fill_missing_assets(
    dump_path: Path,
    *,
    assets_dir: Path = DEFAULT_ASSETS_DIR,
    cookies: dict[str, str] | None = None,
    delay_sec: float = 0.15,
    base_url: str = DEFAULT_BASE_URL,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Download `missing_image_urls`, `missing_file_urls`, and any uncached step images into dump + assets/."""
    dump = json.loads(dump_path.read_text(encoding="utf-8"))
    images_dict: dict[str, Any] = dump.setdefault("images", {})
    files_list: list[dict[str, Any]] = dump.setdefault("files", [])
    existing_file_urls = {str(f.get("url") or "") for f in files_list if isinstance(f, dict)}
    base_host = (urlparse(base_url).hostname or "codeforces.com").lower()
    ck = cookies or {}

    # Gather missing images from explicit list + scanning step HTMLs
    pending_images: list[str] = []
    seen_pending_img: set[str] = set()
    for u in dump.get("missing_image_urls") or []:
        nu = cf_parser.normalize_cf_url(str(u), base_url, keep_locale=True)
        if nu and nu not in images_dict and nu not in seen_pending_img:
            seen_pending_img.add(nu)
            pending_images.append(nu)

    pending_files: list[dict[str, str]] = []
    seen_pending_file: set[str] = set()
    for item in dump.get("missing_file_urls") or []:
        if isinstance(item, str):
            item = {"url": item, "filename": Path(urlparse(item).path).name or "slides.pdf", "step_url": ""}
        if isinstance(item, dict) and item.get("url"):
            nu = cf_parser.normalize_cf_url(str(item["url"]), base_url, keep_locale=True)
            if nu and nu not in existing_file_urls and nu not in seen_pending_file:
                seen_pending_file.add(nu)
                pending_files.append(
                    {
                        "url": nu,
                        "filename": str(item.get("filename") or Path(urlparse(nu).path).name or "slides.pdf"),
                        "step_url": str(item.get("step_url") or ""),
                    }
                )

    for step in dump.get("steps") or []:
        if not isinstance(step, dict) or not step.get("html"):
            continue
        _, img_urls, file_refs, _ = _strip_and_wrap_html(str(step["html"]), base_url)
        for u in img_urls:
            if u not in images_dict and u not in seen_pending_img:
                seen_pending_img.add(u)
                pending_images.append(u)
        for fr in file_refs:
            if fr["url"] not in existing_file_urls and fr["url"] not in seen_pending_file:
                seen_pending_file.add(fr["url"])
                pending_files.append({**fr, "step_url": str(step.get("url") or "")})

    http_client, should_close = _make_client(client)
    still_missing_images: list[str] = []
    still_missing_files: list[dict[str, str]] = []
    fetched_images = 0
    fetched_files = 0

    try:
        print(f"[fill-images] Pending images: {len(pending_images)}, pending files: {len(pending_files)}")
        for img_url in pending_images:
            try:
                resp = _get_guarded(
                    http_client,
                    img_url,
                    cookies=ck,
                    base_host=base_host,
                    expect_binary=True,
                )
                ctype = (resp.headers.get("content-type") or "image/png").split(";", 1)[0].strip()
                rel_path = _save_asset_to_disk(resp.content, img_url, ctype, assets_dir)
                images_dict[img_url] = {
                    "data_b64": base64.b64encode(resp.content).decode("ascii"),
                    "content_type": ctype,
                    "local_path": rel_path,
                }
                fetched_images += 1
            except ChallengeDetectedError:
                raise
            except Exception as exc:
                print(f"[warn] Could not fill image {img_url}: {exc}", file=sys.stderr)
                still_missing_images.append(img_url)
            if delay_sec > 0:
                time.sleep(delay_sec)

        for fr in pending_files:
            try:
                resp = _get_guarded(
                    http_client,
                    fr["url"],
                    cookies=ck,
                    base_host=base_host,
                    expect_binary=True,
                )
                ctype = (resp.headers.get("content-type") or "application/pdf").split(";", 1)[0].strip()
                files_list.append(
                    {
                        "url": fr["url"],
                        "filename": fr["filename"],
                        "step_url": fr["step_url"],
                        "content_type": ctype,
                        "data_b64": base64.b64encode(resp.content).decode("ascii"),
                    }
                )
                fetched_files += 1
            except ChallengeDetectedError:
                raise
            except Exception as exc:
                print(f"[warn] Could not fill file {fr['url']}: {exc}", file=sys.stderr)
                still_missing_files.append(fr)
            if delay_sec > 0:
                time.sleep(delay_sec)

        dump["missing_image_urls"] = still_missing_images
        dump["missing_file_urls"] = still_missing_files
        _atomic_write_json(dump_path, dump)
        print(
            f"[fill-images] Updated {dump_path}: filled {fetched_images} images "
            f"({len(still_missing_images)} remaining), {fetched_files} files ({len(still_missing_files)} remaining)."
        )
        return dump
    finally:
        if should_close:
            http_client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch Codeforces EDU theory dump via user session cookies or fill missing CDN images."
    )
    parser.add_argument(
        "--fill-images",
        metavar="DUMP_JSON",
        default="",
        help="Fill missing_image_urls / missing_file_urls in an existing browser-exported dump JSON.",
    )
    parser.add_argument(
        "--cookie-header",
        default="",
        help='Codeforces Cookie header string (e.g. "JSESSIONID=...; 39ce7=...").',
    )
    parser.add_argument(
        "--session-file",
        default=str(DEFAULT_SESSION_FILE),
        help=f"Path to rpi-hub cf_session.json (default: {DEFAULT_SESSION_FILE}).",
    )
    parser.add_argument(
        "--output",
        "-o",
        default=str(DEFAULT_OUTPUT_DUMP),
        help=f"Output raw dump JSON path for direct fetch mode (default: {DEFAULT_OUTPUT_DUMP}).",
    )
    parser.add_argument(
        "--assets-dir",
        default=str(DEFAULT_ASSETS_DIR),
        help=f"Assets directory for --fill-images mode (default: {DEFAULT_ASSETS_DIR}).",
    )
    parser.add_argument(
        "--courses",
        default="2,3",
        help="Comma-separated Codeforces EDU course IDs to fetch (default: 2,3).",
    )
    parser.add_argument(
        "--locale",
        default="ru",
        help="Codeforces locale query parameter (default: ru).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.45,
        help="Polite delay in seconds between requests (default: 0.45).",
    )
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help=f"Codeforces base URL (default: {DEFAULT_BASE_URL}).",
    )
    parser.add_argument(
        "--build-corpus",
        action="store_true",
        help="Immediately run corpus_builder.py after fetching/filling assets.",
    )
    args = parser.parse_args(argv)

    session_path = Path(args.session_file).expanduser() if args.session_file else None
    cookies = load_cookies(cookie_header=args.cookie_header, session_file=session_path)

    try:
        if args.fill_images:
            dump_path = Path(args.fill_images)
            dump = fill_missing_assets(
                dump_path,
                assets_dir=Path(args.assets_dir),
                cookies=cookies,
                delay_sec=min(args.delay, 0.2),
                base_url=args.base_url,
            )
            corpus_input_base = dump_path.parent
        else:
            if not cookies:
                print(
                    "[error] No Codeforces cookies supplied. Pass --cookie-header or ensure "
                    f"{session_path} exists, OR export directly from your logged-in browser via "
                    "edu-book/tools/browser_export_cf_edu.js.",
                    file=sys.stderr,
                )
                return 1
            out_path = Path(args.output)
            course_ids = [c.strip() for c in args.courses.split(",") if c.strip()]
            dump = fetch_edu_dump(
                cookies=cookies,
                output_path=out_path,
                course_ids=course_ids,
                locale=args.locale,
                delay_sec=args.delay,
                base_url=args.base_url,
            )
            corpus_input_base = out_path.parent

        if args.build_corpus:
            out_dir = Path(args.assets_dir).parent
            _, report = corpus_builder.build_corpus_from_dump(
                dump,
                output_dir=out_dir,
                base_dir=corpus_input_base,
                base_url=args.base_url,
                write_files=True,
            )
            print(corpus_builder.format_coverage_report(report))
        return 0
    except AuthenticationRequiredError as exc:
        print(f"[AUTH REQUIRED] {exc}", file=sys.stderr)
        return 3
    except ChallengeDetectedError as exc:
        print(f"[BLOCKED] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
