"""Preset websites & RSS feeds fetcher, clean article extractor, and exporter."""

from __future__ import annotations

import email.utils
import hashlib
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlparse

import feedparser
import httpx
from bs4 import BeautifulSoup

from rpi_hub.api.deps import ApiError
from rpi_hub.config import SitePreset, SitesConfig
from rpi_hub.services.epub_builder import build_epub_bytes
from rpi_hub.services.paginator import normalize_text, paginate_text, truncate_single_line

logger = logging.getLogger(__name__)

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) X4C-RPi-Hub/1.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru,en;q=0.8",
}

_NOISE_TAGS = ("script", "style", "noscript", "nav", "footer", "header", "aside", "form", "svg")


def make_item_id(site_id: str, url: str) -> str:
    return hashlib.sha256(f"{site_id}:{url}".encode("utf-8")).hexdigest()[:12]


def _decode_bytes(raw: bytes, content_type: str = "") -> str:
    """Decode HTTP response bytes with Russian charset awareness (UTF-8 / cp1251 / koi8-r)."""
    ct_lower = (content_type or "").lower()
    m = re.search(r"charset=([a-z0-9._-]+)", ct_lower)
    if m:
        declared = m.group(1).strip("'\"")
        try:
            return raw.decode(declared, errors="strict")
        except (LookupError, UnicodeDecodeError):
            pass

    # Check XML / HTML meta charset hint
    head = raw[:1024].decode("ascii", errors="ignore")
    m2 = re.search(r'encoding=["\']([a-zA-Z0-9._-]+)["\']', head) or re.search(
        r'charset=["\']?([a-zA-Z0-9._-]+)', head, flags=re.IGNORECASE
    )
    if m2:
        hint = m2.group(1).strip()
        try:
            return raw.decode(hint, errors="strict")
        except (LookupError, UnicodeDecodeError):
            pass

    for enc in ("utf-8-sig", "utf-8", "cp1251", "koi8-r"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _format_feed_date(entry: Any) -> str:
    published_parsed = getattr(entry, "published_parsed", None) or getattr(
        entry, "updated_parsed", None
    )
    if published_parsed:
        try:
            return time.strftime("%d.%m %H:%M", published_parsed)
        except (TypeError, ValueError):
            pass
    raw_date = getattr(entry, "published", None) or getattr(entry, "updated", None) or ""
    if raw_date:
        try:
            dt = email.utils.parsedate_to_datetime(raw_date)
            return dt.strftime("%d.%m %H:%M")
        except (TypeError, ValueError):
            return truncate_single_line(str(raw_date), 20)
    return ""


def _strip_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "lxml")
    for tag in soup.find_all(_NOISE_TAGS):
        tag.decompose()
    return normalize_text(soup.get_text("\n"))


def extract_article_text(html_content: str, url: str = "") -> tuple[str, str, str]:
    """Extract (title, author, clean_plain_text) from HTML using trafilatura + BeautifulSoup fallback."""
    title = ""
    author = ""
    extracted = ""

    try:
        import trafilatura

        meta = trafilatura.extract_metadata(html_content, default_url=url or None)
        if meta is not None:
            title = (meta.title or "").strip()
            author = (meta.author or "").strip()
        result = trafilatura.extract(
            html_content,
            url=url or None,
            include_comments=False,
            include_tables=True,
            include_links=False,
            favor_precision=False,
            output_format="txt",
        )
        if result:
            extracted = normalize_text(result)
    except Exception as exc:
        logger.debug("trafilatura extraction failed for %s: %s", url, exc)

    if not extracted or not title:
        soup = BeautifulSoup(html_content, "lxml")
        if not title:
            og_title = soup.find("meta", attrs={"property": "og:title"})
            if og_title and og_title.get("content"):
                title = str(og_title["content"]).strip()
            elif soup.find("h1"):
                title = soup.find("h1").get_text(" ", strip=True)
            elif soup.title:
                title = soup.title.get_text(" ", strip=True)
        if not author:
            meta_author = soup.find("meta", attrs={"name": "author"})
            if meta_author and meta_author.get("content"):
                author = str(meta_author["content"]).strip()
        if not extracted:
            for tag in soup.find_all(_NOISE_TAGS):
                tag.decompose()
            container = soup.find("article") or soup.find("main") or soup.body or soup
            blocks: list[str] = []
            for el in container.find_all(["h1", "h2", "h3", "p", "li", "blockquote", "pre"]):
                txt = el.get_text(" ", strip=True)
                if txt:
                    blocks.append(txt)
            extracted = normalize_text("\n\n".join(blocks)) if blocks else normalize_text(
                container.get_text("\n")
            )

    return title, author, extracted


