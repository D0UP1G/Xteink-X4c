"""Unit & integration tests for edu-book/src/epub_assembler.py and edu-book/src/build_book.py.

Verifies CrossPoint 2.1.0 X4C EPUB 2+3 compliance:
- Uncompressed ``mimetype`` as ZIP entry #0
- Expat XML well-formedness for container.xml, content.opf, toc.ncx, nav.xhtml, and all XHTML chapters
- CrossPoint ``TocNcxParser`` and ``TocNavParser`` nesting and ordering guarantees
- Embedded fonts & ``@font-face`` URL resolution
- Images, display-math PNGs, code blocks, tables, callouts, breadcrumbs, and internal link integrity
- HTML entity conversion, malformed HTML recovery, NFC normalization, and anchor-cap enforcement
- End-to-end ``build_all_books`` pipeline from canonical ``corpus.json`` (Master + Per-Topic Pocket EPUBs + build_report.json)
"""

from __future__ import annotations

import json
import posixpath
import re
import struct
import sys
import unicodedata
import xml.etree.ElementTree as ET
import xml.parsers.expat
import zipfile
import zlib
from pathlib import Path

import pytest

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from build_book import MASTER_EPUB_FILENAME, build_all_books  # noqa: E402
from epub_assembler import (  # noqa: E402
    AssetFile,
    BookConfig,
    CourseInput,
    FontSpec,
    LessonInput,
    StepInput,
    TopicInput,
    assemble_epub,
    assemble_epub_bytes,
    count_navigable_anchors,
    ensure_valid_xhtml_fragment,
    normalize_step_heading,
    replace_html_named_entities,
    validate_xml_with_expat,
)


# ---------------------------------------------------------------------------
# Helpers: tiny valid PNG & minimal fake TTF bytes for offline unit tests
# ---------------------------------------------------------------------------


def _make_tiny_png(width: int = 8, height: int = 8, gray: int = 255) -> bytes:
    """Create a minimal valid 8-bit grayscale PNG without requiring Pillow."""
    sig = b"\x89PNG\r\n\x1a\n"

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    raw_rows = b"".join(b"\x00" + bytes([gray] * width) for _ in range(height))
    idat = zlib.compress(raw_rows)
    return sig + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_fake_fonts(tmp_path: Path) -> list[FontSpec]:
    fonts_dir = tmp_path / "fonts"
    fonts_dir.mkdir(parents=True, exist_ok=True)
    specs = [
        ("EduSerif", "EduSerif-Regular.ttf", "normal", "normal"),
        ("EduSerif", "EduSerif-Bold.ttf", "bold", "normal"),
        ("EduSerif", "EduSerif-Italic.ttf", "normal", "italic"),
        ("EduSerif", "EduSerif-BoldItalic.ttf", "bold", "italic"),
        ("EduMono", "EduMono-Regular.ttf", "normal", "normal"),
        ("EduMono", "EduMono-Bold.ttf", "bold", "normal"),
    ]
    out: list[FontSpec] = []
    for fam, fname, weight, style in specs:
        fpath = fonts_dir / fname
        # TrueType sfnt header bytes so it looks like a TTF binary payload
        fpath.write_bytes(b"\x00\x01\x00\x00" + fname.encode("ascii") * 16)
        out.append(FontSpec(family=fam, path=fpath, weight=weight, style=style))
    return out


