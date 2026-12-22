"""Sandboxed RPi file browser, online document reader, and EPUB/TXT converter."""

from __future__ import annotations

import io
import logging
import shutil
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from bs4 import BeautifulSoup
from lxml import etree

from rpi_hub.api.deps import ApiError
from rpi_hub.config import FileRootConfig, FilesConfig
from rpi_hub.services.epub_builder import build_epub_bytes
from rpi_hub.services.paginator import normalize_text, paginate_text

logger = logging.getLogger(__name__)

_READABLE_EXTS = {"txt", "md", "epub", "fb2", "pdf", "docx"}
_NATIVE_X4C_EXTS = {"epub", "txt", "md", "xtc", "xtch", "bmp"}
_MAX_CACHE_ENTRIES = 24


def file_capabilities(ext: str) -> tuple[bool, bool, list[str]]:
    """Return (can_read_online, native_x4c, convert_formats) matching docs/protocol.md §3.5."""
    e = (ext or "").lower().lstrip(".")
    if e == "epub":
        return True, True, ["raw", "txt"]
    if e in ("txt", "md"):
        return True, True, ["raw", "epub", "txt"]
    if e in ("fb2", "pdf", "docx"):
        return True, False, ["epub", "txt", "raw"]
    if e in ("xtc", "xtch", "bmp"):
        return False, True, ["raw"]
    return False, False, ["raw"]


def decode_text_bytes(raw: bytes) -> str:
    """Decode plain text/XML bytes with UTF-8, Windows-1251, and KOI8-R auto-detection."""
    if not raw:
        return ""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", errors="replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    for enc in ("utf-8", "cp1251", "koi8-r"):
        try:
            return raw.decode(enc, errors="strict")
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_txt_or_md(path: Path) -> tuple[str, list[tuple[str, str]]]:
    text = normalize_text(decode_text_bytes(path.read_bytes()))
    return path.stem, [(path.stem, text)]


def _extract_fb2(path: Path) -> tuple[str, list[tuple[str, str]]]:
    raw = path.read_bytes()
    title = path.stem
    chapters: list[tuple[str, str]] = []

    try:
        parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True)
        root = etree.fromstring(raw, parser=parser)
        # Strip namespaces for clean matching across FictionBook 2.0 / 2.1
        for el in root.iter():
            if isinstance(el.tag, str) and "}" in el.tag:
                el.tag = el.tag.split("}", 1)[1]

        title_el = root.find(".//title-info/book-title")
        if title_el is not None and "".join(title_el.itertext()).strip():
            title = "".join(title_el.itertext()).strip()

        bodies = root.findall(".//body")
        body = bodies[0] if bodies else None
        if body is not None:
            sections = body.findall("./section")
            if not sections:
                paras = [
                    " ".join("".join(p.itertext()).split())
                    for p in body.findall(".//p")
                    if "".join(p.itertext()).strip()
                ]
                if paras:
                    chapters.append((title, "\n\n".join(paras)))
            else:
                for idx, sec in enumerate(sections, start=1):
                    sec_title_el = sec.find("./title")
                    sec_title = (
                        " ".join("".join(sec_title_el.itertext()).split())
                        if sec_title_el is not None
                        else f"Глава {idx}"
                    )
                    # Collect paragraphs & nested section headings in document order
                    blocks: list[str] = []
                    for node in sec.iter():
                        if node.tag == "title" and node is sec_title_el:
                            continue
                        if node.tag in ("p", "subtitle", "v", "text-author"):
                            txt = " ".join("".join(node.itertext()).split())
                            if txt:
                                blocks.append(txt)
                        elif node.tag == "empty-line":
                            if blocks and blocks[-1] != "":
                                blocks.append("")
                    # Collapse internal blanks cleanly
                    text_body = normalize_text("\n\n".join(b for b in blocks if b))
                    if text_body:
                        chapters.append((sec_title, text_body))
    except Exception as exc:
        logger.debug("lxml FB2 parse failed for %s (%s); falling back to BeautifulSoup", path, exc)

    if not chapters:
        soup = BeautifulSoup(decode_text_bytes(raw), "xml")
        bt = soup.find("book-title")
        if bt and bt.get_text(strip=True):
            title = bt.get_text(" ", strip=True)
        paras = [p.get_text(" ", strip=True) for p in soup.find_all("p") if p.get_text(strip=True)]
        if paras:
            chapters.append((title, "\n\n".join(paras)))

    if not chapters:
        raise ApiError(500, "PARSE_ERROR", f"Не удалось извлечь текст из FB2: {path.name}")
    return title, chapters


