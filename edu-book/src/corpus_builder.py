"""Canonical corpus builder for Codeforces EDU theory materials.

Ingests a raw browser dump (JSON bundle or directory containing courses,
lesson overviews, theory step HTML pages, downloaded images, and subtitles/
transcripts) and produces:

1. Deterministic canonical JSON corpus (`edu-book/data/corpus.json`)
2. Deduplicated local image assets (`edu-book/data/assets/images/`)
3. Detailed coverage & QA report (`edu-book/data/coverage_report.json` + stdout)
4. Optional `local_edu_dir` Markdown export compatible with `rpi-hub`'s
   `CodeforcesEduService` (`course.json`, `lesson.json`, clean `.md` files).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import io
import json
import mimetypes
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup, NavigableString, Tag

try:
    from . import cf_parser
except ImportError:
    import cf_parser

_LOCAL_EXCLUDED_TOKENS = {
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

_MIME_TO_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
    "image/bmp": ".bmp",
}

_DATA_URI_RE = re.compile(r"^data:([^;,]+)?(;base64)?,(.*)$", re.DOTALL | re.IGNORECASE)


def _guess_image_ext(url: str, mime_type: str = "", raw_bytes: bytes = b"") -> tuple[str, str]:
    """Infer canonical (extension, mime_type) from magic bytes, MIME, or URL."""
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return ".gif", "image/gif"
    if raw_bytes.startswith(b"RIFF") and raw_bytes[8:12] == b"WEBP":
        return ".webp", "image/webp"
    if raw_bytes.lstrip().startswith((b"<svg", b"<?xml")) and b"<svg" in raw_bytes[:512].lower():
        return ".svg", "image/svg+xml"

    mt = (mime_type or "").split(";", 1)[0].strip().lower()
    if mt in _MIME_TO_EXT:
        return _MIME_TO_EXT[mt], mt

    path = urlparse(url or "").path.lower()
    for ext, mtype in (
        (".png", "image/png"),
        (".jpg", "image/jpeg"),
        (".jpeg", "image/jpeg"),
        (".gif", "image/gif"),
        (".webp", "image/webp"),
        (".svg", "image/svg+xml"),
        (".bmp", "image/bmp"),
    ):
        if path.endswith(ext):
            return (".jpg" if ext == ".jpeg" else ext), mtype

    guessed, _ = mimetypes.guess_type(url or "")
    if guessed and guessed in _MIME_TO_EXT:
        return _MIME_TO_EXT[guessed], guessed
    return ".png", "image/png"


def _resolve_maybe_file(value: Any, base_dir: Path | None) -> str:
    """Resolve an inline string or local path to text content."""
    if not value:
        return ""
    if isinstance(value, Path):
        return value.read_text(encoding="utf-8", errors="replace") if value.is_file() else ""
    if isinstance(value, str):
        # Quick heuristic: only treat as path if single line without angle brackets
        if "\n" not in value and "<" not in value and len(value) < 512:
            cand = Path(value)
            if not cand.is_absolute() and base_dir is not None:
                cand = base_dir / cand
            if cand.is_file():
                return cand.read_text(encoding="utf-8", errors="replace")
        return value
    return ""


def _ingest_images(
    raw_images: Any,
    *,
    assets_root: Path,
    base_dir: Path | None,
    base_url: str,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Save/deduplicate dumped images to `<assets_root>/images/` and return (url->rel_path, manifest)."""
    images_dir = assets_root / "images"
    images_dir.mkdir(parents=True, exist_ok=True)

    url_to_rel: dict[str, str] = {}
    manifest_by_sha: dict[str, dict[str, Any]] = {}
    manifest: list[dict[str, Any]] = []

    entries: list[tuple[str, Any]] = []
    if isinstance(raw_images, dict):
        entries = list(raw_images.items())
    elif isinstance(raw_images, list):
        for item in raw_images:
            if isinstance(item, dict) and item.get("url"):
                entries.append((str(item["url"]), item))

    for raw_url, payload in entries:
        norm_url = cf_parser.normalize_cf_url(str(raw_url), base_url, keep_locale=True)
        raw_bytes: bytes | None = None
        mime_type = ""

        if isinstance(payload, bytes):
            raw_bytes = payload
        elif isinstance(payload, str):
            m = _DATA_URI_RE.match(payload.strip())
            if m:
                mime_type = (m.group(1) or "").strip()
                is_b64 = bool(m.group(2))
                body = m.group(3)
                try:
                    raw_bytes = base64.b64decode(body) if is_b64 else body.encode("utf-8")
                except Exception:
                    raw_bytes = None
            else:
                src_path = Path(payload)
                if not src_path.is_absolute() and base_dir is not None:
                    src_path = base_dir / src_path
                if src_path.is_file():
                    raw_bytes = src_path.read_bytes()
        elif isinstance(payload, dict):
            mime_type = str(payload.get("content_type") or payload.get("mime_type") or "")
            if payload.get("data_b64"):
                b64_str = str(payload["data_b64"])
                m = _DATA_URI_RE.match(b64_str.strip())
                if m:
                    mime_type = mime_type or (m.group(1) or "")
                    b64_str = m.group(3)
                try:
                    raw_bytes = base64.b64decode(b64_str)
                except Exception:
                    raw_bytes = None
            elif payload.get("path"):
                src_path = Path(str(payload["path"]))
                if not src_path.is_absolute() and base_dir is not None:
                    src_path = base_dir / src_path
                if src_path.is_file():
                    raw_bytes = src_path.read_bytes()

        if not raw_bytes:
            continue

        sha = hashlib.sha256(raw_bytes).hexdigest()
        ext, final_mime = _guess_image_ext(norm_url, mime_type=mime_type, raw_bytes=raw_bytes)
        img_id = f"img_{sha[:12]}"
        filename = f"{img_id}{ext}"
        rel_path = f"assets/images/{filename}"
        dest = images_dir / filename
        if not dest.exists():
            dest.write_bytes(raw_bytes)

        url_to_rel[str(raw_url)] = rel_path
        url_to_rel[norm_url] = rel_path

        if sha not in manifest_by_sha:
            record = {
                "id": img_id,
                "url": norm_url,
                "local_path": rel_path,
                "mime_type": final_mime,
                "sha256": sha,
                "bytes": len(raw_bytes),
            }
            manifest_by_sha[sha] = record
            manifest.append(record)

    manifest.sort(key=lambda r: r["id"])
    return url_to_rel, manifest


