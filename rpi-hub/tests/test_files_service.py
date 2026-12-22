"""Tests for FilesService: path traversal defense, format parsing, pagination, EPUB/TXT conversion."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from docx import Document

from rpi_hub.api.deps import ApiError
from rpi_hub.config import FileRootConfig, FilesConfig
from rpi_hub.services.epub_builder import build_epub_bytes
from rpi_hub.services.files_service import FilesService, file_capabilities

SAMPLE_FB2 = """<?xml version="1.0" encoding="utf-8"?>
<FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">
  <description>
    <title-info>
      <book-title>Пикник на обочине</book-title>
    </title-info>
  </description>
  <body>
    <section>
      <title><p>Глава 1</p></title>
      <p>Рэдрик Шухарт стоял у окна лабораторного корпуса.</p>
      <p>Впереди была Зона — тихая и опасная.</p>
    </section>
  </body>
</FictionBook>
"""


def _make_minimal_pdf(path: Path, text: str = "Hello Xteink PDF reader") -> None:
    """Write a minimal single-page uncompressed PDF containing ASCII text."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> /MediaBox [0 0 612 792] /Contents 5 0 R >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("latin-1")
        + stream
        + b"\nendstream\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    out.extend(
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin-1")
    )
    path.write_bytes(bytes(out))


def test_capability_matrix():
    assert file_capabilities("epub") == (True, True, ["raw", "txt"])
    assert file_capabilities("txt") == (True, True, ["raw", "epub", "txt"])
    assert file_capabilities("md") == (True, True, ["raw", "epub", "txt"])
    assert file_capabilities("fb2") == (True, False, ["epub", "txt", "raw"])
    assert file_capabilities("pdf") == (True, False, ["epub", "txt", "raw"])
    assert file_capabilities("docx") == (True, False, ["epub", "txt", "raw"])
    assert file_capabilities("xtc") == (False, True, ["raw"])
    assert file_capabilities("bmp") == (False, True, ["raw"])
    assert file_capabilities("zip") == (False, False, ["raw"])


def test_path_traversal_and_symlink_escape_blocked(tmp_path: Path):
    root = tmp_path / "books"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("TOP SECRET", encoding="utf-8")
    (root / "escape_link.txt").symlink_to(outside)
    (root / ".hidden.txt").write_text("hidden", encoding="utf-8")
    (root / "ok.txt").write_text("ok", encoding="utf-8")

    svc = FilesService(
        FilesConfig(show_hidden=False, roots=[FileRootConfig(id="books", name="Books", path=str(root))])
    )

    # Hidden files and escaping symlinks are omitted from listing
    listing = svc.list_dir(root_id="books")
    names = [i["name"] for i in listing["items"]]
    assert names == ["ok.txt"]

    # Every traversal attempt raises 403 PATH_DENIED
    for evil in ("../secret.txt", "sub/../../secret.txt", "/etc/passwd", "a\\b", "bad\x00.txt", "escape_link.txt"):
        with pytest.raises(ApiError) as exc:
            svc.read_page(root_id="books", rel_path=evil)
        assert exc.value.status_code == 403
        assert exc.value.code == "PATH_DENIED"


def test_all_document_formats_read_and_convert(tmp_path: Path):
    root = tmp_path / "books"
    root.mkdir()

    # CP1251 TXT
    (root / "classic_cp1251.txt").write_bytes("Привет из Windows-1251!\n\nВторой абзац.".encode("cp1251"))
    # KOI8-R TXT
    (root / "classic_koi8r.txt").write_bytes("Привет из KOI8-R!".encode("koi8-r"))
    # Markdown
    (root / "notes.md").write_text("# Заголовок\n\nЗаметка для X4C.", encoding="utf-8")
    # FB2 (UTF-8)
    (root / "picnic.fb2").write_text(SAMPLE_FB2, encoding="utf-8")
    # EPUB
    epub_bytes = build_epub_bytes(title="Солярис", text="Океан Соляриса покрывал всю планету.")
    (root / "solaris.epub").write_bytes(epub_bytes)
    # DOCX
    doc = Document()
    doc.add_paragraph("Документ DOCX с кириллицей.")
    doc.save(str(root / "sample.docx"))
    # PDF
    _make_minimal_pdf(root / "sample.pdf", "Hello Xteink PDF reader")

    svc = FilesService(FilesConfig(roots=[FileRootConfig(id="books", name="Books", path=str(root))]))

    assert "Windows-1251" in svc.read_page(root_id="books", rel_path="classic_cp1251.txt")["text"]
    assert "KOI8-R" in svc.read_page(root_id="books", rel_path="classic_koi8r.txt")["text"]
    assert "Заметка для X4C" in svc.read_page(root_id="books", rel_path="notes.md")["text"]

    fb2_page = svc.read_page(root_id="books", rel_path="picnic.fb2")
    assert fb2_page["title"] == "Пикник на обочине"
    assert "Рэдрик Шухарт" in fb2_page["text"]

    epub_page = svc.read_page(root_id="books", rel_path="solaris.epub")
    assert epub_page["title"] == "Солярис"
    assert "Океан Соляриса" in epub_page["text"]

    assert "DOCX с кириллицей" in svc.read_page(root_id="books", rel_path="sample.docx")["text"]
    assert "Hello Xteink PDF reader" in svc.read_page(root_id="books", rel_path="sample.pdf")["text"]

    # Convert FB2 -> EPUB
    fname, ctype, data = svc.prepare_download(root_id="books", rel_path="picnic.fb2", fmt="epub")
    assert fname == "picnic.epub"
    assert ctype == "application/epub+zip"
    assert isinstance(data, bytes)
    with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
        assert zf.namelist()[0] == "mimetype"
        assert "Рэдрик Шухарт" in zf.read("OEBPS/chapter_001.xhtml").decode("utf-8")

    # Convert DOCX -> TXT
    tname, tctype, tdata = svc.prepare_download(root_id="books", rel_path="sample.docx", fmt="txt")
    assert tname == "sample.txt"
    assert "text/plain" in tctype
    assert "DOCX с кириллицей" in tdata.decode("utf-8")


def test_chunk_enforces_ble_max_download_bytes(tmp_path: Path):
    root = tmp_path / "books"
    root.mkdir()
    (root / "big.txt").write_bytes(b"A" * 5000)

    svc = FilesService(FilesConfig(roots=[FileRootConfig(id="books", name="Books", path=str(root))]))
    with pytest.raises(ApiError) as exc:
        svc.read_chunk(root_id="books", rel_path="big.txt", fmt="raw", max_download_bytes=4096)
    assert exc.value.status_code == 413
    assert exc.value.code == "FILE_TOO_LARGE_FOR_BLE"