def _extract_epub(path: Path) -> tuple[str, list[tuple[str, str]]]:
    import ebooklib
    from ebooklib import epub

    try:
        book = epub.read_epub(str(path), options={"ignore_ncx": False})
    except Exception as exc:
        raise ApiError(500, "PARSE_ERROR", f"Ошибка чтения EPUB: {exc}") from exc

    title_meta = book.get_metadata("DC", "title")
    title = str(title_meta[0][0]).strip() if title_meta and title_meta[0] else path.stem

    chapters: list[tuple[str, str]] = []
    # Follow spine order when available
    doc_map = {
        item.get_id(): item
        for item in book.get_items_of_type(ebooklib.ITEM_DOCUMENT)
    }
    ordered_items: list[Any] = []
    seen_ids: set[str] = set()
    for idref, _ in getattr(book, "spine", []):
        if idref in doc_map and idref not in seen_ids:
            ordered_items.append(doc_map[idref])
            seen_ids.add(idref)
    for item_id, item in doc_map.items():
        if item_id not in seen_ids:
            ordered_items.append(item)

    for idx, item in enumerate(ordered_items, start=1):
        soup = BeautifulSoup(item.get_content(), "lxml")
        for tag in soup.find_all(("script", "style")):
            tag.decompose()
        heading = soup.find(["h1", "h2", "h3"])
        ch_title = heading.get_text(" ", strip=True) if heading else f"Раздел {idx}"
        blocks: list[str] = []
        for el in soup.find_all(["h1", "h2", "h3", "p", "li", "blockquote"]):
            txt = el.get_text(" ", strip=True)
            if txt:
                blocks.append(txt)
        body_text = normalize_text("\n\n".join(blocks)) if blocks else normalize_text(
            soup.get_text("\n")
        )
        if body_text:
            chapters.append((ch_title, body_text))

    if not chapters:
        raise ApiError(500, "PARSE_ERROR", f"EPUB не содержит текста: {path.name}")
    return title, chapters


def _extract_pdf(path: Path) -> tuple[str, list[tuple[str, str]]]:
    from pypdf import PdfReader

    try:
        reader = PdfReader(str(path))
    except Exception as exc:
        raise ApiError(500, "PARSE_ERROR", f"Ошибка чтения PDF: {exc}") from exc

    meta_title = ""
    if reader.metadata and getattr(reader.metadata, "title", None):
        meta_title = str(reader.metadata.title).strip()
    title = meta_title or path.stem

    chapters: list[tuple[str, str]] = []
    for idx, page in enumerate(reader.pages, start=1):
        try:
            text = normalize_text(page.extract_text() or "")
        except Exception:
            text = ""
        if text:
            chapters.append((f"Страница {idx}", text))

    if not chapters:
        raise ApiError(500, "PARSE_ERROR", f"PDF не содержит извлекаемого текста: {path.name}")
    return title, chapters


def _extract_docx(path: Path) -> tuple[str, list[tuple[str, str]]]:
    from docx import Document

    try:
        doc = Document(str(path))
    except Exception as exc:
        raise ApiError(500, "PARSE_ERROR", f"Ошибка чтения DOCX: {exc}") from exc

    title = (doc.core_properties.title or "").strip() or path.stem
    paras: list[str] = []
    for p in doc.paragraphs:
        txt = p.text.strip()
        if txt:
            paras.append(txt)
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip().replace("\n", " ") for c in row.cells if c.text.strip()]
            if cells:
                paras.append(" | ".join(cells))

    full_text = normalize_text("\n\n".join(paras))
    if not full_text:
        raise ApiError(500, "PARSE_ERROR", f"DOCX не содержит текста: {path.name}")
    return title, [(title, full_text)]