def _make_synthetic_courses() -> list[CourseInput]:
    """Build a realistic multi-course Codeforces EDU synthetic dataset."""
    step1 = StepInput(
        step_id="c2-t1-l1-s1",
        step_number=1,
        title="Построение дерева отрезков",
        source_url="https://codeforces.com/edu/course/2/lesson/4/1",
        body_xhtml=(
            "<p>Дерево отрезков позволяет отвечать на запросы на отрезке "
            "[<i>l</i>, <i>r</i>) за время <i>O</i>(log<sub>2</sub> <i>n</i>) &mdash; "
            "при этом память составляет &le; 4<i>n</i>.</p>\n"
            '<div class="callout-definition">'
            '<p class="callout-title">Определение</p>'
            "<p>Каждый узел хранит ассоциативную операцию ⊕ на подотрезке.</p>"
            "</div>\n"
            '<div class="math-display">'
            '<img class="math-img" src="../images/math_segtree.png" alt="sum_{i=l}^{r-1} a_i"/>'
            "</div>\n"
            '<pre class="code-block">void build(int x, int lx, int rx) {\n'
            "  if (rx - lx == 1) { tree[x] = a[lx]; return; }\n"
            "  int m = lx + (rx - lx) / 2;\n"
            "  build(2 * x + 1, lx, m);\n"
            "  build(2 * x + 2, m, rx);\n"
            "  tree[x] = tree[2 * x + 1] + tree[2 * x + 2];\n"
            "}</pre>\n"
            '<div class="callout spoiler">'
            "<h4>Доказательство оценки памяти</h4>"
            "<p>Число вершин не превосходит 2·2<sup>⌈log<sub>2</sub> n⌉</sup> &minus; 1 &lt; 4<i>n</i>.</p>"
            "</div>\n"
            "<figure>"
            '<img src="../images/fig_tree.png" alt="Дерево отрезков"/>'
            "<figcaption>Рис. 1. Структура дерева отрезков для n = 8</figcaption>"
            "</figure>\n"
            "<table><thead><tr><th>Операция</th><th>Время</th></tr></thead>"
            "<tbody><tr><td>build</td><td>O(n)</td></tr>"
            "<tr><td>query</td><td>O(log n)</td></tr></tbody></table>"
        ),
    )

    step2 = StepInput(
        step_id="c2-t1-l1-s2",
        step_number=2,
        title="Шаг 2. Изменение элемента и запрос суммы",
        source_url="https://codeforces.com/edu/course/2/lesson/4/1/step/2",
        body_xhtml=(
            "<p>Инвариант: после обновления листа пересчитываются все предки от корня.</p>"
            "<p>Проверка NFD: " + unicodedata.normalize("NFD", "йёЙЁ") + " и сущности: &laquo;тест&raquo;&nbsp;1 & 2.</p>"
        ),
    )

    step3 = StepInput(
        step_id="c2-t2-l1-s1",
        step_number=1,
        title="Бинарный поиск по ответу",
        source_url="https://codeforces.com/edu/course/2/lesson/6/2",
        body_xhtml=(
            '<div class="callout-invariant">'
            '<p class="callout-title">Инвариант бинпоиска</p>'
            "<p><i>good</i>(<i>l</i>) = 0, <i>good</i>(<i>r</i>) = 1, <i>l</i> &lt; <i>r</i>.</p>"
            "</div>"
            "<p>На каждом шаге <i>r</i> − <i>l</i> уменьшается вдвое, пока <i>r</i> − <i>l</i> &gt; 1.</p>"
        ),
    )

    step4 = StepInput(
        step_id="c3-t1-l1-s1",
        step_number=1,
        title="Префиксные суммы в 1D и 2D",
        source_url="https://codeforces.com/edu/course/3/lesson/10/1",
        body_xhtml=(
            "<p>Сумма на отрезке [<i>l</i>, <i>r</i>) равна "
            "<i>p</i>[<i>r</i>] − <i>p</i>[<i>l</i>], где <i>p</i>[0] = 0.</p>"
            '<div class="callout video-notes">'
            "<h4>Конспект видеолекции</h4>"
            "<p>Формула включения-исключения для двумерных префиксных сумм.</p>"
            "</div>"
        ),
    )

    course1 = CourseInput(
        course_id="course-2",
        part_number=1,
        title="ITMO Academy: пилотный курс",
        subtitle="Базовые и продвинутые структуры данных",
        topics=[
            TopicInput(
                topic_id="t-segtree",
                slug="segment_tree_1",
                topic_number=1,
                title="Дерево отрезков (часть 1)",
                description="Точечные обновления и запросы на отрезке.",
                lessons=[
                    LessonInput(
                        lesson_id="l-segtree-1",
                        lesson_number=1,
                        title="Основы дерева отрезков",
                        steps=[step1, step2],
                    )
                ],
            ),
            TopicInput(
                topic_id="t-binsearch",
                slug="binary_search",
                topic_number=2,
                title="Двоичный поиск",
                lessons=[
                    LessonInput(
                        lesson_id="l-binsearch-1",
                        lesson_number=1,
                        title="Бинарный поиск по ответу",
                        steps=[step3],
                    )
                ],
            ),
        ],
    )

    course2 = CourseInput(
        course_id="course-3",
        part_number=2,
        title="Курс от сообщества",
        subtitle="Дополнительные алгоритмические разделы",
        topics=[
            TopicInput(
                topic_id="t-prefix",
                slug="prefix_sums",
                topic_number=1,
                title="Префиксные суммы и разностные массивы",
                lessons=[
                    LessonInput(
                        lesson_id="l-prefix-1",
                        lesson_number=1,
                        title="Одномерные и двумерные суммы",
                        steps=[step4],
                    )
                ],
            )
        ],
    )
    return [course1, course2]


