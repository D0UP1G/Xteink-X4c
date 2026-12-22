"""Clean, standards-compliant EPUB generator for CrossPoint Reader.

Produces minimal, valid EPUB 2/3 archives with:
- Uncompressed `mimetype` as the very first ZIP entry
- UTF-8 Cyrillic-safe XHTML chapters
- `META-INF/container.xml`, `OEBPS/content.opf`, `OEBPS/toc.ncx`
"""

from __future__ import annotations

import html
import io
import re
import uuid
import zipfile
from datetime import datetime, timezone

from rpi_hub.services.paginator import normalize_text

_XML_INVALID_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _sanitize_xml_text(value: str) -> str:
    return _XML_INVALID_RE.sub("", value or "")


def _detect_language(text: str, default: str = "ru") -> str:
    cyrillic = sum(1 for ch in text[:2000] if "\u0400" <= ch <= "\u04ff")
    latin = sum(1 for ch in text[:2000] if ("a" <= ch <= "z") or ("A" <= ch <= "Z"))
    if cyrillic > latin:
        return "ru"
    if latin > cyrillic:
        return "en"
    return default


def _text_to_xhtml_body(text: str) -> str:
    cleaned = _sanitize_xml_text(normalize_text(text))
    if not cleaned:
        return "<p></p>"
    paragraphs = []
    for block in cleaned.split("\n\n"):
        lines = [html.escape(line.strip()) for line in block.split("\n") if line.strip()]
        if lines:
            paragraphs.append("<p>" + "<br/>".join(lines) + "</p>")
    return "\n".join(paragraphs) if paragraphs else "<p></p>"


def build_epub_bytes(
    *,
    title: str,
    text: str | None = None,
    chapters: list[tuple[str, str]] | None = None,
    author: str = "",
    language: str | None = None,
    identifier: str | None = None,
) -> bytes:
    """Build a valid UTF-8 EPUB archive in memory and return its raw bytes."""
    clean_title = _sanitize_xml_text(title.strip()) or "Untitled"
    clean_author = _sanitize_xml_text(author.strip()) or "X4C RPi Hub"
    book_id = identifier or f"urn:uuid:{uuid.uuid4()}"
    modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    if chapters:
        chapter_list = [
            (_sanitize_xml_text(ch_title.strip()) or clean_title, ch_text or "")
            for ch_title, ch_text in chapters
        ]
    else:
        chapter_list = [(clean_title, text or "")]

    sample_text = clean_title + " " + (chapter_list[0][1][:1000] if chapter_list else "")
    lang = language or _detect_language(sample_text)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        # 1. `mimetype` MUST be the first entry and stored uncompressed
        mime_info = zipfile.ZipInfo("mimetype")
        mime_info.compress_type = zipfile.ZIP_STORED
        zf.writestr(mime_info, b"application/epub+zip")

        # 2. META-INF/container.xml
        container_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
            "  <rootfiles>\n"
            '    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>\n'
            "  </rootfiles>\n"
            "</container>\n"
        )
        zf.writestr("META-INF/container.xml", container_xml.encode("utf-8"))

        # 3. Minimal clean stylesheet suitable for e-ink
        css = (
            "body { font-family: serif; line-height: 1.4; margin: 0.6em; }\n"
            "h1, h2 { font-size: 1.25em; margin-top: 0.8em; margin-bottom: 0.5em; }\n"
            "p { margin: 0 0 0.55em 0; text-indent: 0; }\n"
        )
        zf.writestr("OEBPS/style.css", css.encode("utf-8"))

        manifest_items = [
            '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
            '<item id="css" href="style.css" media-type="text/css"/>',
        ]
        spine_items: list[str] = []
        nav_points: list[str] = []

        for idx, (ch_title, ch_text) in enumerate(chapter_list, start=1):
            filename = f"chapter_{idx:03d}.xhtml"
            item_id = f"ch{idx:03d}"
            esc_title = html.escape(ch_title)
            body_html = _text_to_xhtml_body(ch_text)
            xhtml = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.1//EN" '
                '"http://www.w3.org/TR/xhtml11/DTD/xhtml11.dtd">\n'
                f'<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="{html.escape(lang)}">\n'
                "<head>\n"
                f"  <title>{esc_title}</title>\n"
                '  <meta http-equiv="Content-Type" content="application/xhtml+xml; charset=utf-8"/>\n'
                '  <link rel="stylesheet" type="text/css" href="style.css"/>\n'
                "</head>\n"
                "<body>\n"
                f"  <h1>{esc_title}</h1>\n"
                f"{body_html}\n"
                "</body>\n"
                "</html>\n"
            )
            zf.writestr(f"OEBPS/{filename}", xhtml.encode("utf-8"))
            manifest_items.append(
                f'<item id="{item_id}" href="{filename}" media-type="application/xhtml+xml"/>'
            )
            spine_items.append(f'<itemref idref="{item_id}"/>')
            nav_points.append(
                f'    <navPoint id="navPoint-{idx}" playOrder="{idx}">\n'
                f"      <navLabel><text>{esc_title}</text></navLabel>\n"
                f'      <content src="{filename}"/>\n'
                "    </navPoint>"
            )

        manifest_str = "\n    ".join(manifest_items)
        spine_str = "\n    ".join(spine_items)
        opf_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="BookId">\n'
            '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:opf="http://www.idpf.org/2007/opf">\n'
            f'    <dc:identifier id="BookId">{html.escape(book_id)}</dc:identifier>\n'
            f"    <dc:title>{html.escape(clean_title)}</dc:title>\n"
            f"    <dc:creator>{html.escape(clean_author)}</dc:creator>\n"
            f"    <dc:language>{html.escape(lang)}</dc:language>\n"
            f'    <meta name="dcterms:modified">{modified}</meta>\n'
            "  </metadata>\n"
            "  <manifest>\n"
            f"    {manifest_str}\n"
            "  </manifest>\n"
            '  <spine toc="ncx">\n'
            f"    {spine_str}\n"
            "  </spine>\n"
            "</package>\n"
        )
        zf.writestr("OEBPS/content.opf", opf_xml.encode("utf-8"))

        nav_str = "\n".join(nav_points)
        ncx_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE ncx PUBLIC "-//NISO//DTD ncx 2005-1//EN" '
            '"http://www.daisy.org/z3986/2005/ncx-2005-1.dtd">\n'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
            "  <head>\n"
            f'    <meta name="dtb:uid" content="{html.escape(book_id)}"/>\n'
            '    <meta name="dtb:depth" content="1"/>\n'
            '    <meta name="dtb:totalPageCount" content="0"/>\n'
            '    <meta name="dtb:maxPageNumber" content="0"/>\n'
            "  </head>\n"
            f"  <docTitle><text>{html.escape(clean_title)}</text></docTitle>\n"
            "  <navMap>\n"
            f"{nav_str}\n"
            "  </navMap>\n"
            "</ncx>\n"
        )
        zf.writestr("OEBPS/toc.ncx", ncx_xml.encode("utf-8"))

    return buf.getvalue()