def extract_document(path: Path) -> tuple[str, list[tuple[str, str]]]:
    ext = path.suffix.lower().lstrip(".")
    if ext in ("txt", "md"):
        return _extract_txt_or_md(path)
    if ext == "fb2":
        return _extract_fb2(path)
    if ext == "epub":
        return _extract_epub(path)
    if ext == "pdf":
        return _extract_pdf(path)
    if ext == "docx":
        return _extract_docx(path)
    raise ApiError(415, "UNSUPPORTED_FORMAT", f"Формат '.{ext}' не поддерживается для чтения")


@dataclass
class _CachedPages:
    title: str
    pages: list[str]


class FilesService:
    """Sandboxed file browsing, online paginated reading, and on-the-fly conversion."""

    def __init__(self, config: FilesConfig) -> None:
        self._config = config
        self._roots: dict[str, FileRootConfig] = {r.id: r for r in config.roots}
        self._page_cache: OrderedDict[tuple[str, int, int, int], _CachedPages] = OrderedDict()

    def _get_root(self, root_id: str) -> tuple[FileRootConfig, Path]:
        root_cfg = self._roots.get(root_id)
        if root_cfg is None:
            raise ApiError(404, "NOT_FOUND", f"Корневая папка '{root_id}' не найдена")
        try:
            real_root = root_cfg.resolved_path.resolve(strict=True)
        except OSError as exc:
            raise ApiError(404, "NOT_FOUND", f"Каталог '{root_id}' недоступен на диске") from exc
        if not real_root.is_dir():
            raise ApiError(404, "NOT_FOUND", f"Путь '{root_id}' не является каталогом")
        return root_cfg, real_root

    def _resolve_sandboxed(self, root_id: str, rel_path: str) -> tuple[Path, Path, str]:
        """Resolve `rel_path` strictly inside `root_id`; raise 403 PATH_DENIED on any escape."""
        _, real_root = self._get_root(root_id)
        raw = rel_path or ""
        if "\x00" in raw or "\\" in raw:
            raise ApiError(403, "PATH_DENIED", "Недопустимые символы в пути")
        if raw.startswith("/"):
            raise ApiError(403, "PATH_DENIED", "Абсолютные пути запрещены")

        norm_parts: list[str] = []
        for part in raw.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                raise ApiError(403, "PATH_DENIED", "Выход за пределы корневого каталога запрещён")
            norm_parts.append(part)

        clean_rel = "/".join(norm_parts)
        candidate = real_root / clean_rel if clean_rel else real_root
        try:
            resolved = candidate.resolve(strict=False)
        except OSError as exc:
            raise ApiError(403, "PATH_DENIED", "Недопустимый путь") from exc

        if not resolved.is_relative_to(real_root):
            raise ApiError(403, "PATH_DENIED", "Доступ за пределы корневого каталога запрещён")

        return real_root, resolved, clean_rel

    def list_roots(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for r in self._config.roots:
            free_mb = 0
            try:
                resolved = r.resolved_path.resolve(strict=True)
                usage = shutil.disk_usage(resolved)
                free_mb = int(usage.free // (1024 * 1024))
            except OSError:
                free_mb = 0
            result.append({"id": r.id, "name": r.name, "free_mb": free_mb})
        return result

    def list_dir(
        self,
        *,
        root_id: str,
        rel_path: str = "",
        offset: int = 0,
        limit: int = 25,
    ) -> dict[str, Any]:
        real_root, target, clean_rel = self._resolve_sandboxed(root_id, rel_path)
        if not target.exists():
            raise ApiError(404, "NOT_FOUND", "Каталог не найден")
        if not target.is_dir():
            raise ApiError(400, "BAD_REQUEST", "Указанный путь не является каталогом")

        offset = max(0, int(offset))
        limit = max(1, min(50, int(limit)))

        dirs: list[Path] = []
        files: list[Path] = []
        try:
            entries = list(target.iterdir())
        except OSError as exc:
            raise ApiError(403, "PATH_DENIED", f"Нет доступа к каталогу: {exc}") from exc

        for entry in entries:
            if not self._config.show_hidden and entry.name.startswith("."):
                continue
            # Ensure symlinks don't point outside real_root
            try:
                entry_resolved = entry.resolve(strict=True)
                if not entry_resolved.is_relative_to(real_root):
                    continue
            except OSError:
                continue
            if entry_resolved.is_dir():
                dirs.append(entry)
            elif entry_resolved.is_file():
                files.append(entry)

        dirs.sort(key=lambda p: p.name.casefold())
        files.sort(key=lambda p: p.name.casefold())
        combined = dirs + files
        total = len(combined)
        page_entries = combined[offset : offset + limit]

        items: list[dict[str, Any]] = []
        for entry in page_entries:
            is_dir = entry.is_dir()
            item_rel = f"{clean_rel}/{entry.name}" if clean_rel else entry.name
            if is_dir:
                items.append(
                    {
                        "name": entry.name,
                        "rel_path": item_rel,
                        "is_dir": True,
                        "size": 0,
                        "ext": "",
                        "can_read_online": False,
                        "native_x4c": False,
                        "convert_formats": [],
                    }
                )
            else:
                ext = entry.suffix.lower().lstrip(".")
                can_read, native_x4c, conv = file_capabilities(ext)
                try:
                    size = entry.stat().st_size
                except OSError:
                    size = 0
                items.append(
                    {
                        "name": entry.name,
                        "rel_path": item_rel,
                        "is_dir": False,
                        "size": size,
                        "ext": ext,
                        "can_read_online": can_read,
                        "native_x4c": native_x4c,
                        "convert_formats": conv,
                    }
                )

        parent_path = ""
        if clean_rel:
            p = PurePosixPath(clean_rel).parent
            parent_path = "" if str(p) == "." else str(p)

        return {
            "ok": True,
            "root": root_id,
            "path": clean_rel,
            "parent_path": parent_path,
            "offset": offset,
            "limit": limit,
            "total": total,
            "has_more": (offset + limit) < total,
            "items": items,
        }

    def _get_existing_file(self, root_id: str, rel_path: str) -> tuple[Path, str]:
        _, target, clean_rel = self._resolve_sandboxed(root_id, rel_path)
        if not clean_rel:
            raise ApiError(400, "BAD_REQUEST", "Не указан путь к файлу")
        if not target.exists():
            raise ApiError(404, "NOT_FOUND", "Файл не найден")
        if not target.is_file():
            raise ApiError(400, "BAD_REQUEST", "Указанный путь не является файлом")
        return target, clean_rel

    def read_page(
        self,
        *,
        root_id: str,
        rel_path: str,
        page: int = 0,
        page_chars: int = 1800,
    ) -> dict[str, Any]:
        target, clean_rel = self._get_existing_file(root_id, rel_path)
        ext = target.suffix.lower().lstrip(".")
        if ext not in _READABLE_EXTS:
            raise ApiError(415, "UNSUPPORTED_FORMAT", f"Файл .{ext} нельзя читать онлайн")

        page = max(0, int(page))
        page_chars = max(400, min(4000, int(page_chars)))
        st = target.stat()
        cache_key = (str(target), st.st_size, st.st_mtime_ns, page_chars)

        cached = self._page_cache.get(cache_key)
        if cached is not None:
            self._page_cache.move_to_end(cache_key)
        else:
            title, chapters = extract_document(target)
            if len(chapters) == 1:
                full_text = chapters[0][1]
            else:
                parts = []
                for ch_title, ch_text in chapters:
                    if ch_title and ch_title != title:
                        parts.append(f"{ch_title}\n\n{ch_text}")
                    else:
                        parts.append(ch_text)
                full_text = "\n\n".join(parts)
            pages = paginate_text(full_text, page_chars)
            cached = _CachedPages(title=title, pages=pages)
            self._page_cache[cache_key] = cached
            while len(self._page_cache) > _MAX_CACHE_ENTRIES:
                self._page_cache.popitem(last=False)

        total_pages = len(cached.pages)
        clamped = min(page, total_pages - 1)
        return {
            "ok": True,
            "root": root_id,
            "path": clean_rel,
            "title": cached.title,
            "ext": ext,
            "page": clamped,
            "total_pages": total_pages,
            "page_chars": page_chars,
            "text": cached.pages[clamped],
        }

    def prepare_download(
        self,
        *,
        root_id: str,
        rel_path: str,
        fmt: str = "raw",
    ) -> tuple[str, str, Path | bytes]:
        """Return (target_filename, content_type, source_path_or_bytes)."""
        target, _ = self._get_existing_file(root_id, rel_path)
        ext = target.suffix.lower().lstrip(".")
        norm_fmt = (fmt or "raw").strip().lower()
        if norm_fmt not in ("raw", "epub", "txt"):
            raise ApiError(415, "UNSUPPORTED_FORMAT", f"Неподдерживаемый формат: {norm_fmt}")

        if norm_fmt == "raw":
            ctype = "application/octet-stream"
            if ext == "epub":
                ctype = "application/epub+zip"
            elif ext in ("txt", "md"):
                ctype = "text/plain; charset=utf-8"
            elif ext == "pdf":
                ctype = "application/pdf"
            return target.name, ctype, target

        if norm_fmt == "epub":
            if ext == "epub":
                return target.name, "application/epub+zip", target
            if ext not in _READABLE_EXTS:
                raise ApiError(
                    415, "UNSUPPORTED_FORMAT", f"Нельзя конвертировать .{ext} в EPUB"
                )
            title, chapters = extract_document(target)
            epub_bytes = build_epub_bytes(title=title, chapters=chapters)
            return f"{target.stem}.epub", "application/epub+zip", epub_bytes

        # norm_fmt == "txt"
        if ext not in _READABLE_EXTS:
            raise ApiError(415, "UNSUPPORTED_FORMAT", f"Нельзя конвертировать .{ext} в TXT")
        title, chapters = extract_document(target)
        if len(chapters) == 1:
            txt_content = chapters[0][1]
        else:
            sections = [f"{ch_title}\n\n{ch_text}" for ch_title, ch_text in chapters]
            txt_content = f"{title}\n\n" + "\n\n".join(sections)
        data = (normalize_text(txt_content) + "\n").encode("utf-8")
        return f"{target.stem}.txt", "text/plain; charset=utf-8", data

    def read_chunk(
        self,
        *,
        root_id: str,
        rel_path: str,
        fmt: str = "epub",
        offset: int = 0,
        length: int = 4096,
        max_download_bytes: int = 524288,
    ) -> tuple[str, int, bytes]:
        """Return (filename, total_bytes, slice_bytes) enforcing BLE max_download_bytes."""
        filename, _, payload = self.prepare_download(
            root_id=root_id, rel_path=rel_path, fmt=fmt
        )
        offset = max(0, int(offset))
        length = max(512, min(8192, int(length)))

        if isinstance(payload, Path):
            total_bytes = payload.stat().st_size
            if total_bytes > max_download_bytes:
                raise ApiError(
                    413,
                    "FILE_TOO_LARGE_FOR_BLE",
                    "Файл слишком велик для BLE. Включите точку доступа RPi для быстрой загрузки по Wi-Fi.",
                )
            with payload.open("rb") as fh:
                fh.seek(offset)
                chunk = fh.read(length)
            return filename, total_bytes, chunk

        total_bytes = len(payload)
        if total_bytes > max_download_bytes:
            raise ApiError(
                413,
                "FILE_TOO_LARGE_FOR_BLE",
                "Файл слишком велик для BLE. Включите точку доступа RPi для быстрой загрузки по Wi-Fi.",
            )
        return filename, total_bytes, payload[offset : offset + length]