# ---------------------------------------------------------------------------
# Unit tests: Helpers & Sanitization
# ---------------------------------------------------------------------------


def test_replace_html_named_entities_and_bare_ampersands() -> None:
    src = "<p>A &amp; B &mdash; &laquo;x &le; y&raquo;&nbsp;&lt;tag&gt; & raw &unknown;</p>"
    out = replace_html_named_entities(src)
    assert "&mdash;" not in out
    assert "&nbsp;" not in out
    assert "&le;" not in out
    assert "—" in out
    assert "«" in out
    assert "≤" in out
    assert "\u00a0" in out
    # Must parse cleanly with Expat
    validate_xml_with_expat(f"<div>{out}</div>".encode("utf-8"), "entities")


def test_ensure_valid_xhtml_fragment_repairs_malformed_html_and_strips_scripts() -> None:
    malformed = "<p>Open paragraph<br>with unclosed <b>bold<script>alert(1)</script>"
    clean, anchors, warnings = ensure_valid_xhtml_fragment(malformed)
    assert "<script" not in clean
    assert "alert(1)" not in clean
    assert anchors == 0
    assert warnings  # Recorded repair warning
    validate_xml_with_expat(f"<div>{clean}</div>".encode("utf-8"), "repaired")


def test_ensure_valid_xhtml_fragment_enforces_anchor_cap() -> None:
    # 1200 anchors on <p> tags exceeds CrossPoint's 1024 cap
    many_ids = "\n".join(f'<p id="a{i}">Row {i}</p>' for i in range(1200))
    clean, anchors, warnings = ensure_valid_xhtml_fragment(many_ids, max_anchors=900)
    assert anchors <= 900
    assert count_navigable_anchors(clean) <= 900
    assert any("anchors" in w.lower() for w in warnings)
    validate_xml_with_expat(f"<div>{clean}</div>".encode("utf-8"), "capped")


def test_normalize_step_heading_avoids_duplicate_prefix() -> None:
    assert normalize_step_heading(1, "Введение") == "Шаг 1. Введение"
    assert normalize_step_heading(2, "Шаг 2. Построение") == "Шаг 2. Построение"
    assert normalize_step_heading(3, "Step 3: Binary Search") == "Step 3: Binary Search"


# ---------------------------------------------------------------------------
# Integration tests: EPUB Assembly & CrossPoint Structural Contract
# ---------------------------------------------------------------------------