@dataclass
class _FeedItemRecord:
    item_id: str
    site_id: str
    title: str
    url: str
    author: str
    date: str
    summary: str
    inline_text: str = ""


@dataclass
class _CachedFeed:
    fetched_at: float
    items: list[_FeedItemRecord] = field(default_factory=list)
    by_id: dict[str, _FeedItemRecord] = field(default_factory=dict)


@dataclass
class _CachedArticle:
    fetched_at: float
    title: str
    author: str
    date: str
    text: str


class SitesService:
    """Fetches preset RSS/HTML sites, caches extracted articles, exports EPUB/TXT."""

    def __init__(
        self,
        config: SitesConfig,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._config = config
        self._presets: dict[str, SitePreset] = {p.id: p for p in config.presets}
        self._external_client = http_client
        self._feed_cache: dict[str, _CachedFeed] = {}
        self._article_cache: dict[tuple[str, str], _CachedArticle] = {}
        self._export_cache: dict[tuple[str, str, str], tuple[str, bytes]] = {}

    def _get_preset(self, site_id: str) -> SitePreset:
        preset = self._presets.get(site_id)
        if preset is None:
            raise ApiError(404, "NOT_FOUND", f"Сайт '{site_id}' не найден в конфигурации")
        return preset

    def list_sites(self) -> list[dict[str, Any]]:
        return [
            {
                "id": p.id,
                "name": p.name,
                "kind": p.kind,
                "url": p.url,
            }
            for p in self._config.presets
        ]

    async def _fetch_text(self, url: str, timeout: float = 15.0) -> str:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            raise ApiError(400, "BAD_REQUEST", f"Неподдерживаемая схема URL: {parsed.scheme}")
        try:
            if self._external_client is not None:
                resp = await self._external_client.get(
                    url, headers=_DEFAULT_HEADERS, follow_redirects=True, timeout=timeout
                )
            else:
                async with httpx.AsyncClient(
                    headers=_DEFAULT_HEADERS, follow_redirects=True, timeout=timeout
                ) as client:
                    resp = await client.get(url)
            resp.raise_for_status()
            return _decode_bytes(resp.content, resp.headers.get("content-type", ""))
        except ApiError:
            raise
        except httpx.HTTPError as exc:
            raise ApiError(502, "NET_ERROR", f"Ошибка загрузки {url}: {exc}") from exc

    def _parse_rss_feed(self, preset: SitePreset, content: str) -> list[_FeedItemRecord]:
        parsed = feedparser.parse(content)
        records: list[_FeedItemRecord] = []
        seen: set[str] = set()
        for entry in parsed.entries[:50]:
            link = (getattr(entry, "link", "") or "").strip()
            if not link:
                continue
            item_id = make_item_id(preset.id, link)
            if item_id in seen:
                continue
            seen.add(item_id)
            title = truncate_single_line(getattr(entry, "title", "") or link, 140)
            author = truncate_single_line(getattr(entry, "author", "") or "", 64)
            date_str = _format_feed_date(entry)
            raw_summary = getattr(entry, "summary", "") or ""
            summary = truncate_single_line(_strip_html(raw_summary), 180)

            inline_text = ""
            contents = getattr(entry, "content", None)
            if contents and isinstance(contents, list):
                first_val = contents[0].get("value", "") if isinstance(contents[0], dict) else ""
                if first_val:
                    inline_text = _strip_html(first_val)

            records.append(
                _FeedItemRecord(
                    item_id=item_id,
                    site_id=preset.id,
                    title=title,
                    url=link,
                    author=author,
                    date=date_str,
                    summary=summary,
                    inline_text=inline_text,
                )
            )
        return records

    def _parse_html_index(self, preset: SitePreset, content: str) -> list[_FeedItemRecord]:
        soup = BeautifulSoup(content, "lxml")
        for tag in soup.find_all(_NOISE_TAGS):
            tag.decompose()
        base_host = urlparse(preset.url).netloc
        records: list[_FeedItemRecord] = []
        seen: set[str] = set()

        for a in soup.find_all("a", href=True):
            href = urljoin(preset.url, str(a["href"]).strip())
            parsed = urlparse(href)
            if parsed.scheme not in ("http", "https"):
                continue
            if parsed.netloc != base_host or href.rstrip("/") == preset.url.rstrip("/"):
                continue
            title = truncate_single_line(a.get_text(" ", strip=True), 140)
            if len(title) < 12:
                continue
            item_id = make_item_id(preset.id, href)
            if item_id in seen:
                continue
            seen.add(item_id)
            records.append(
                _FeedItemRecord(
                    item_id=item_id,
                    site_id=preset.id,
                    title=title,
                    url=href,
                    author="",
                    date="",
                    summary="",
                )
            )
            if len(records) >= 40:
                break

        # Fallback: treat the preset URL itself as a single readable article
        if not records:
            art_title, art_author, art_text = extract_article_text(content, preset.url)
            item_id = make_item_id(preset.id, preset.url)
            records.append(
                _FeedItemRecord(
                    item_id=item_id,
                    site_id=preset.id,
                    title=truncate_single_line(art_title or preset.name, 140),
                    url=preset.url,
                    author=art_author,
                    date="",
                    summary=truncate_single_line(art_text, 180),
                    inline_text=art_text,
                )
            )
        return records

    async def _load_feed(self, preset: SitePreset, *, refresh: bool = False) -> _CachedFeed:
        now = time.monotonic()
        cached = self._feed_cache.get(preset.id)
        if not refresh and cached is not None and (now - cached.fetched_at) < self._config.cache_ttl_sec:
            return cached

        raw_content = await self._fetch_text(preset.url)
        if preset.kind == "rss":
            records = self._parse_rss_feed(preset, raw_content)
        else:
            records = self._parse_html_index(preset, raw_content)

        feed_obj = _CachedFeed(
            fetched_at=now,
            items=records,
            by_id={r.item_id: r for r in records},
        )
        self._feed_cache[preset.id] = feed_obj
        return feed_obj

    async def list_items(
        self,
        *,
        site_id: str,
        offset: int = 0,
        limit: int = 15,
        refresh: bool = False,
    ) -> dict[str, Any]:
        preset = self._get_preset(site_id)
        feed_obj = await self._load_feed(preset, refresh=refresh)
        offset = max(0, int(offset))
        limit = max(1, min(30, int(limit)))
        total = len(feed_obj.items)
        page_items = feed_obj.items[offset : offset + limit]

        return {
            "ok": True,
            "site_id": preset.id,
            "site_name": preset.name,
            "offset": offset,
            "limit": limit,
            "total": total,
            "has_more": (offset + limit) < total,
            "items": [
                {
                    "item_id": r.item_id,
                    "title": r.title,
                    "author": r.author,
                    "date": r.date,
                    "summary": r.summary,
                }
                for r in page_items
            ],
        }

    async def _load_article(self, site_id: str, item_id: str) -> _CachedArticle:
        preset = self._get_preset(site_id)
        cache_key = (site_id, item_id)
        now = time.monotonic()
        cached = self._article_cache.get(cache_key)
        if cached is not None and (now - cached.fetched_at) < self._config.cache_ttl_sec:
            return cached

        feed_obj = await self._load_feed(preset, refresh=False)
        record = feed_obj.by_id.get(item_id)
        if record is None:
            raise ApiError(404, "NOT_FOUND", f"Статья '{item_id}' не найдена на сайте '{site_id}'")

        # Fetch full page HTML unless we already have rich inline content from HTML fallback
        title = record.title
        author = record.author
        extracted = ""

        try:
            html_content = await self._fetch_text(record.url, timeout=20.0)
            ext_title, ext_author, extracted = extract_article_text(html_content, record.url)
            if ext_title and len(title) < 5:
                title = ext_title
            if ext_author and not author:
                author = ext_author
        except ApiError:
            if not record.inline_text and not record.summary:
                raise
            extracted = record.inline_text or record.summary

        if not extracted or (len(extracted) < 120 and len(record.inline_text) > len(extracted)):
            extracted = record.inline_text or record.summary or extracted

        if not extracted:
            raise ApiError(500, "PARSE_ERROR", "Не удалось извлечь текст статьи")

        article = _CachedArticle(
            fetched_at=now,
            title=title,
            author=author,
            date=record.date,
            text=normalize_text(extracted),
        )
        self._article_cache[cache_key] = article
        # Invalidate any stale exports for this item
        for fmt in ("epub", "txt"):
            self._export_cache.pop((site_id, item_id, fmt), None)
        return article

    async def get_article_page(
        self,
        *,
        site_id: str,
        item_id: str,
        page: int = 0,
        page_chars: int = 1800,
    ) -> dict[str, Any]:
        page = max(0, int(page))
        page_chars = max(400, min(4000, int(page_chars)))
        article = await self._load_article(site_id, item_id)
        pages = paginate_text(article.text, page_chars)
        total_pages = len(pages)
        clamped = min(page, total_pages - 1)

        return {
            "ok": True,
            "site_id": site_id,
            "item_id": item_id,
            "title": article.title,
            "author": article.author,
            "date": article.date,
            "page": clamped,
            "total_pages": total_pages,
            "page_chars": page_chars,
            "save_formats": ["epub", "txt"],
            "text": pages[clamped],
        }

    async def export_article(
        self,
        *,
        site_id: str,
        item_id: str,
        fmt: str = "epub",
    ) -> tuple[str, str, bytes]:
        """Return (filename, content_type, data_bytes) for an exported article."""
        norm_fmt = (fmt or "epub").strip().lower()
        if norm_fmt not in ("epub", "txt"):
            raise ApiError(415, "UNSUPPORTED_FORMAT", f"Неподдерживаемый формат экспорта: {norm_fmt}")

        # Ensure article is cached/fresh
        article = await self._load_article(site_id, item_id)
        safe_site = re.sub(r"[^a-zA-Z0-9_-]", "_", site_id)
        safe_item = re.sub(r"[^a-zA-Z0-9_-]", "_", item_id)
        filename = f"{safe_site}_{safe_item}.{norm_fmt}"
        content_type = (
            "application/epub+zip" if norm_fmt == "epub" else "text/plain; charset=utf-8"
        )

        export_key = (site_id, item_id, norm_fmt)
        cached = self._export_cache.get(export_key)
        if cached is not None:
            return cached[0], content_type, cached[1]

        if norm_fmt == "txt":
            header_lines = [article.title]
            meta = " — ".join(p for p in (article.author, article.date) if p)
            if meta:
                header_lines.append(meta)
            full_txt = "\n".join(header_lines) + "\n\n" + article.text + "\n"
            data = full_txt.encode("utf-8")
        else:
            data = build_epub_bytes(
                title=article.title,
                text=article.text,
                author=article.author or site_id,
                identifier=f"urn:x4chub:site:{site_id}:{item_id}",
            )

        self._export_cache[export_key] = (filename, data)
        return filename, content_type, data