# ---------------------------------------------------------------------------
# Attached PDF Slides Ingestion & Text Extraction (pypdf / pdftotext)
# ---------------------------------------------------------------------------


def _extract_pdf_pages_text(pdf_bytes: bytes) -> list[str]:
    """Extract per-page text from PDF bytes via pypdf (primary) or pdftotext (fallback)."""
    pages: list[str] = []
    # Primary: pypdf
    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(io.BytesIO(pdf_bytes))
        for page in reader.pages:
            txt = page.extract_text() or ""
            pages.append(txt)
        if any(p.strip() for p in pages):
            return pages
    except Exception:
        pass

    # Fallback: poppler pdftotext CLI
    pdftotext_bin = shutil.which("pdftotext")
    if pdftotext_bin:
        try:
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=True) as tmp_pdf:
                tmp_pdf.write(pdf_bytes)
                tmp_pdf.flush()
                proc = subprocess.run(
                    [pdftotext_bin, "-enc", "UTF-8", tmp_pdf.name, "-"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout:
                    return proc.stdout.split("\f")
        except Exception:
            pass

    return pages


def extract_pdf_slides_html(
    pdf_bytes: bytes,
    *,
    filename: str = "",
    language: str = "ru",
) -> tuple[str, int]:
    """Convert a lecture slide deck PDF into clean, Expat-valid XHTML callout content.

    Returns ``(xhtml_fragment, non_empty_slide_count)``.
    """
    raw_pages = _extract_pdf_pages_text(pdf_bytes)
    if not raw_pages:
        return "", 0

    is_en = language == "en"
    slide_word = "Slide" if is_en else "Слайд"
    title_label = (
        f"Presentation Slides: {filename}" if (is_en and filename)
        else (f"Материалы презентации: {filename}" if filename else ("Presentation Slides" if is_en else "Материалы презентации"))
    )

    blocks: list[str] = [
        '<div class="callout slides-content">',
        f"<h4>{html.escape(title_label, quote=False)}</h4>",
    ]
    non_empty_slides = 0

    for page_idx, raw_page in enumerate(raw_pages, start=1):
        lines = [
            re.sub(r"\s+", " ", ln.replace("\xa0", " ")).strip()
            for ln in (raw_page or "").splitlines()
        ]
        # Strip empty lines and isolated slide page numbers like "3" or "3 / 24"
        clean_lines = [
            ln
            for ln in lines
            if ln and not re.match(r"^\d{1,3}(?:\s*/\s*\d{1,3})?$", ln)
        ]
        if not clean_lines:
            continue

        non_empty_slides += 1
        slide_heading = clean_lines[0]
        body_lines = clean_lines[1:]

        if len(slide_heading) <= 120:
            blocks.append(
                f"<p><strong>{slide_word} {page_idx}. {html.escape(slide_heading, quote=False)}</strong></p>"
            )
        else:
            blocks.append(f"<p><strong>{slide_word} {page_idx}</strong></p>")
            body_lines = [slide_heading] + body_lines

        bullet_buf: list[str] = []
        para_buf: list[str] = []

        def _flush_para() -> None:
            nonlocal para_buf
            if para_buf:
                merged = " ".join(para_buf).strip()
                if merged:
                    blocks.append(f"<p>{html.escape(merged, quote=False)}</p>")
                para_buf = []

        def _flush_bullets() -> None:
            nonlocal bullet_buf
            if bullet_buf:
                items = "".join(f"<li>{html.escape(b, quote=False)}</li>" for b in bullet_buf)
                blocks.append(f"<ul>{items}</ul>")
                bullet_buf = []

        for ln in body_lines:
            m_bullet = re.match(r"^(?:[•◦▪▫–—*-])\s+(.+)$", ln)
            if m_bullet:
                _flush_para()
                bullet_buf.append(m_bullet.group(1).strip())
            else:
                _flush_bullets()
                para_buf.append(ln)

        _flush_bullets()
        _flush_para()

    if non_empty_slides == 0:
        return "", 0

    blocks.append("</div>")
    return "\n".join(blocks), non_empty_slides


def _ingest_files(
    raw_files: Any,
    *,
    assets_root: Path,
    base_dir: Path | None,
    base_url: str,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Save dumped attachment files (e.g., PDF slides) into `<assets_root>/files/`.

    Returns ``(lookup_by_key, file_manifest)`` where `lookup_by_key` indexes each
    file by normalized URL, raw URL, filename, step_url, and step_id.
    """
    files_dir = assets_root / "files"
    entries: list[dict[str, Any]] = []
    if isinstance(raw_files, list):
        entries = [item for item in raw_files if isinstance(item, dict)]
    elif isinstance(raw_files, dict):
        for k, v in raw_files.items():
            if isinstance(v, dict):
                item = dict(v)
                item.setdefault("url", str(k))
                entries.append(item)
            else:
                entries.append({"url": str(k), "data_b64": v if isinstance(v, str) else "", "raw_bytes": v if isinstance(v, bytes) else None})

    lookup: dict[str, dict[str, Any]] = {}
    manifest: list[dict[str, Any]] = []
    seen_sha: set[str] = set()

    for item in entries:
        raw_url = str(item.get("url") or "").strip()
        norm_url = cf_parser.normalize_cf_url(raw_url, base_url, keep_locale=True) if raw_url else ""
        filename = str(item.get("filename") or "").strip()
        if not filename and norm_url:
            filename = Path(urlparse(norm_url).path).name
        if not filename:
            filename = "slides.pdf"

        raw_bytes: bytes | None = None
        if isinstance(item.get("raw_bytes"), bytes):
            raw_bytes = item["raw_bytes"]
        elif item.get("data_b64"):
            b64_str = str(item["data_b64"]).strip()
            m = _DATA_URI_RE.match(b64_str)
            if m:
                b64_str = m.group(3)
            try:
                raw_bytes = base64.b64decode(b64_str)
            except Exception:
                raw_bytes = None
        elif item.get("path"):
            src = Path(str(item["path"]))
            if not src.is_absolute() and base_dir is not None:
                src = base_dir / src
            if src.is_file():
                raw_bytes = src.read_bytes()

        if not raw_bytes:
            continue

        files_dir.mkdir(parents=True, exist_ok=True)
        sha = hashlib.sha256(raw_bytes).hexdigest()
        ext = Path(filename).suffix.lower() or (".pdf" if raw_bytes.startswith(b"%PDF") else ".bin")
        safe_stem = cf_parser.transliterate_slug(Path(filename).stem, fallback=f"file-{sha[:8]}", max_len=40)
        stored_name = f"{safe_stem}_{sha[:8]}{ext}"
        rel_path = f"assets/files/{stored_name}"
        dest = files_dir / stored_name
        if not dest.exists():
            dest.write_bytes(raw_bytes)

        record = {
            "id": f"file_{sha[:12]}",
            "url": norm_url or raw_url,
            "filename": filename,
            "local_path": rel_path,
            "sha256": sha,
            "bytes": len(raw_bytes),
            "is_pdf": ext == ".pdf" or raw_bytes.startswith(b"%PDF"),
            "_bytes": raw_bytes,
        }
        if sha not in seen_sha:
            seen_sha.add(sha)
            manifest.append({k: v for k, v in record.items() if k != "_bytes"})

        for key in (
            raw_url,
            norm_url,
            filename,
            filename.lower(),
            str(item.get("step_url") or ""),
            cf_parser.normalize_cf_url(str(item.get("step_url") or ""), base_url) if item.get("step_url") else "",
            str(item.get("step_id") or ""),
        ):
            if key:
                lookup[key] = record

    manifest.sort(key=lambda r: r["id"])
    return lookup, manifest


def _lookup_subtitles(
    step_entry: dict[str, Any],
    *,
    canonical_url: str,
    step_id: str,
    subtitles_index: dict[str, Any],
    base_dir: Path | None,
    base_url: str,
) -> tuple[Any, str]:
    """Find matching subtitles/transcript for a step from inline fields or global dump map."""
    raw_sub = step_entry.get("subtitles") or step_entry.get("transcript")
    fmt = str(step_entry.get("subtitles_format") or "auto")

    if raw_sub is None and subtitles_index:
        candidate_keys = [
            step_entry.get("url"),
            canonical_url,
            step_id,
            step_entry.get("video_url"),
        ]
        for key in candidate_keys:
            if not key:
                continue
            k_str = str(key)
            if k_str in subtitles_index:
                raw_sub = subtitles_index[k_str]
                break
            norm_k = cf_parser.normalize_cf_url(k_str, base_url)
            if norm_k in subtitles_index:
                raw_sub = subtitles_index[norm_k]
                break

    if raw_sub is None:
        return None, "auto"

    if isinstance(raw_sub, dict):
        # Could be wrapper {content/path, format} OR raw JSON transcript (events/segments)
        if any(k in raw_sub for k in ("events", "segments", "cues", "transcript")):
            return raw_sub, "json"
        fmt = str(raw_sub.get("format") or fmt)
        if raw_sub.get("content") is not None:
            return raw_sub["content"], fmt
        if raw_sub.get("path"):
            p = Path(str(raw_sub["path"]))
            if not p.is_absolute() and base_dir is not None:
                p = base_dir / p
            if p.is_file():
                ext = p.suffix.lower().lstrip(".")
                if ext in ("vtt", "srt", "json"):
                    fmt = ext
                return p.read_text(encoding="utf-8", errors="replace"), fmt
        return None, fmt

    if isinstance(raw_sub, list):
        return raw_sub, "json"

    if isinstance(raw_sub, str):
        resolved = _resolve_maybe_file(raw_sub, base_dir)
        if resolved != raw_sub:
            ext = Path(raw_sub).suffix.lower().lstrip(".")
            if ext in ("vtt", "srt", "json"):
                fmt = ext
        return resolved, fmt

    return None, fmt


def load_raw_dump(input_path: Path) -> tuple[dict[str, Any], Path]:
    """Load a raw browser dump from a JSON file or directory."""
    resolved = input_path.resolve()
    if resolved.is_dir():
        for name in ("dump.json", "raw_dump.json", "manifest.json", "edu_dump.json"):
            cand = resolved / name
            if cand.is_file():
                return json.loads(cand.read_text(encoding="utf-8")), resolved
        # Fallback: first .json file in directory
        json_files = sorted(resolved.glob("*.json"))
        if not json_files:
            raise FileNotFoundError(f"No JSON dump manifest found in {resolved}")
        return json.loads(json_files[0].read_text(encoding="utf-8")), resolved

    if not resolved.is_file():
        raise FileNotFoundError(f"Raw dump not found: {resolved}")
    return json.loads(resolved.read_text(encoding="utf-8")), resolved.parent


def build_corpus_from_dump(
    raw_dump: dict[str, Any],
    *,
    output_dir: Path,
    base_dir: Path | None = None,
    base_url: str = "https://codeforces.com",
    write_files: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Transform a raw Codeforces EDU dump dict into canonical `corpus` + `coverage_report`.

    When `write_files=True`, writes `corpus.json`, `coverage_report.json`, and
    deduplicated images under `<output_dir>/assets/images/`.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    assets_root = output_dir / "assets"
    assets_root.mkdir(parents=True, exist_ok=True)

    # 1. Ingest images & attached files (e.g. PDF slides)
    image_map, image_manifest = _ingest_images(
        raw_dump.get("images") or {},
        assets_root=assets_root,
        base_dir=base_dir,
        base_url=base_url,
    )
    files_lookup, file_manifest = _ingest_files(
        raw_dump.get("files") or [],
        assets_root=assets_root,
        base_dir=base_dir,
        base_url=base_url,
    )

    # 2. Build normalized subtitles index
    raw_subs = raw_dump.get("subtitles") or raw_dump.get("transcripts") or {}
    subtitles_index: dict[str, Any] = {}
    if isinstance(raw_subs, dict):
        for k, v in raw_subs.items():
            subtitles_index[str(k)] = v
            if str(k).startswith(("http://", "https://", "/")):
                subtitles_index[cf_parser.normalize_cf_url(str(k), base_url)] = v

    # 3. Parse course catalog & course syllabi
    courses_meta: dict[str, dict[str, Any]] = {}
    course_order_list: list[str] = []
    syllabus_step_lookup: dict[str, dict[str, Any]] = {}  # canonical_url -> hierarchy hints
    syllabus_lesson_lookup: dict[tuple[str, str], dict[str, Any]] = {}  # (cid, lnum) -> topic/lesson info
    expected_syllabus_urls: set[str] = set()

    def _ensure_course(cid: str, title: str = "", subtitle: str = "", url: str = "") -> dict[str, Any]:
        cid_s = str(cid)
        if cid_s not in courses_meta:
            course_order_list.append(cid_s)
            courses_meta[cid_s] = {
                "id": cid_s,
                "title": title or cf_parser.CANONICAL_COURSE_TITLES.get(cid_s) or f"Курс #{cid_s}",
                "subtitle": subtitle,
                "url": cf_parser.normalize_cf_url(url or f"/edu/course/{cid_s}", base_url),
                "order": len(course_order_list),
                "has_syllabus": False,
                "topics_order": [],
                "topics": {},
            }
        else:
            if title and courses_meta[cid_s]["title"].startswith("Курс #"):
                courses_meta[cid_s]["title"] = title
            if subtitle and not courses_meta[cid_s]["subtitle"]:
                courses_meta[cid_s]["subtitle"] = subtitle
        return courses_meta[cid_s]

    if raw_dump.get("courses_html"):
        c_html = _resolve_maybe_file(raw_dump["courses_html"], base_dir)
        for entry in cf_parser.parse_courses_catalog(c_html, base_url=base_url):
            _ensure_course(entry.id, title=entry.title, subtitle=entry.subtitle, url=entry.url)

    for c_item in raw_dump.get("courses") or []:
        if not isinstance(c_item, dict):
            continue
        cid = str(c_item.get("id") or cf_parser.extract_codeforces_ids_from_url(str(c_item.get("url") or "")).get("course_id") or "")
        if not cid:
            continue
        c_html = _resolve_maybe_file(c_item.get("html") or c_item.get("syllabus_html") or c_item.get("html_path"), base_dir)
        c_url = str(c_item.get("url") or f"/edu/course/{cid}")
        if c_html:
            syl = cf_parser.parse_course_syllabus(cid, c_html, base_url=base_url, course_url=c_url)
            cm = _ensure_course(
                cid,
                title=str(c_item.get("title") or syl.title),
                subtitle=str(c_item.get("subtitle") or syl.subtitle),
                url=syl.url,
            )
            cm["has_syllabus"] = True
            for topic in syl.topics:
                if topic.id not in cm["topics"]:
                    cm["topics_order"].append(topic.id)
                    cm["topics"][topic.id] = {
                        "id": topic.id,
                        "slug": topic.slug,
                        "title": topic.title,
                        "description": topic.description,
                        "url": topic.url,
                        "order": len(cm["topics_order"]),
                        "lessons_order": [],
                        "lessons": {},
                    }
                tdict = cm["topics"][topic.id]
                for lesson in topic.lessons:
                    if lesson.id not in tdict["lessons"]:
                        tdict["lessons_order"].append(lesson.id)
                        tdict["lessons"][lesson.id] = {
                            "id": lesson.id,
                            "slug": lesson.slug,
                            "title": lesson.title,
                            "url": lesson.url,
                            "order": len(tdict["lessons_order"]),
                            "steps": [],
                        }
                    if lesson.lesson_num:
                        syllabus_lesson_lookup[(cid, lesson.lesson_num)] = {
                            "course_id": cid,
                            "course_title": cm["title"],
                            "topic_id": topic.id,
                            "topic_title": topic.title,
                            "lesson_id": lesson.id,
                            "lesson_title": lesson.title,
                        }
                    for s_idx, sref in enumerate(lesson.steps, start=1):
                        expected_syllabus_urls.add(sref.url)
                        syllabus_step_lookup[sref.url] = {
                            "course_id": cid,
                            "course_title": cm["title"],
                            "topic_id": topic.id,
                            "topic_title": topic.title,
                            "lesson_id": lesson.id,
                            "lesson_title": lesson.title,
                            "step_number": sref.step_number,
                            "title": sref.title,
                            "order": s_idx,
                        }
        else:
            _ensure_course(
                cid,
                title=str(c_item.get("title") or ""),
                subtitle=str(c_item.get("subtitle") or ""),
                url=c_url,
            )

    # 3b. Parse optional lesson overview HTML pages (/edu/course/<cid>/lesson/<lid>)
    for l_item in raw_dump.get("lessons") or []:
        if not isinstance(l_item, dict):
            continue
        l_url = str(l_item.get("url") or "")
        ids = cf_parser.extract_codeforces_ids_from_url(l_url)
        cid = str(l_item.get("course_id") or ids.get("course_id") or "")
        lnum = str(l_item.get("lesson_num") or ids.get("lesson_num") or "")
        if not cid or not lnum:
            continue
        l_html = _resolve_maybe_file(l_item.get("html") or l_item.get("html_path"), base_dir)
        cm = _ensure_course(cid)

        existing_info = syllabus_lesson_lookup.get((cid, lnum))
        if l_html:
            ltitle, ldesc, srefs = cf_parser.parse_lesson_overview(
                cid, lnum, l_html, base_url=base_url, lesson_url=l_url
            )
            ltitle = str(l_item.get("title") or ltitle)
        else:
            ltitle = str(l_item.get("title") or f"Урок {lnum}")
            ldesc = str(l_item.get("description") or "")
            srefs = []

        if existing_info:
            tid = existing_info["topic_id"]
            lid = existing_info["lesson_id"]
            tdict = cm["topics"][tid]
            if ldesc and not tdict["description"]:
                tdict["description"] = ldesc
            ldict = tdict["lessons"][lid]
            if ltitle and ldict["title"].startswith("Урок "):
                ldict["title"] = ltitle
        else:
            tid = f"c{cid}-t{lnum}"
            lid = f"c{cid}-l{lnum}"
            topic_title = str(l_item.get("topic_title") or l_item.get("module") or ltitle)
            if tid not in cm["topics"]:
                cm["topics_order"].append(tid)
                cm["topics"][tid] = {
                    "id": tid,
                    "slug": cf_parser.transliterate_slug(topic_title, fallback=tid),
                    "title": topic_title,
                    "description": ldesc,
                    "url": cf_parser.normalize_cf_url(l_url or f"/edu/course/{cid}/lesson/{lnum}", base_url),
                    "order": len(cm["topics_order"]),
                    "lessons_order": [],
                    "lessons": {},
                }
            tdict = cm["topics"][tid]
            if lid not in tdict["lessons"]:
                tdict["lessons_order"].append(lid)
                tdict["lessons"][lid] = {
                    "id": lid,
                    "slug": cf_parser.transliterate_slug(ltitle, fallback=lid),
                    "title": ltitle,
                    "url": cf_parser.normalize_cf_url(l_url or f"/edu/course/{cid}/lesson/{lnum}", base_url),
                    "order": len(tdict["lessons_order"]),
                    "steps": [],
                }
            syllabus_lesson_lookup[(cid, lnum)] = {
                "course_id": cid,
                "course_title": cm["title"],
                "topic_id": tid,
                "topic_title": tdict["title"],
                "lesson_id": lid,
                "lesson_title": tdict["lessons"][lid]["title"],
            }

        for s_idx, sref in enumerate(srefs, start=1):
            expected_syllabus_urls.add(sref.url)
            if sref.url not in syllabus_step_lookup:
                info = syllabus_lesson_lookup[(cid, lnum)]
                syllabus_step_lookup[sref.url] = {
                    **info,
                    "step_number": sref.step_number,
                    "title": sref.title,
                    "order": s_idx,
                }

    # 4. Collect step entries (support both `steps: [...]` and `pages: {url: html}` / `[...]`)
    raw_steps: list[dict[str, Any]] = []
    if isinstance(raw_dump.get("steps"), list):
        raw_steps.extend(s for s in raw_dump["steps"] if isinstance(s, dict))
    pages = raw_dump.get("pages")
    if isinstance(pages, dict):
        for purl, phtml in pages.items():
            raw_steps.append({"url": str(purl), "html": phtml})
    elif isinstance(pages, list):
        raw_steps.extend(p for p in pages if isinstance(p, dict))

    # 5. Parse each theory step, strictly filtering out practice/problem/standings pages
    seen_step_urls: set[str] = set()
    seen_step_ids: set[str] = set()
    excluded_pages: list[dict[str, str]] = []
    parsed_steps: list[cf_parser.StepDocument] = []
    extracted_pdf_files = 0
    extracted_pdf_slides = 0

    for idx, entry in enumerate(raw_steps):
        raw_url = str(entry.get("url") or "").strip()
        canonical_url = cf_parser.normalize_cf_url(raw_url, base_url) if raw_url else ""
        step_html = _resolve_maybe_file(entry.get("html") or entry.get("html_path"), base_dir)

        if cf_parser.is_practice_or_problem_page(canonical_url or raw_url, step_html):
            excluded_pages.append(
                {
                    "url": canonical_url or raw_url,
                    "reason": "practice_or_problem_page",
                }
            )
            continue

        if canonical_url and canonical_url in seen_step_urls:
            continue
        if canonical_url:
            seen_step_urls.add(canonical_url)

        url_ids = cf_parser.extract_codeforces_ids_from_url(canonical_url)
        syl_hint = syllabus_step_lookup.get(canonical_url, {})
        cid = str(entry.get("course_id") or syl_hint.get("course_id") or url_ids.get("course_id") or "0")
        lnum = str(entry.get("lesson_num") or url_ids.get("lesson_num") or "1")
        lesson_hint = syllabus_lesson_lookup.get((cid, lnum), {})

        cm = _ensure_course(cid, title=str(entry.get("course_title") or syl_hint.get("course_title") or ""))

        topic_title = str(
            entry.get("topic_title")
            or entry.get("module")
            or syl_hint.get("topic_title")
            or lesson_hint.get("topic_title")
            or ""
        )
        topic_id = str(
            entry.get("topic_id")
            or syl_hint.get("topic_id")
            or lesson_hint.get("topic_id")
            or (f"c{cid}-t{cf_parser.transliterate_slug(topic_title, lnum, 24)}" if topic_title else f"c{cid}-t{lnum}")
        )
        lesson_title = str(
            entry.get("lesson_title")
            or syl_hint.get("lesson_title")
            or lesson_hint.get("lesson_title")
            or topic_title
            or ""
        )
        lesson_id = str(
            entry.get("lesson_id")
            or syl_hint.get("lesson_id")
            or lesson_hint.get("lesson_id")
            or f"c{cid}-l{lnum}"
        )

        pnum = url_ids.get("part_num")
        snum = url_ids.get("step_num")
        raw_step_num = entry.get("step_number") or syl_hint.get("step_number") or (int(snum) if snum else (int(pnum) if pnum else idx + 1))
        step_number = int(raw_step_num)
        step_order = int(entry.get("order") or syl_hint.get("order") or step_number)

        tentative_step_id = (
            f"c{cid}-l{lnum}-p{pnum}-s{snum}"
            if (snum and pnum)
            else (f"c{cid}-l{lnum}-s{pnum}" if pnum else f"c{cid}-l{lnum}-s{step_number}")
        )
        sub_content, sub_fmt = _lookup_subtitles(
            entry,
            canonical_url=canonical_url,
            step_id=tentative_step_id,
            subtitles_index=subtitles_index,
            base_dir=base_dir,
            base_url=base_url,
        )

        doc = cf_parser.parse_step_page(
            step_html,
            url=canonical_url,
            course_id=cid,
            course_title=cm["title"],
            topic_id=topic_id,
            topic_title=topic_title,
            lesson_id=lesson_id,
            lesson_title=lesson_title,
            step_number=step_number,
            title_hint=str(entry.get("title") or syl_hint.get("title") or ""),
            base_url=base_url,
            image_map=image_map,
            subtitles_content=sub_content,
            subtitles_format=sub_fmt,
            order=step_order,
        )

        # Ensure globally unique step ID even if synthetic URLs collide
        if doc.id in seen_step_ids:
            suffix = 2
            while f"{doc.id}-{suffix}" in seen_step_ids:
                suffix += 1
            doc.id = f"{doc.id}-{suffix}"
        seen_step_ids.add(doc.id)

        # If a step had video subtitle URLs discovered inside HTML, check subtitles_index again!
        if not sub_content and doc.videos and subtitles_index:
            found_sub = None
            found_fmt = "auto"
            for vid in doc.videos:
                for cand in [vid.url] + [s["url"] for s in vid.subtitles]:
                    norm_cand = cf_parser.normalize_cf_url(cand, base_url)
                    if cand in subtitles_index:
                        found_sub = subtitles_index[cand]
                        found_fmt = "srt" if ".srt" in cand.lower() else ("vtt" if ".vtt" in cand.lower() else "auto")
                        break
                    if norm_cand in subtitles_index:
                        found_sub = subtitles_index[norm_cand]
                        found_fmt = "srt" if ".srt" in norm_cand.lower() else ("vtt" if ".vtt" in norm_cand.lower() else "auto")
                        break
                if found_sub is not None:
                    break
            if found_sub is not None:
                sub_text = _resolve_maybe_file(found_sub, base_dir) if isinstance(found_sub, str) else found_sub
                doc = cf_parser.parse_step_page(
                    step_html,
                    url=canonical_url,
                    course_id=cid,
                    course_title=cm["title"],
                    topic_id=topic_id,
                    topic_title=topic_title,
                    lesson_id=lesson_id,
                    lesson_title=lesson_title,
                    step_number=step_number,
                    title_hint=str(entry.get("title") or syl_hint.get("title") or ""),
                    base_url=base_url,
                    image_map=image_map,
                    subtitles_content=sub_text,
                    subtitles_format=found_fmt,
                    order=step_order,
                )

        # Attach extracted PDF slides content if the dump supplied PDF bytes for this step
        if files_lookup:
            matched_files: list[dict[str, Any]] = []
            seen_fsha: set[str] = set()
            cand_keys: list[str] = [canonical_url, raw_url, doc.id]
            for sl in doc.slides:
                cand_keys.extend([sl.url, sl.title, sl.title.lower()])
            for key in cand_keys:
                if not key:
                    continue
                rec = files_lookup.get(key)
                if rec is not None and rec["is_pdf"] and rec["sha256"] not in seen_fsha:
                    seen_fsha.add(rec["sha256"])
                    matched_files.append(rec)
            for rec in matched_files:
                slides_html, slide_cnt = extract_pdf_slides_html(
                    rec["_bytes"],
                    filename=rec["filename"],
                    language=doc.language,
                )
                if slides_html and slide_cnt > 0:
                    extracted_pdf_files += 1
                    extracted_pdf_slides += slide_cnt
                    if doc.content_kind == "video_only":
                        doc.body_html = slides_html
                        doc.content_kind = "written_and_video" if doc.videos else "written_theory"
                    else:
                        doc.body_html = f"{doc.body_html}\n{slides_html}" if doc.body_html else slides_html
                    _, new_words, new_summary = cf_parser._extract_plain_text_and_summary(doc.body_html)
                    doc.word_count = new_words
                    if new_summary:
                        doc.summary = new_summary

        parsed_steps.append(doc)

        # Attach step to its course -> topic -> lesson container
        if doc.topic_id not in cm["topics"]:
            cm["topics_order"].append(doc.topic_id)
            cm["topics"][doc.topic_id] = {
                "id": doc.topic_id,
                "slug": cf_parser.transliterate_slug(doc.topic_title, fallback=doc.topic_id),
                "title": doc.topic_title,
                "description": "",
                "url": cf_parser.normalize_cf_url(f"/edu/course/{cid}/lesson/{lnum}", base_url),
                "lesson_num": lnum,
                "order": len(cm["topics_order"]),
                "lessons_order": [],
                "lessons": {},
            }
        tdict = cm["topics"][doc.topic_id]
        if doc.lesson_id not in tdict["lessons"]:
            tdict["lessons_order"].append(doc.lesson_id)
            tdict["lessons"][doc.lesson_id] = {
                "id": doc.lesson_id,
                "slug": cf_parser.transliterate_slug(doc.lesson_title, fallback=doc.lesson_id),
                "title": doc.lesson_title,
                "url": cf_parser.normalize_cf_url(f"/edu/course/{cid}/lesson/{lnum}", base_url),
                "order": len(tdict["lessons_order"]),
                "steps": [],
            }
        tdict["lessons"][doc.lesson_id]["steps"].append(doc)

    # 6. Assemble deterministic sorted hierarchy (preserving canonical CF EDU order)
    courses_out: list[dict[str, Any]] = []
    total_topics = 0
    total_lessons = 0

    course_pos = {cid: idx for idx, cid in enumerate(course_order_list)}
    ordered_course_ids = sorted(
        course_order_list,
        key=lambda c: (cf_parser.CANONICAL_COURSE_ORDER.get(c, 9999), course_pos[c]),
    )

    for c_order, cid in enumerate(ordered_course_ids, start=1):
        cm = courses_meta[cid]
        topics_out: list[dict[str, Any]] = []
        raw_tids = list(cm["topics_order"])
        if not cm.get("has_syllabus"):
            tid_pos = {tid: idx for idx, tid in enumerate(raw_tids)}

            def _topic_sort_key(tid: str) -> tuple[int, int]:
                td = cm["topics"][tid]
                lnum_str = str(
                    td.get("lesson_num")
                    or cf_parser.extract_codeforces_ids_from_url(str(td.get("url") or "")).get("lesson_num")
                    or ""
                )
                return (
                    cf_parser.CANONICAL_LESSON_ORDER.get((cid, lnum_str), 9999),
                    tid_pos[tid],
                )

            raw_tids = sorted(raw_tids, key=_topic_sort_key)

        for t_idx, tid in enumerate(raw_tids, start=1):
            tdict = cm["topics"][tid]
            lessons_out: list[dict[str, Any]] = []
            for l_idx, lid in enumerate(tdict["lessons_order"], start=1):
                ldict = tdict["lessons"][lid]
                steps_sorted: list[cf_parser.StepDocument] = sorted(
                    ldict["steps"],
                    key=lambda s: (s.order, s.step_number, s.url, s.id),
                )
                if not steps_sorted:
                    continue
                total_lessons += 1
                lessons_out.append(
                    {
                        "id": ldict["id"],
                        "slug": ldict["slug"],
                        "title": ldict["title"],
                        "url": ldict["url"],
                        "order": len(lessons_out) + 1,
                        "steps": [s.to_dict() for s in steps_sorted],
                    }
                )
            if not lessons_out:
                continue
            total_topics += 1
            topics_out.append(
                {
                    "id": tdict["id"],
                    "slug": tdict["slug"],
                    "title": tdict["title"],
                    "description": tdict["description"],
                    "url": tdict["url"],
                    "order": len(topics_out) + 1,
                    "lessons": lessons_out,
                }
            )
        if not topics_out:
            continue
        courses_out.append(
            {
                "id": cm["id"],
                "slug": cf_parser.transliterate_slug(cm["title"], fallback=f"course-{cid}"),
                "title": cm["title"],
                "subtitle": cm["subtitle"],
                "url": cm["url"],
                "order": len(courses_out) + 1,
                "topics": topics_out,
            }
        )

    # 7. Compute coverage statistics
    written_theory_steps = sum(1 for s in parsed_steps if s.content_kind == "written_theory")
    written_and_video_steps = sum(1 for s in parsed_steps if s.content_kind == "written_and_video")
    transcribed_video_steps = sum(1 for s in parsed_steps if s.content_kind == "video_transcript")
    video_only_steps = sum(1 for s in parsed_steps if s.content_kind == "video_only")
    total_images = sum(len(s.images) for s in parsed_steps)
    missing_local_images = sum(1 for s in parsed_steps for img in s.images if not img.local_path)
    total_formulas = sum(s.formula_count for s in parsed_steps)
    total_inline_formulas = sum(s.inline_formula_count for s in parsed_steps)
    total_display_formulas = sum(s.display_formula_count for s in parsed_steps)
    total_code_blocks = sum(s.code_block_count for s in parsed_steps)
    total_spoilers = sum(s.spoiler_count for s in parsed_steps)
    total_tables = sum(s.table_count for s in parsed_steps)
    total_words = sum(s.word_count for s in parsed_steps)

    missing_syllabus_urls = sorted(u for u in expected_syllabus_urls if u not in seen_step_urls)

    stats = {
        "courses_count": len(courses_out),
        "topics_count": total_topics,
        "lessons_count": total_lessons,
        "steps_count": len(parsed_steps),
        "written_theory_steps": written_theory_steps,
        "written_and_video_steps": written_and_video_steps,
        "transcribed_video_steps": transcribed_video_steps,
        "video_only_steps": video_only_steps,
        "excluded_pages_count": len(excluded_pages),
        "total_images": total_images,
        "downloaded_unique_images": len(image_manifest),
        "missing_local_images": missing_local_images,
        "total_formulas": total_formulas,
        "inline_formulas": total_inline_formulas,
        "display_formulas": total_display_formulas,
        "total_code_blocks": total_code_blocks,
        "total_spoilers": total_spoilers,
        "total_tables": total_tables,
        "total_words": total_words,
        "extracted_pdf_files": extracted_pdf_files,
        "extracted_pdf_slides": extracted_pdf_slides,
    }

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    corpus = {
        "schema_version": "1.0",
        "generated_at": generated_at,
        "source": "codeforces-edu",
        "stats": stats,
        "courses": courses_out,
        "assets": {
            "images": image_manifest,
            "files": file_manifest,
        },
    }

    coverage_report = {
        "generated_at": generated_at,
        "stats": stats,
        "courses_breakdown": [
            {
                "id": c["id"],
                "title": c["title"],
                "topics_count": len(c["topics"]),
                "steps_count": sum(
                    len(ls["steps"]) for t in c["topics"] for ls in t["lessons"]
                ),
                "topics": [
                    {
                        "id": t["id"],
                        "title": t["title"],
                        "steps_count": sum(len(ls["steps"]) for ls in t["lessons"]),
                        "video_only_steps": sum(
                            1
                            for ls in t["lessons"]
                            for st in ls["steps"]
                            if st["content_kind"] == "video_only"
                        ),
                    }
                    for t in c["topics"]
                ],
            }
            for c in courses_out
        ],
        "excluded_pages": excluded_pages,
        "missing_syllabus_steps": missing_syllabus_urls,
        "video_only_step_ids": [s.id for s in parsed_steps if s.content_kind == "video_only"],
    }

    if write_files:
        (output_dir / "corpus.json").write_text(
            json.dumps(corpus, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (output_dir / "coverage_report.json").write_text(
            json.dumps(coverage_report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    return corpus, coverage_report


# ---------------------------------------------------------------------------
# Optional `local_edu_dir` Exporter (compatible with rpi-hub CodeforcesEduService)
# ---------------------------------------------------------------------------


def _safe_local_edu_slug(text: str, fallback: str = "item") -> str:
    """Create a filename slug guaranteed NOT to match rpi-hub's `_EXCLUDED_SEGMENTS`."""
    raw = cf_parser.transliterate_slug(text, fallback=fallback, max_len=44)
    tokens = [tok for tok in raw.split("-") if tok]
    safe_tokens = [f"{tok}x" if tok in _LOCAL_EXCLUDED_TOKENS else tok for tok in tokens]
    return "-".join(safe_tokens) or fallback


def _xhtml_fragment_to_markdown(title: str, body_html: str) -> str:
    """Convert clean StepDocument `body_html` into clean Markdown for rpi-hub local_edu_dir."""
    soup = BeautifulSoup(f"<div>{body_html}</div>", cf_parser._BS4_PARSER)
    root = soup.div or soup
    lines: list[str] = [f"# {title}", ""]

    def _inline_md(node: Tag | NavigableString) -> str:
        if isinstance(node, NavigableString):
            return str(node)
        if not isinstance(node, Tag):
            return ""
        name = node.name.lower()
        if name == "br":
            return "\n"
        if name == "code":
            return f"`{node.get_text('')}`"
        if name == "strong":
            return f"**{''.join(_inline_md(c) for c in node.children)}**"
        if name == "em":
            return f"*{''.join(_inline_md(c) for c in node.children)}*"
        if name == "img":
            alt = str(node.get("alt") or "Рисунок")
            src = str(node.get("src") or "")
            return f"![{alt}]({src})"
        return "".join(_inline_md(c) for c in node.children)

    def _walk_block(node: Tag | NavigableString, indent: str = "") -> None:
        if isinstance(node, NavigableString):
            txt = str(node).strip()
            if txt:
                lines.append(indent + txt)
                lines.append("")
            return
        if not isinstance(node, Tag):
            return
        name = node.name.lower()
        classes = set(node.get("class") or [])

        if name in ("h2", "h3", "h4"):
            level = int(name[1])
            lines.append(f"{'#' * level} {''.join(_inline_md(c) for c in node.children).strip()}")
            lines.append("")
            return
        if name == "pre":
            code_el = node.find("code")
            lang = ""
            if code_el is not None:
                for cls in code_el.get("class") or []:
                    if str(cls).startswith("language-"):
                        lang = str(cls)[9:]
                        break
            code_txt = node.get_text("")
            lines.append(f"```{lang}")
            lines.append(code_txt.rstrip("\n"))
            lines.append("```")
            lines.append("")
            return
        if name == "hr":
            lines.append("---")
            lines.append("")
            return
        if name in ("ul", "ol"):
            for idx, li in enumerate(node.find_all("li", recursive=False), start=1):
                prefix = f"{idx}. " if name == "ol" else "- "
                txt = "".join(_inline_md(c) for c in li.children).strip()
                if txt:
                    lines.append(f"{indent}{prefix}{txt}")
            lines.append("")
            return
        if name == "blockquote":
            inner_txt = "".join(_inline_md(c) for c in node.children).strip()
            for ln in inner_txt.splitlines():
                if ln.strip():
                    lines.append(f"> {ln.strip()}")
            lines.append("")
            return
        if name == "table":
            rows = node.find_all("tr")
            for r_idx, tr in enumerate(rows):
                cells = ["".join(_inline_md(c) for c in td.children).strip().replace("|", "\\|") for td in tr.find_all(["th", "td"], recursive=False)]
                if not cells:
                    continue
                lines.append("| " + " | ".join(cells) + " |")
                if r_idx == 0:
                    lines.append("| " + " | ".join("---" for _ in cells) + " |")
            lines.append("")
            return
        if name == "figure":
            img = node.find("img")
            cap = node.find("figcaption")
            if img is not None:
                lines.append(_inline_md(img))
            if cap is not None:
                lines.append(f"*{cap.get_text(' ').strip()}*")
            lines.append("")
            return
        if name == "div" and "math-display" in classes:
            lines.append(node.get_text("").strip())
            lines.append("")
            return
        if name == "div" and "callout" in classes:
            for child in node.children:
                _walk_block(child, indent=indent)
            return
        if name == "p":
            txt = "".join(_inline_md(c) for c in node.children).strip()
            if txt:
                lines.append(indent + txt)
                lines.append("")
            return
        for child in node.children:
            _walk_block(child, indent=indent)

    for child in root.children:
        _walk_block(child)

    out = "\n".join(lines)
    out = re.sub(r"\n{3,}", "\n\n", out).strip() + "\n"
    return out


def export_local_edu_dir(corpus: dict[str, Any], export_dir: Path) -> Path:
    """Export canonical corpus to `rpi-hub` `CodeforcesEduService` `local_edu_dir` layout."""
    if export_dir.exists():
        shutil.rmtree(export_dir)
    export_dir.mkdir(parents=True, exist_ok=True)

    for c_idx, course in enumerate(corpus.get("courses") or [], start=1):
        c_slug = _safe_local_edu_slug(course.get("slug") or course.get("title") or f"course-{c_idx}", f"course-{c_idx}")
        c_dir = export_dir / f"{c_idx:02d}_{c_slug}"
        c_dir.mkdir(parents=True, exist_ok=True)
        (c_dir / "course.json").write_text(
            json.dumps(
                {
                    "title": course.get("title") or f"Курс #{c_idx}",
                    "subtitle": course.get("subtitle") or "Codeforces EDU (офлайн)",
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        lesson_seq = 0
        for topic in course.get("topics") or []:
            topic_title = str(topic.get("title") or "")
            for lesson in topic.get("lessons") or []:
                lesson_seq += 1
                l_slug = _safe_local_edu_slug(
                    lesson.get("slug") or lesson.get("title") or f"lesson-{lesson_seq}",
                    f"lesson-{lesson_seq}",
                )
                l_dir = c_dir / f"{lesson_seq:02d}_{l_slug}"
                l_dir.mkdir(parents=True, exist_ok=True)
                (l_dir / "lesson.json").write_text(
                    json.dumps(
                        {
                            "title": lesson.get("title") or topic_title or f"Урок {lesson_seq}",
                            "module": topic_title,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )

                for s_idx, step in enumerate(lesson.get("steps") or [], start=1):
                    s_slug = _safe_local_edu_slug(
                        step.get("slug") or step.get("title") or f"step-{s_idx}",
                        f"step-{s_idx}",
                    )
                    md_text = _xhtml_fragment_to_markdown(
                        str(step.get("title") or f"Шаг {s_idx}"),
                        str(step.get("body_html") or ""),
                    )
                    (l_dir / f"{s_idx:02d}_{s_slug}.md").write_text(md_text, encoding="utf-8")

    return export_dir


def format_coverage_report(report: dict[str, Any]) -> str:
    """Format a concise human-readable coverage summary."""
    st = report["stats"]
    lines = [
        "=== Codeforces EDU Corpus Coverage Report ===",
        f"Courses: {st['courses_count']} | Topics: {st['topics_count']} | Lessons: {st['lessons_count']} | Steps: {st['steps_count']}",
        (
            f"Steps breakdown: written_theory={st['written_theory_steps']}, "
            f"written_and_video={st['written_and_video_steps']}, "
            f"video_transcript={st['transcribed_video_steps']}, "
            f"video_only={st['video_only_steps']}"
        ),
        (
            f"Content stats: words={st['total_words']}, formulas={st['total_formulas']} "
            f"(inline={st['inline_formulas']}, display={st['display_formulas']}), "
            f"code_blocks={st['total_code_blocks']}, spoilers={st['total_spoilers']}, "
            f"tables={st['total_tables']}, images={st['total_images']} "
            f"(unique_downloaded={st['downloaded_unique_images']}, missing_local={st['missing_local_images']})"
        ),
        f"Excluded practice/problem pages: {st['excluded_pages_count']}",
    ]
    missing = report.get("missing_syllabus_steps") or []
    if missing:
        lines.append(f"WARNING: {len(missing)} syllabus steps missing from raw dump!")
    for c in report.get("courses_breakdown") or []:
        lines.append(f"  - Course {c['id']}: {c['title']} ({c['topics_count']} topics, {c['steps_count']} steps)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build canonical Codeforces EDU corpus from raw dump.")
    parser.add_argument("--input", "-i", required=True, help="Path to raw JSON dump file or directory.")
    parser.add_argument(
        "--output-dir",
        "-o",
        default="edu-book/data",
        help="Output directory for corpus.json, coverage_report.json, and assets/ (default: edu-book/data).",
    )
    parser.add_argument(
        "--export-local-edu-dir",
        default="",
        help="Optional directory to export rpi-hub compatible local_edu_dir Markdown files.",
    )
    parser.add_argument(
        "--base-url",
        default="https://codeforces.com",
        help="Canonical base URL for resolving relative links/images.",
    )
    args = parser.parse_args(argv)

    raw_dump, dump_base_dir = load_raw_dump(Path(args.input))
    corpus, report = build_corpus_from_dump(
        raw_dump,
        output_dir=Path(args.output_dir),
        base_dir=dump_base_dir,
        base_url=args.base_url,
        write_files=True,
    )
    if args.export_local_edu_dir:
        export_local_edu_dir(corpus, Path(args.export_local_edu_dir))

    print(format_coverage_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