def test_assemble_epub_full_crosspoint_verification(tmp_path: Path) -> None:
    fonts = _make_fake_fonts(tmp_path)
    cover_png = _make_tiny_png(48, 80, gray=255)
    assets = [
        AssetFile(href="images/math_segtree.png", data=_make_tiny_png(120, 32, gray=240)),
        AssetFile(href="images/fig_tree.png", data=_make_tiny_png(200, 100, gray=200)),
    ]
    courses = _make_synthetic_courses()
    config = BookConfig(
        title="Codeforces EDU: Теория алгоритмов",
        subtitle="Полное издание для Xteink X4 Classic",
        language="ru",
        cover_png=cover_png,
        fonts=fonts,
    )

    out_epub = tmp_path / "test_edu_book.epub"
    res = assemble_epub(courses, config, out_epub, assets=assets)

    assert out_epub.is_file()
    assert res.course_count == 2
    assert res.topic_count == 3
    assert res.lesson_count == 3
    assert res.step_count == 4
    assert res.chapter_count == 4
    assert res.font_count == 6
    assert res.image_count == 3  # cover + math_segtree + fig_tree
    assert res.toc_max_depth >= 3
    assert res.max_anchors_found < 1024

    with zipfile.ZipFile(out_epub, "r") as zf:
        infos = zf.infolist()
        names = set(zf.namelist())

        # 1. mimetype MUST be entry #0, uncompressed, exact bytes
        assert infos[0].filename == "mimetype"
        assert infos[0].compress_type == zipfile.ZIP_STORED
        assert zf.read("mimetype") == b"application/epub+zip"

        # 2. Required core files exist
        for required in (
            "META-INF/container.xml",
            "OEBPS/content.opf",
            "OEBPS/toc.ncx",
            "OEBPS/nav.xhtml",
            "OEBPS/styles/x4c.css",
            "OEBPS/images/cover.png",
        ):
            assert required in names, f"Missing {required}"

        # 3. EVERY XML/XHTML/OPF/NCX file parses cleanly with Expat
        for name in names:
            if name.endswith((".xml", ".opf", ".ncx", ".xhtml")):
                validate_xml_with_expat(zf.read(name), label=name)

        # 4. Container points to OEBPS/content.opf
        container_root = ET.fromstring(zf.read("META-INF/container.xml"))
        rootfiles = container_root.findall(
            ".//{urn:oasis:names:tc:opendocument:xmlns:container}rootfile"
        )
        assert len(rootfiles) == 1
        assert rootfiles[0].attrib["full-path"] == "OEBPS/content.opf"

        # 5. OPF manifest, spine, cover (EPUB 2 + EPUB 3), and nav declaration
        opf_ns = {"opf": "http://www.idpf.org/2007/opf"}
        opf_root = ET.fromstring(zf.read("OEBPS/content.opf"))
        meta_cover = opf_root.findall(".//opf:metadata/opf:meta[@name='cover']", opf_ns)
        assert len(meta_cover) == 1
        cover_id = meta_cover[0].attrib["content"]

        manifest_by_id: dict[str, ET.Element] = {}
        manifest_hrefs: set[str] = set()
        for item in opf_root.findall(".//opf:manifest/opf:item", opf_ns):
            iid = item.attrib["id"]
            href = item.attrib["href"]
            manifest_by_id[iid] = item
            manifest_hrefs.add(f"OEBPS/{href}")
            assert f"OEBPS/{href}" in names, f"Manifest href missing in ZIP: OEBPS/{href}"

        assert cover_id in manifest_by_id
        assert "cover-image" in manifest_by_id[cover_id].attrib.get("properties", "")
        assert "nav" in manifest_by_id["nav"].attrib.get("properties", "")

        # Every file inside OEBPS/ (except content.opf itself) is in the manifest
        for name in names:
            if name.startswith("OEBPS/") and name != "OEBPS/content.opf":
                assert name in manifest_hrefs, f"Unlisted ZIP member: {name}"

        spine_refs = [
            el.attrib["idref"] for el in opf_root.findall(".//opf:spine/opf:itemref", opf_ns)
        ]
        assert len(spine_refs) == res.spine_count
        assert all(ref in manifest_by_id for ref in spine_refs)

        # 6. CrossPoint TocNcxParser ordering & nesting verification
        ncx_root = ET.fromstring(zf.read("OEBPS/toc.ncx"))
        ncx_ns = "{http://www.daisy.org/z3986/2005/ncx/}"

        def _check_navpoint(np: ET.Element, depth: int = 1) -> int:
            children = list(np)
            tags = [c.tag.removeprefix(ncx_ns) for c in children]
            assert tags[0] == "navLabel", f"navLabel must come first, got {tags}"
            assert tags[1] == "content", f"content must come before nested navPoints, got {tags}"
            src = children[1].attrib["src"].split("#", 1)[0]
            assert f"OEBPS/{src}" in names, f"Broken NCX src: {src}"
            max_d = depth
            for child in children[2:]:
                assert child.tag.removeprefix(ncx_ns) == "navPoint"
                max_d = max(max_d, _check_navpoint(child, depth + 1))
            return max_d

        nav_map = ncx_root.find(f"{ncx_ns}navMap")
        assert nav_map is not None
        top_nps = list(nav_map)
        assert len(top_nps) >= 4  # О книге, Оглавление, Часть I, Часть II
        observed_depth = max(_check_navpoint(np) for np in top_nps)
        assert observed_depth >= 3
        dtb_depth = ncx_root.find(f".//{ncx_ns}meta[@name='dtb:depth']")
        assert dtb_depth is not None and int(dtb_depth.attrib["content"]) == observed_depth

        # 7. CrossPoint TocNavParser verification (every <li> has direct <a> before nested <ol>)
        nav_root = ET.fromstring(zf.read("OEBPS/nav.xhtml"))
        xhtml_ns = "{http://www.w3.org/1999/xhtml}"
        epub_type_attr = "{http://www.idpf.org/2007/ops}type"
        toc_nav = next(
            el for el in nav_root.findall(f".//{xhtml_ns}nav") if el.attrib.get(epub_type_attr) == "toc"
        )

        def _check_nav_ol(ol: ET.Element) -> int:
            count = 0
            for li in ol.findall(f"{xhtml_ns}li"):
                kids = list(li)
                assert kids and kids[0].tag == f"{xhtml_ns}a", "TocNavParser requires <a> first in <li>"
                href = kids[0].attrib["href"].split("#", 1)[0]
                assert f"OEBPS/{href}" in names, f"Broken nav href: {href}"
                assert (kids[0].text or "").strip()
                count += 1
                for sub_ol in li.findall(f"{xhtml_ns}ol"):
                    count += _check_nav_ol(sub_ol)
            return count

        outer_ol = toc_nav.find(f"{xhtml_ns}ol")
        assert outer_ol is not None
        assert _check_nav_ol(outer_ol) == res.toc_entry_count

        # 8. Embedded fonts & CSS @font-face src resolution (4 EduSerif + 4 EduMath alias + 2 EduMono = 10)
        css = zf.read("OEBPS/styles/x4c.css").decode("utf-8")
        assert 'font-family: "EduSerif"' in css
        assert 'font-family: "EduMath"' in css
        assert 'font-family: "EduMono"' in css
        assert "#e8e8e8" in css  # Verified CrossPoint luminance 232 shading
        font_urls = re.findall(r'src:\s*url\("([^"]+)"\)', css)
        assert len(font_urls) == 10
        for rel_url in font_urls:
            resolved = posixpath.normpath(posixpath.join("OEBPS/styles", rel_url))
            assert resolved in names, f"CSS font url unresolved: {rel_url} -> {resolved}"

        # 9. Verify all internal <img src> and <a href> across all XHTML chapters resolve cleanly
        for name in names:
            if not name.startswith("OEBPS/text/") or not name.endswith(".xhtml"):
                continue
            text = zf.read(name).decode("utf-8")
            # Confirm NFC normalization (no decomposed Russian й/ё left)
            assert text == unicodedata.normalize("NFC", text), f"Non-NFC text in {name}"
            base_dir = posixpath.dirname(name)
            for m in re.finditer(r'\bsrc="([^"]+)"', text):
                target = posixpath.normpath(posixpath.join(base_dir, m.group(1)))
                assert target in names, f"Broken img src in {name}: {m.group(1)}"
            for m in re.finditer(r'\bhref="([^"]+)"', text):
                href_val = m.group(1).split("#", 1)[0]
                if not href_val or href_val.startswith(("http://", "https://", "mailto:")):
                    continue
                target = posixpath.normpath(posixpath.join(base_dir, href_val))
                assert target in names, f"Broken internal href in {name}: {m.group(1)}"

        # 10. Confirm step breadcrumb & rich semantic elements survived cleanly
        step1_xhtml = zf.read("OEBPS/text/p01_t01_l01_s01.xhtml").decode("utf-8")
        assert "step-breadcrumb" in step1_xhtml
        assert "ITMO Academy: пилотный курс · Дерево отрезков (часть 1) · Основы дерева отрезков" in step1_xhtml
        assert "callout-definition" in step1_xhtml
        assert "callout spoiler" in step1_xhtml
        assert "code-block" in step1_xhtml
        assert "../images/math_segtree.png" in step1_xhtml
        assert "../images/fig_tree.png" in step1_xhtml
        # Confirm no duplicate "Шаг 2. Шаг 2." in step 2
        step2_xhtml = zf.read("OEBPS/text/p01_t01_l01_s02.xhtml").decode("utf-8")
        assert "<h1>Шаг 2. Изменение элемента и запрос суммы</h1>" in step2_xhtml
        assert "Шаг 2. Шаг 2." not in step2_xhtml


