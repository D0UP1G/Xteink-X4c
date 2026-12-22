"""Tests for SitesService (RSS/HTML extraction, Cyrillic decoding, pagination, EPUB/TXT export)."""

from __future__ import annotations

import io
import zipfile

import httpx

from rpi_hub.config import SitePreset, SitesConfig
from rpi_hub.services.sites_service import SitesService, make_item_id

SAMPLE_RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
  <channel>
    <title>Тестовый RSS</title>
    <link>https://example.test/</link>
    <item>
      <title>Как работает e-ink экран на ESP32-S3</title>
      <link>https://example.test/articles/1</link>
      <author>ivan_dev</author>
      <pubDate>Tue, 22 Dec 2026 14:20:00 +0300</pubDate>
      <description><![CDATA[<p>Короткое <b>описание</b> статьи про электронные чернила.</p>]]></description>
    </item>
  </channel>
</rss>
"""

SAMPLE_ARTICLE_HTML = """<!DOCTYPE html>
<html lang="ru">
<head><title>Как работает e-ink экран на ESP32-S3</title></head>
<body>
  <nav>Меню навигации, которое должно исчезнуть</nav>
  <article>
    <h1>Как работает e-ink экран на ESP32-S3</h1>
    <p>Электронная бумага потребляет энергию только в момент обновления изображения. Для читалок это даёт недели автономной работы.</p>
    <p>Контроллер SSD1677 поддерживает частичное и полное обновление, а также быстрый монохромный режим для списков и интерфейсов.</p>
    <p>При использовании CrossPoint встроенные шрифты уже содержат кириллицу и отображают русский текст чётко и ровно.</p>
  </article>
  <footer>Подвал сайта</footer>
</body>
</html>
"""

SAMPLE_HTML_INDEX = """<!DOCTYPE html>
<html lang="ru">
<head><meta charset="windows-1251"><title>Новости</title></head>
<body>
  <a href="/post/42">Большая интересная статья о Raspberry Pi и Bluetooth</a>
  <a href="/short">Ок</a>
</body>
</html>
"""


def _mock_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://example.test/rss.xml":
            return httpx.Response(200, content=SAMPLE_RSS.encode("utf-8"), headers={"content-type": "application/rss+xml; charset=utf-8"})
        if url == "https://example.test/articles/1":
            return httpx.Response(200, content=SAMPLE_ARTICLE_HTML.encode("utf-8"), headers={"content-type": "text/html; charset=utf-8"})
        if url == "https://news.test/":
            return httpx.Response(200, content=SAMPLE_HTML_INDEX.encode("cp1251"), headers={"content-type": "text/html; charset=windows-1251"})
        if url == "https://news.test/post/42":
            return httpx.Response(200, content=SAMPLE_ARTICLE_HTML.encode("cp1251"), headers={"content-type": "text/html; charset=windows-1251"})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


async def test_rss_list_article_extract_and_epub_txt_export():
    cfg = SitesConfig(
        cache_ttl_sec=600,
        presets=[
            SitePreset(id="habr", name="Хабр Тест", kind="rss", url="https://example.test/rss.xml"),
            SitePreset(id="winnews", name="Win1251 Сайт", kind="html", url="https://news.test/"),
        ],
    )
    async with httpx.AsyncClient(transport=_mock_transport()) as client:
        svc = SitesService(cfg, http_client=client)

        sites = svc.list_sites()
        assert len(sites) == 2
        assert sites[0]["id"] == "habr"

        items_res = await svc.list_items(site_id="habr", offset=0, limit=15)
        assert items_res["ok"] is True
        assert items_res["total"] == 1
        item = items_res["items"][0]
        expected_id = make_item_id("habr", "https://example.test/articles/1")
        assert item["item_id"] == expected_id
        assert "описание" in item["summary"]

        page0 = await svc.get_article_page(site_id="habr", item_id=expected_id, page=0, page_chars=400)
        assert page0["ok"] is True
        assert "Электронная бумага" in page0["text"]
        assert "Меню навигации" not in page0["text"]
        assert page0["save_formats"] == ["epub", "txt"]

        # Export TXT
        txt_name, txt_ct, txt_bytes = await svc.export_article(site_id="habr", item_id=expected_id, fmt="txt")
        assert txt_name.endswith(".txt")
        assert "text/plain" in txt_ct
        assert "SSD1677" in txt_bytes.decode("utf-8")

        # Export EPUB and verify spec compliance (uncompressed mimetype first!)
        epub_name, epub_ct, epub_bytes = await svc.export_article(site_id="habr", item_id=expected_id, fmt="epub")
        assert epub_name.endswith(".epub")
        assert epub_ct == "application/epub+zip"
        with zipfile.ZipFile(io.BytesIO(epub_bytes), "r") as zf:
            names = zf.namelist()
            assert names[0] == "mimetype"
            assert zf.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
            assert zf.read("mimetype") == b"application/epub+zip"
            assert "META-INF/container.xml" in names
            assert "OEBPS/content.opf" in names
            assert "OEBPS/toc.ncx" in names
            assert "OEBPS/chapter_001.xhtml" in names
            ch = zf.read("OEBPS/chapter_001.xhtml").decode("utf-8")
            assert "Электронная бумага" in ch

        # CP1251 HTML index parsing
        idx_res = await svc.list_items(site_id="winnews")
        assert len(idx_res["items"]) == 1
        assert "Raspberry Pi" in idx_res["items"][0]["title"]