# ---------------------------------------------------------------------------
# End-to-End build_book.py Pipeline Test on Synthetic corpus.json
# ---------------------------------------------------------------------------


def test_build_all_books_from_canonical_corpus_json(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    img_dir = data_dir / "assets" / "images"
    img_dir.mkdir(parents=True)
    sample_img = img_dir / "img_abcd1234.png"
    sample_img.write_bytes(_make_tiny_png(160, 90, gray=220))

    fonts_dir = tmp_path / "fonts"
    fonts_dir.mkdir()
    (fonts_dir / "DejaVuSerif.ttf").write_bytes(b"\x00\x01\x00\x00SERIF" * 10)
    (fonts_dir / "DejaVuSerif-Bold.ttf").write_bytes(b"\x00\x01\x00\x00SERIFB" * 10)
    (fonts_dir / "DejaVuSansMono.ttf").write_bytes(b"\x00\x01\x00\x00MONO" * 10)

    corpus = {
        "schema_version": "1.0",
        "generated_at": "2026-12-23T18:00:00Z",
        "source": "codeforces-edu",
        "stats": {
            "courses_count": 2,
            "topics_count": 2,
            "lessons_count": 2,
            "steps_count": 2,
            "total_images": 1,
            "total_formulas": 3,
            "total_code_blocks": 1,
            "total_words": 120,
        },
        "courses": [
            {
                "id": "2",
                "slug": "itmo_academy",
                "title": "ITMO Academy: пилотный курс",
                "subtitle": "Алгоритмы и структуры данных",
                "url": "https://codeforces.com/edu/course/2",
                "order": 1,
                "topics": [
                    {
                        "id": "c2-t1",
                        "slug": "suffix_array",
                        "title": "Суффиксный массив",
                        "description": "Сортировка циклических сдвигов и LCP.",
                        "url": "https://codeforces.com/edu/course/2/lesson/2",
                        "order": 1,
                        "lessons": [
                            {
                                "id": "c2-t1-l1",
                                "slug": "step_1",
                                "title": "Построение за O(n log n)",
                                "url": "https://codeforces.com/edu/course/2/lesson/2/1",
                                "order": 1,
                                "steps": [
                                    {
                                        "id": "c2-l2-s1",
                                        "slug": "suffix_array_build",
                                        "order": 1,
                                        "course_id": "2",
                                        "course_title": "ITMO Academy: пилотный курс",
                                        "topic_id": "c2-t1",
                                        "topic_title": "Суффиксный массив",
                                        "lesson_id": "c2-t1-l1",
                                        "lesson_title": "Построение за O(n log n)",
                                        "step_number": 1,
                                        "title": "Классы эквивалентности",
                                        "url": "https://codeforces.com/edu/course/2/lesson/2/1",
                                        "content_kind": "written_theory",
                                        "language": "ru",
                                        "body_html": (
                                            "<p>Отсортируем подстроки длины $$$2^k$$$ за время $$$O(n \\log_2 n)$$$, "
                                            "при условии $$$a_{i+1} \\le b_j$$$.</p>"
                                            "<p>$$\\sum_{i=l}^{r-1} \\frac{a_i}{2^k}$$</p>"
                                            "<figure>"
                                            '<img src="assets/images/img_abcd1234.png" alt="Суффиксы"/>'
                                            "<figcaption>Сортировка суффиксов</figcaption>"
                                            "</figure>"
                                            "<pre><code>for (int k = 0; (1 &lt;&lt; k) &lt; n; ++k) { sort(order.begin(), order.end(), cmp_classes); }</code></pre>"
                                        ),
                                        "formula_count": 2,
                                        "code_block_count": 1,
                                        "word_count": 70,
                                    }
                                ],
                            }
                        ],
                    }
                ],
            },
            {
                "id": "3",
                "slug": "community_course",
                "title": "Курс от сообщества",
                "subtitle": "Дополнительные темы",
                "url": "https://codeforces.com/edu/course/3",
                "order": 2,
                "topics": [
                    {
                        "id": "c3-t1",
                        "slug": "prefix_sums",
                        "title": "Префиксные суммы",
                        "description": "Быстрые суммы на отрезках.",
                        "url": "https://codeforces.com/edu/course/3/lesson/10",
                        "order": 1,
                        "lessons": [
                            {
                                "id": "c3-t1-l1",
                                "slug": "intro",
                                "title": "Введение",
                                "url": "https://codeforces.com/edu/course/3/lesson/10/1",
                                "order": 1,
                                "steps": [
                                    {
                                        "id": "c3-l10-s1",
                                        "slug": "prefix_1d",
                                        "order": 1,
                                        "course_id": "3",
                                        "course_title": "Курс от сообщества",
                                        "topic_id": "c3-t1",
                                        "topic_title": "Префиксные суммы",
                                        "lesson_id": "c3-t1-l1",
                                        "lesson_title": "Введение",
                                        "step_number": 1,
                                        "title": "Массив префиксных сумм",
                                        "url": "https://codeforces.com/edu/course/3/lesson/10/1",
                                        "content_kind": "written_theory",
                                        "language": "ru",
                                        "body_html": "<p>Сумма равна <i>p</i>[<i>r</i>] − <i>p</i>[<i>l</i>].</p>",
                                        "formula_count": 1,
                                        "code_block_count": 0,
                                        "word_count": 50,
                                    }
                                ],
                            }
                        ],
                    }
                ],
            },
        ],
    }

    corpus_path = data_dir / "corpus.json"
    corpus_path.write_text(json.dumps(corpus, ensure_ascii=False, indent=2), encoding="utf-8")

    output_dir = tmp_path / "output"
    cache_dir = tmp_path / "cache"

    report = build_all_books(
        corpus_path=corpus_path,
        data_dir=data_dir,
        fonts_dir=fonts_dir,
        output_dir=output_dir,
        cache_dir=cache_dir,
        build_topics=True,
    )

    master_epub = output_dir / MASTER_EPUB_FILENAME
    report_json = output_dir / "build_report.json"
    assert master_epub.is_file()
    assert report_json.is_file()
    assert report["master_book"]["course_count"] == 2
    assert report["master_book"]["topic_count"] == 2
    assert report["master_book"]["step_count"] == 2
    assert report["master_book"]["font_count"] == 3
    assert report["topic_books_count"] == 2

    # Check per-topic pocket books exist and are valid EPUBs with only their own images
    topic_1_path = output_dir / "topics" / "01_suffix_array.epub"
    topic_2_path = output_dir / "topics" / "02_prefix_sums.epub"
    assert topic_1_path.is_file()
    assert topic_2_path.is_file()

    with zipfile.ZipFile(topic_1_path, "r") as zf1:
        assert zf1.infolist()[0].filename == "mimetype"
        assert zf1.infolist()[0].compress_type == zipfile.ZIP_STORED
        t1_imgs = [
            n for n in zf1.namelist()
            if n.startswith("OEBPS/images/") and n != "OEBPS/images/cover.png"
        ]
        # 1 processed diagram + 1 rendered display-math PNG
        assert len(t1_imgs) == 2
        step_html_1 = zf1.read("OEBPS/text/p01_t01_l01_s01.xhtml").decode("utf-8")
        for img_path in t1_imgs:
            assert f"../images/{Path(img_path).name}" in step_html_1
        # Zero raw LaTeX leaks
        assert "$$$" not in step_html_1
        assert "\\frac" not in step_html_1
        assert "\\le" not in step_html_1
        assert "≤" in step_html_1
        # Code block wrapped to <= 42 chars per line per x4c_epub_spec.md §4.3
        pre_match = re.search(r"<pre[^>]*>(.*?)</pre>", step_html_1, re.DOTALL)
        assert pre_match is not None
        import html as _html

        pre_lines = _html.unescape(pre_match.group(1)).splitlines()
        assert len(pre_lines) >= 2
        assert all(len(line) <= 42 for line in pre_lines)
        for name in zf1.namelist():
            if name.endswith((".xml", ".opf", ".ncx", ".xhtml")):
                validate_xml_with_expat(zf1.read(name), label=f"t1:{name}")

    with zipfile.ZipFile(topic_2_path, "r") as zf2:
        assert zf2.infolist()[0].filename == "mimetype"
        # Topic 2 does NOT reference topic 1's diagram — pocket book stays lightweight!
        t2_imgs = [
            n for n in zf2.namelist()
            if n.startswith("OEBPS/images/") and n != "OEBPS/images/cover.png"
        ]
        assert len(t2_imgs) == 0
        for name in zf2.namelist():
            if name.endswith((".xml", ".opf", ".ncx", ".xhtml")):
                validate_xml_with_expat(zf2.read(name), label=f"t2:{name}")
