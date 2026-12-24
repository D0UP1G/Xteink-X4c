"""Comprehensive pytest suite for cf_parser, video_notes, and corpus_builder."""

from __future__ import annotations

import base64
import json
import struct
import sys
import xml.parsers.expat
import zlib
from pathlib import Path

import pytest

# Ensure edu-book/src is importable regardless of working directory
_SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

import cf_parser  # noqa: E402
import corpus_builder  # noqa: E402
import video_notes  # noqa: E402


def _make_valid_png(w: int = 16, h: int = 16, gray: int = 180) -> bytes:
    """Create a strictly valid, CRC-verified opaque 8-bit grayscale PNG."""

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + bytes([gray] * w) for _ in range(h))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )


_PNG_1X1 = _make_valid_png(16, 16, 180)
_PNG_1X1_B = _make_valid_png(24, 16, 85)


def _assert_valid_xml_fragment(fragment: str) -> None:
    """Assert that an XHTML fragment parses cleanly with expat (CrossPoint's exact XML parser)."""
    parser = xml.parsers.expat.ParserCreate()
    wrapped = f"<root>{fragment}</root>".encode("utf-8")
    parser.Parse(wrapped, True)


# ---------------------------------------------------------------------------
# 1. Syllabus & Practice Exclusion Tests
# ---------------------------------------------------------------------------


def test_parse_courses_catalog_and_syllabus_excludes_practice_and_chrome():
    catalog_html = """
    <html><body>
      <div id="header"><a href="/profile/dpg">dpg</a><a href="/logout">Выйти</a></div>
      <div id="sidebar">
        <div class="sidebox"><a href="/edu/course/999">Sidebar link (ignore)</a></div>
      </div>
      <div id="pageContent">
        <div class="edu-course">
          <a href="/edu/course/2?locale=ru">ITMO Academy: пилотный курс</a>
          <p class="edu-course-description">Базовые и продвинутые алгоритмы</p>
        </div>
        <div class="edu-course">
          <a href="/edu/course/3">Курс от сообщества</a>
          <p class="edu-course-description">Лекции от участников сообщества</p>
        </div>
        <a href="/problemset/problem/1/A">Задачи</a>
        <a href="/contest/1900/standings">Standings</a>
      </div>
    </body></html>
    """
    courses = cf_parser.parse_courses_catalog(catalog_html)
    assert [c.id for c in courses] == ["2", "3"]
    assert courses[0].title == "ITMO Academy: пилотный курс"
    assert courses[0].subtitle == "Базовые и продвинутые алгоритмы"
    assert courses[0].url == "https://codeforces.com/edu/course/2"
    assert courses[1].slug == "kurs-ot-soobshchestva"

    syllabus_html = """
    <html><body>
      <div id="sidebar"><a href="/edu/course/2/lesson/99/1">Sidebar step (ignore)</a></div>
      <div id="pageContent">
        <h1>ITMO Academy: пилотный курс</h1>
        <p class="edu-course-description">Алгоритмы и структуры данных</p>
        <h2>Двоичный поиск</h2>
        <div class="edu-lesson">
          <a href="/edu/course/2/lesson/6/1">Как работает двоичный поиск</a>
          <a href="/edu/course/2/lesson/6/1/practice">Практика (4)</a>
          <a href="/edu/course/2/lesson/6/1/practice/contest/283911/problems">Problems</a>
          <a href="/edu/course/2/lesson/6/2">Двоичный поиск по ответу: применение к задачам</a>
          <a href="/edu/course/2/lesson/6/2/practice">Практика</a>
          <a href="/edu/course/2/lesson/6/2/standings">Положение</a>
          <a href="/edu/course/2/lesson/6/2/submissions">Посылки</a>
          <a href="/edu/course/2/lesson/6/2/status">Status</a>
        </div>
        <div class="edu-practice">
          <a href="/edu/course/2/lesson/6/3">Should be stripped by .edu-practice</a>
        </div>
      </div>
    </body></html>
    """
    syl = cf_parser.parse_course_syllabus("2", syllabus_html)
    assert syl.title == "ITMO Academy: пилотный курс"
    assert len(syl.topics) == 1
    assert syl.topics[0].title == "Двоичный поиск"
    assert syl.topics[0].slug == "dvoichnyi-poisk"
    steps = syl.topics[0].lessons[0].steps
    assert len(steps) == 2
    assert [s.url for s in steps] == [
        "https://codeforces.com/edu/course/2/lesson/6/1",
        "https://codeforces.com/edu/course/2/lesson/6/2",
    ]
    # Legitimate theory title mentioning "задачам" MUST be preserved!
    assert "применение к задачам" in steps[1].title


def test_parse_lesson_overview_and_practice_page_detection():
    lesson_html = """
    <html><body>
      <div id="pageContent">
        <h1>Z-функция</h1>
        <p class="edu-lesson-description">Линейный алгоритм вычисления Z-функции.</p>
        <ul>
          <li><a href="/edu/course/2/lesson/3/1">Шаг 1. Определение Z-функции</a></li>
          <li><a href="/edu/course/2/lesson/3/1/practice">Практика</a></li>
          <li><a href="/edu/course/2/lesson/3/2">Шаг 2. Быстрое вычисление</a></li>
          <li><a href="/edu/course/2/lesson/3/2/theory">Шаг 2. Быстрое вычисление (дубль)</a></li>
        </ul>
      </div>
    </body></html>
    """
    title, desc, steps = cf_parser.parse_lesson_overview("2", "3", lesson_html)
    assert title == "Z-функция"
    assert "Линейный алгоритм" in desc
    assert len(steps) == 2
    assert steps[0].step_number == 1
    assert steps[1].step_number == 2

    # Practice / problem page detection
    problem_html = """
    <html><body><div id="pageContent">
      <div class="problem-statement">
        <div class="header">
          <div class="title">A. Двоичный поиск</div>
          <div class="time-limit">2 seconds</div>
          <div class="memory-limit">256 megabytes</div>
        </div>
        <p>Реализуйте двоичный поиск.</p>
      </div>
    </div></body></html>
    """
    assert cf_parser.is_practice_or_problem_page("https://codeforces.com/edu/course/2/lesson/6/1/practice", "<html></html>") is True
    assert cf_parser.is_practice_or_problem_page("https://codeforces.com/edu/course/2/lesson/6/1", problem_html) is True
    assert cf_parser.is_practice_or_problem_page("https://codeforces.com/edu/course/2/lesson/6/1", "<div class='ttypography'><p>Теория</p></div>") is False


# ---------------------------------------------------------------------------
# 2. Math (6-dollar, 3-dollar, raw `<`, MathJax v2 DOM, .tex-span)
# ---------------------------------------------------------------------------


def test_six_dollar_display_three_dollar_inline_and_unescaped_angles():
    step_html = """
    <html><head><title>Двоичный поиск - Codeforces</title></head>
    <body>
      <div id="pageContent">
        <div class="ttypography">
          <h1>Двоичный поиск</h1>
          <p>Если $$$i<n$$$ и $$$a_i <= x$$$ и $$$j>0$$$, то проверяем сумму:
          $$$$$$S = \\sum_{i=0}^{n-1} a_i, \\quad a_i < b_i \\text{ при } i < n$$$$$$
          и получаем $$$O(\\log_2 n)$$$.</p>
          <p>Также используется <span class="tex-span"><i>a</i><sub>0</sub> ≤ <i>a</i><sub><i>n</i>−1</sub></span>.</p>
        </div>
      </div>
    </body></html>
    """
    doc = cf_parser.parse_step_page(
        step_html,
        url="https://codeforces.com/edu/course/2/lesson/6/1",
        course_id="2",
        course_title="ITMO Academy: пилотный курс",
        topic_title="Двоичный поиск",
    )
    _assert_valid_xml_fragment(doc.body_html)

    # Duplicate H1 stripped
    assert "<h1>" not in doc.body_html
    # 6-dollar normalized to clean standalone display math `<p>$$...$$</p>`, NEVER `$$$$$$`!
    assert "$$$$$$" not in doc.body_html
    assert "<p>$$S = \\sum_{i=0}^{n-1} a_i, \\quad a_i &lt; b_i \\text{ при } i &lt; n$$</p>" in doc.body_html
    # Unescaped `<` inside `$$$i<n$$$` did NOT get eaten as an HTML tag!
    assert "$$$i&lt;n$$$" in doc.body_html
    assert "$$$a_i &lt;= x$$$" in doc.body_html
    assert "$$$j&gt;0$$$" in doc.body_html
    assert "$$$O(\\log_2 n)$$$" in doc.body_html
    # Legacy .tex-span preserved cleanly
    assert '<span class="tex-span"><i>a</i><sub>0</sub> ≤ <i>a</i><sub><i>n</i>−1</sub></span>' in doc.body_html
    assert doc.display_formula_count == 1
    assert doc.inline_formula_count == 5  # 4 inline $$$ + 1 .tex-span
    assert doc.formula_count == 6


def test_live_browser_mathjax_v2_and_katex_dom_recovery():
    mathjax_html = """
    <html><body><div id="pageContent"><div class="ttypography">
      <p>Время работы равно
        <span class="MathJax_Preview"></span>
        <span class="MathJax" id="MathJax-Element-1-Frame"><span class="math">O(n log n)</span></span>
        <script type="math/tex" id="MathJax-Element-1">O(n \\log n)</script>.
      </p>
      <div class="MathJax_Display">
        <span class="MathJax" id="MathJax-Element-2-Frame"><span class="math">rendered</span></span>
      </div>
      <script type="math/tex; mode=display" id="MathJax-Element-2">\\begin{cases} 0, & i = 0 \\\\ z[i-l], & i < r \\end{cases}</script>
      <p>Формула KaTeX:
        <span class="katex"><span class="katex-mathml"><math><semantics><annotation encoding="application/x-tex">a_i \\le b_i</annotation></semantics></math></span><span class="katex-html">visual</span></span>
      </p>
    </div></div></body></html>
    """
    doc = cf_parser.parse_step_page(
        mathjax_html,
        url="https://codeforces.com/edu/course/2/lesson/3/2",
        title_hint="Вычисление Z-функции",
    )
    _assert_valid_xml_fragment(doc.body_html)

    assert "MathJax" not in doc.body_html
    assert "visual" not in doc.body_html
    assert "$$$O(n \\log n)$$$" in doc.body_html
    assert "<p>$$\\begin{cases} 0, &amp; i = 0 \\\\ z[i-l], &amp; i &lt; r \\end{cases}$$</p>" in doc.body_html
    assert "$$$a_i \\le b_i$$$" in doc.body_html
    assert doc.inline_formula_count == 2
    assert doc.display_formula_count == 1


# ---------------------------------------------------------------------------
# 3. Spoilers, Verbatim Code Blocks, Prettify Linenums, Tables, Images
# ---------------------------------------------------------------------------


def test_spoilers_code_blocks_tables_and_images():
    step_html = """
    <html><body>
      <div id="pageContent">
        <div class="edu-theory">
          <h1>Дерево отрезков</h1>
          <h2>Реализация на C++</h2>
          <pre class="prettyprint lang-cpp"><ol class="linenums"><li class="L0"><span class="kwd">vector</span>&lt;<span class="kwd">pair</span>&lt;int, int&gt;&gt; a_i;</li><li class="L1"><span class="com">// $$$not_math$$$ &amp;&amp; a_i &lt; b_i</span></li><li class="L2">for (int i = 0; i &lt; n; ++i) sum += a_i[i].first;</li></ol></pre>
          <p>Инлайн-код: <code>a_i &lt; b_i &amp;&amp; $$$raw$$$</code>.</p>
          <div class="spoiler">
            <b class="spoiler-title">Доказательство корректности</b>
            <div class="spoiler-content" style="display: none;">
              <p>Инвариант выполняется при $$$l &lt; r$$$.</p>
              <blockquote><p>Замечание: число вершин не превосходит $$$4n$$$.</p></blockquote>
            </div>
          </div>
          <details>
            <summary>Подсказка</summary>
            <p>Используйте битовый сдвиг <code>2 * x + 1</code>.</p>
          </details>
          <table>
            <thead><tr><th>Операция</th><th>Время</th></tr></thead>
            <tbody>
              <tr><td>Построение</td><td>$$$O(n)$$$</td></tr>
              <tr><td>Запрос суммы</td><td>$$$O(\\log n)$$$</td></tr>
            </tbody>
          </table>
          <figure>
            <img src="/predownloaded/segtree.png" alt="Схема дерева отрезков" width="400" height="220" />
            <figcaption>Рис. 1. Дерево отрезков на массиве длины 8.</figcaption>
          </figure>
          <img src="/static/images/icons/star_yellow.png" alt="icon" width="16" height="16" />
          <hr />
          <div class="comments"><p>Комментарий пользователя: не должно попасть!</p></div>
        </div>
      </div>
    </body></html>
    """
    img_map = {
        "https://codeforces.com/predownloaded/segtree.png": "assets/images/img_123456789abc.png",
    }
    doc = cf_parser.parse_step_page(
        step_html,
        url="https://codeforces.com/edu/course/2/lesson/4/1",
        image_map=img_map,
    )
    _assert_valid_xml_fragment(doc.body_html)

    # Prettify linenums preserved with real newlines & verbatim C++ syntax!
    assert '<pre><code class="language-cpp">vector&lt;pair&lt;int, int&gt;&gt; a_i;\n// $$$not_math$$$ &amp;&amp; a_i &lt; b_i\nfor (int i = 0; i &lt; n; ++i) sum += a_i[i].first;</code></pre>' in doc.body_html
    assert "<code>a_i &lt; b_i &amp;&amp; $$$raw$$$</code>" in doc.body_html
    # Code blocks did NOT inflate formula_count!
    assert doc.code_block_count == 1
    assert doc.inline_formula_count == 4  # l<r, 4n, O(n), O(\log n)

    # Spoilers expanded to readable E-Ink callouts without display:none
    assert 'display: none' not in doc.body_html
    assert '<div class="callout spoiler">\n<h4>Доказательство корректности</h4>' in doc.body_html
    assert '<div class="callout spoiler">\n<h4>Подсказка</h4>' in doc.body_html
    assert "<blockquote>" in doc.body_html
    assert doc.spoiler_count == 2

    # Table & HR preserved
    assert "<table>" in doc.body_html
    assert "<thead>" in doc.body_html
    assert "<hr />" in doc.body_html
    assert doc.table_count == 1

    # Content image mapped to local asset, UI star icon filtered out!
    assert len(doc.images) == 1
    assert doc.images[0].local_path == "assets/images/img_123456789abc.png"
    assert doc.images[0].caption == "Рис. 1. Дерево отрезков на массиве длины 8."
    assert 'src="assets/images/img_123456789abc.png"' in doc.body_html
    assert "star_yellow" not in doc.body_html
    # Comments stripped
    assert "Комментарий пользователя" not in doc.body_html


# ---------------------------------------------------------------------------
# 4. Video Subtitles (VTT / SRT / JSON) & Video-Only Placeholder
# ---------------------------------------------------------------------------


def test_vtt_subtitle_merging_dedupes_rolling_captions_and_strips_noise():
    vtt = """WEBVTT
Kind: captions
Language: ru

NOTE Generated captions

00:00:00.000 --> 00:00:02.500 align:start position:0%
[музыка] <c>Сегодня мы</c> разберём двоичный поиск

00:00:02.500 --> 00:00:05.000
разберём двоичный поиск по массиву, эээ,

00:00:05.000 --> 00:00:07.800
который <00:00:05.500><c>уже отсортирован</c> по неубыванию.

00:00:12.000 --> 00:00:15.000
Поддерживаем два указателя l и и r.

00:00:15.000 --> 00:00:18.200
На каждом шаге делим отрезок пополам и получаем O(log n).
"""
    res = video_notes.build_video_notes_html(
        vtt,
        title="Как работает двоичный поиск",
        video_url="https://video.codeforces.com/edu/bs1.mp4",
    )
    assert res.format == "vtt"
    assert res.language == "ru"
    assert res.cue_count == 5
    # Pause gap (7.8s -> 12.0s = 4.2s) creates 2 clean paragraphs!
    assert len(res.paragraphs) == 2
    # Rolling overlap "разберём двоичный поиск" NOT duplicated, filler "эээ" & "[музыка]" stripped
    assert res.paragraphs[0].count("разберём двоичный поиск") == 1
    assert "музыка" not in res.plain_text.lower()
    assert "эээ" not in res.plain_text.lower()
    # Stutter "и и" fixed to single "и"
    assert "и и" not in res.paragraphs[1]
    assert "O(log n)" in res.paragraphs[1]
    _assert_valid_xml_fragment(res.html)
    assert '<div class="callout video-notes">' in res.html


def test_srt_and_json3_transcripts_and_video_only_placeholder():
    srt = """1
00:00:01,000 --> 00:00:03,500
{\\an8}Welcome to the <i>Suffix Array</i> lecture.

2
00:00:03,600 --> 00:00:06,200
[music] We sort all cyclic shifts in O(n log n) time.
"""
    res_srt = video_notes.build_video_notes_html(srt, title="Suffix Array")
    assert res_srt.format == "srt"
    assert res_srt.language == "en"
    assert "Suffix Array" in res_srt.plain_text
    assert "O(n log n)" in res_srt.plain_text
    assert "\\an8" not in res_srt.plain_text
    _assert_valid_xml_fragment(res_srt.html)

    yt_json3 = {
        "events": [
            {"tStartMs": 1000, "dDurationMs": 2000, "segs": [{"utf8": "Рассмотрим "}, {"utf8": "структуру СНМ."}]},
            {"tStartMs": 7000, "dDurationMs": 3000, "segs": [{"utf8": "Операции get и union работают почти за O(1)."}]},
        ]
    }
    res_j3 = video_notes.build_video_notes_html(yt_json3, title="СНМ")
    assert res_j3.format == "json"
    assert len(res_j3.paragraphs) == 2
    assert "структуру СНМ." in res_j3.paragraphs[0]
    _assert_valid_xml_fragment(res_j3.html)

    # Video-only step HTML (no written prose, no transcript)
    video_only_html = """
    <html><body><div id="pageContent">
      <h1>Суффиксный массив — введение</h1>
      <video controls data-duration="742">
        <source src="https://video.codeforces.com/edu/sa_1.mp4" type="video/mp4" />
        <track kind="subtitles" srclang="ru" src="/edu/subs/sa_1.vtt" />
      </video>
      <a href="/edu/slides/sa_1.pdf">Слайды к лекции (PDF)</a>
    </div></body></html>
    """
    doc = cf_parser.parse_step_page(
        video_only_html,
        url="https://codeforces.com/edu/course/2/lesson/2/1",
        course_id="2",
        course_title="ITMO Academy: пилотный курс",
        topic_title="Суффиксный массив",
    )
    _assert_valid_xml_fragment(doc.body_html)
    assert doc.content_kind == "video_only"
    assert len(doc.videos) == 1
    assert doc.videos[0].provider == "codeforces"
    assert doc.videos[0].subtitles[0]["url"] == "https://codeforces.com/edu/subs/sa_1.vtt"
    assert len(doc.slides) == 1
    assert "video-placeholder" in doc.body_html
    assert "https://codeforces.com/edu/course/2/lesson/2/1" in doc.body_html
    assert "Слайды к лекции (PDF)" in doc.body_html


# ---------------------------------------------------------------------------
# 5. End-to-End Corpus Builder + Local EDU Dir Export
# ---------------------------------------------------------------------------


def test_corpus_builder_end_to_end_and_local_edu_dir_export(tmp_path: Path):
    # Create a local dumped image file too
    local_img = tmp_path / "diagram2.png"
    local_img.write_bytes(_PNG_1X1_B)

    raw_dump = {
        "courses": [
            {
                "id": "2",
                "url": "https://codeforces.com/edu/course/2",
                "html": """
                <html><body><div id="pageContent">
                  <h1>ITMO Academy: пилотный курс</h1>
                  <p class="edu-course-description">Курс по алгоритмам ИТМО</p>
                  <div class="edu-lesson"><a href="/edu/course/2/lesson/6">Двоичный поиск</a></div>
                  <div class="edu-lesson"><a href="/edu/course/2/lesson/7">СНМ</a></div>
                </div></body></html>
                """,
            },
            {
                "id": "3",
                "url": "https://codeforces.com/edu/course/3",
                "title": "Курс от сообщества",
                "subtitle": "Дополнительные темы",
            },
        ],
        "lessons": [
            {
                "course_id": "2",
                "lesson_num": "6",
                "url": "https://codeforces.com/edu/course/2/lesson/6",
                "html": """
                <html><body><div id="pageContent">
                  <h1>Двоичный поиск</h1>
                  <a href="/edu/course/2/lesson/6/1">Как работает двоичный поиск</a>
                  <a href="/edu/course/2/lesson/6/1/practice">Практика</a>
                  <a href="/edu/course/2/lesson/6/2">Видеолекция по бинпоиску</a>
                </div></body></html>
                """,
            }
        ],
        "steps": [
            {
                "url": "https://codeforces.com/edu/course/2/lesson/6/1",
                "html": """
                <html><body><div id="pageContent"><div class="ttypography">
                  <h1>Как работает двоичный поиск</h1>
                  <p>Ищем элемент в массиве за $$$O(\\log n)$$$.</p>
                  <p>$$$$$$m = \\left\\lfloor \\frac{l + r}{2} \\right\\rfloor$$$$$$</p>
                  <pre class="lang-cpp"><code>int m = (l + r) / 2; // l &lt; r</code></pre>
                  <img src="https://codeforces.com/predownloaded/bs1.png" alt="Диаграмма" />
                  <img src="https://codeforces.com/predownloaded/bs1_dup.png" alt="Дубль" />
                </div></div></body></html>
                """,
            },
            {
                "url": "https://codeforces.com/edu/course/2/lesson/6/2",
                "html": """
                <html><body><div id="pageContent">
                  <h1>Видеолекция по бинпоиску</h1>
                  <iframe src="https://www.youtube.com/embed/dQw4w9WgXcQ" title="Binary Search"></iframe>
                </div></body></html>
                """,
            },
            {
                # Video-only step without subtitles in Topic СНМ
                "url": "https://codeforces.com/edu/course/2/lesson/7/1",
                "title": "Введение в СНМ",
                "html": """
                <html><body><div id="pageContent">
                  <h1>Введение в СНМ</h1>
                  <video><source src="https://video.codeforces.com/dsu1.mp4" /></video>
                </div></body></html>
                """,
            },
            {
                # Community course step with local file image
                "url": "https://codeforces.com/edu/course/3/lesson/1/1",
                "topic_title": "Префиксные суммы и задачи на отрезки",
                "lesson_title": "Одномерные префиксные суммы",
                "html": """
                <html><body><div id="pageContent"><div class="ttypography">
                  <h1>Одномерные префиксные суммы</h1>
                  <p>Сумма на отрезке $$$[l, r)$$$ равна $$$p_r - p_l$$$.</p>
                  <img src="https://codeforces.com/predownloaded/pref.png" alt="Префиксы" />
                </div></div></body></html>
                """,
            },
            {
                # Practice page MUST be strictly excluded!
                "url": "https://codeforces.com/edu/course/2/lesson/6/1/practice",
                "html": "<div class='problem-statement'><div class='time-limit'>1s</div><p>Task A</p></div>",
            },
        ],
        "images": {
            "https://codeforces.com/predownloaded/bs1.png": "data:image/png;base64," + base64.b64encode(_PNG_1X1).decode(),
            # Same bytes as bs1.png -> deduplicated on disk!
            "https://codeforces.com/predownloaded/bs1_dup.png": {"data_b64": base64.b64encode(_PNG_1X1).decode(), "content_type": "image/png"},
            "https://codeforces.com/predownloaded/pref.png": str(local_img),
        },
        "subtitles": {
            "https://codeforces.com/edu/course/2/lesson/6/2": (
                "WEBVTT\n\n00:00:00.000 --> 00:00:03.000\n"
                "Двоичный поиск по ответу позволяет решать задачи оптимизации.\n"
            )
        },
    }

    out_dir = tmp_path / "data"
    corpus, report = corpus_builder.build_corpus_from_dump(raw_dump, output_dir=out_dir, base_dir=tmp_path)

    assert (out_dir / "corpus.json").is_file()
    assert (out_dir / "coverage_report.json").is_file()

    st = corpus["stats"]
    assert st["courses_count"] == 2
    assert st["topics_count"] == 3
    assert st["steps_count"] == 4
    assert st["written_theory_steps"] == 2
    assert st["transcribed_video_steps"] == 1
    assert st["video_only_steps"] == 1
    assert st["excluded_pages_count"] == 1
    # 3 image refs across steps, 2 unique PNG files on disk due to SHA-256 deduplication
    assert st["total_images"] == 3
    assert st["downloaded_unique_images"] == 2
    assert st["missing_local_images"] == 0

    # Verify EVERY generated step body_html is strictly valid XML for expat!
    all_steps = [
        step
        for c in corpus["courses"]
        for t in c["topics"]
        for ls in t["lessons"]
        for step in ls["steps"]
    ]
    assert len(all_steps) == 4
    for step in all_steps:
        _assert_valid_xml_fragment(step["body_html"])
        assert "Task A" not in step["body_html"]
        for img in step["images"]:
            assert (out_dir / img["local_path"]).is_file()

    summary_str = corpus_builder.format_coverage_report(report)
    assert "Courses: 2" in summary_str
    assert "Excluded practice/problem pages: 1" in summary_str

    # Export local_edu_dir and verify rpi-hub layout compatibility
    local_dir = tmp_path / "local_edu_dir"
    corpus_builder.export_local_edu_dir(corpus, local_dir)
    course_jsons = sorted(local_dir.glob("*/course.json"))
    lesson_jsons = sorted(local_dir.glob("*/*/lesson.json"))
    md_files = sorted(local_dir.glob("*/*/*.md"))
    assert len(course_jsons) == 2
    assert len(lesson_jsons) == 3
    assert len(md_files) == 4
    # Verify course.json & lesson.json structure and Markdown heading
    cmeta = json.loads(course_jsons[0].read_text(encoding="utf-8"))
    assert cmeta["title"] == "ITMO Academy: пилотный курс"
    md_sample = md_files[0].read_text(encoding="utf-8")
    assert md_sample.startswith("# ")
    assert "```cpp" in md_sample
    assert "$$$O(\\log n)$$$" in md_sample

    # Verify rpi-hub CodeforcesEduService can scan the exported local_edu_dir with 0 dropped steps!
    rpi_hub_root = Path(__file__).resolve().parents[2] / "rpi-hub"
    if rpi_hub_root.is_dir():
        sys.path.insert(0, str(rpi_hub_root))
        from rpi_hub.config import CodeforcesConfig
        from rpi_hub.services.codeforces_service import CodeforcesEduService

        svc = CodeforcesEduService(
            CodeforcesConfig(session_path=str(tmp_path / "sess.json"), local_edu_dir=str(local_dir))
        )
        local_courses, mats_by_id = svc._scan_local_courses()
        assert len(local_courses) == 2
        assert len(mats_by_id) == 4


def test_edge_cases_currency_nested_spoilers_nested_lists_and_cli(tmp_path: Path):
    html_src = """
    <html><body><div id="pageContent"><div class="ttypography">
      <p>Цена $5 и \\$10 не являются формулами, а $$$x + y$$$ и $$$a \\le b$$$ — формулы.</p>
      <ul>
        <li>Первый пункт с $$$n \\ge 1$$$
          <ol>
            <li>Подпункт А</li>
            <li>Подпункт Б с <code>a_i &lt; b_i</code></li>
          </ol>
        </li>
        <li>Второй пункт</li>
      </ul>
      <div class="spoiler">
        <div class="spoiler-title">Внешний спойлер</div>
        <div class="spoiler-content" style="display: none;">
          <p>Текст внешнего спойлера.</p>
          <div class="spoiler">
            <div class="spoiler-title">Внутренний спойлер</div>
            <div class="spoiler-content" style="display: none;">
              <p>Формула внутри: $$$$$$f(n) = f(n-1) + f(n-2)$$$$$$</p>
            </div>
          </div>
        </div>
      </div>
      <script>
        var playerCfg = {
          videoUrl: "https://video.codeforces.com/edu/clip.mp4",
          track: "https://video.codeforces.com/edu/clip_ru.vtt"
        };
      </script>
    </div></div></body></html>
    """
    doc = cf_parser.parse_step_page(
        html_src,
        url="https://codeforces.com/edu/course/2/lesson/9/1",
        title_hint="Метод двух указателей",
    )
    _assert_valid_xml_fragment(doc.body_html)
    assert "$5" in doc.body_html
    assert "$$$x + y$$$" in doc.body_html
    assert "$$$a \\le b$$$" in doc.body_html
    assert "<p>$$f(n) = f(n-1) + f(n-2)$$</p>" in doc.body_html
    assert doc.spoiler_count == 2
    assert doc.inline_formula_count == 3
    assert doc.display_formula_count == 1
    assert len(doc.videos) == 1
    assert doc.videos[0].url == "https://video.codeforces.com/edu/clip.mp4"
    assert doc.videos[0].subtitles[0]["url"] == "https://video.codeforces.com/edu/clip_ru.vtt"
    assert doc.content_kind == "written_and_video"

    # CLI test
    dump_path = tmp_path / "dump.json"
    dump_path.write_text(
        json.dumps(
            {
                "courses": [{"id": "2", "title": "ITMO Academy"}],
                "steps": [{"url": "https://codeforces.com/edu/course/2/lesson/9/1", "html": html_src}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    out_dir = tmp_path / "cli_out"
    exp_dir = tmp_path / "cli_local"
    rc = corpus_builder.main(["--input", str(dump_path), "--output-dir", str(out_dir), "--export-local-edu-dir", str(exp_dir)])
    assert rc == 0
    assert (out_dir / "corpus.json").is_file()
    assert (out_dir / "coverage_report.json").is_file()
    assert list(exp_dir.glob("*/*/*.md"))


# ---------------------------------------------------------------------------
# 6. Live Codeforces EDU Multi-Frame DOM, Polygon TeX Spans & Canonical Order
# ---------------------------------------------------------------------------


def test_live_edu_multi_frame_tex_styles_breadcrumbs_and_bogus_h1():
    live_html = """
    <html><head><title>Codeforces</title></head>
    <body>
      <div id="pageContent">
        <div class="second-level-menu">Шаг 1 | Шаг 2 | Теория | Практика | Отослать</div>
        <div class="eduBreadcrumb">
          <a href="/edu/course/2">ITMO Academy: пилотный курс</a> »
          <a href="/edu/course/2/lesson/5">Дерево отрезков, часть 2</a> »
          Шаг 1
        </div>
        <h1>include &lt;bits/stdc++.h&gt;</h1>
        <div id="video" class="video-js"><video><source src="https://player.vimeo.com/video/123.mp4" /></video></div>
        <div class="vjs-playlist">Playlist UI chrome</div>
        <div class="_EduResourceTextStudyFrame_text">
          <div class="_EduResourceTextStudyFrame_title">Массовые операции</div>
          <div class="_EduResourceTextStudyFrame_content">
            <div class="ttypography">
              В прошлый раз мы изучили <span class="tex-font-style-bf">дерево отрезков</span> и
              <span class="tex-font-style-it">операции на отрезке</span>, используя
              <span class="tex-font-style-tt">modify(l, r, v)</span>,
              <span class="tex-font-style-underline">инвариант</span> и
              <span class="tex-font-style-striked">наивный цикл</span>.
              <span class="tex-font-style-section">Прибавление на отрезке</span>
              <p><span class="tex-font-style-subsection">Асимптотика решения</span></p>
              <p>Сложность запроса: $$$O(\\log n)$$$.</p>
              <p><img class="tex-graphics" src="https://espresso.codeforces.com/d39c2ca1.png" /></p>
            </div>
          </div>
        </div>
        <div class="_EduResourceTextStudyFrame_text">
          <div class="_EduResourceTextStudyFrame_title">Отложенное проталкивание</div>
          <div class="_EduResourceTextStudyFrame_content">
            <div class="ttypography">
              <p>Для некоммутативных операций используем $$$lazy[x]$$$.</p>
            </div>
          </div>
        </div>
        <div class="_EduFiles_files">
          <div class="_EduFiles_file"><a href="/edu/course/2/lesson/5/1/file/42">Edu_SegTree2.pdf</a></div>
        </div>
        <div class="comments">Комментарии (81)</div>
        <div class="new-comments-box">↑ 22 ↓</div>
      </div>
    </body></html>
    """
    doc = cf_parser.parse_step_page(
        live_html,
        url="https://codeforces.com/edu/course/2/lesson/5/1",
        title_hint="теория",
        image_map={"https://espresso.codeforces.com/d39c2ca1.png": "assets/images/img_aaa111.png"},
    )
    _assert_valid_xml_fragment(doc.body_html)

    # Breadcrumbs & real frame title (ignoring bogus `include <bits/stdc++.h>` h1 and generic "теория")
    assert doc.course_title == "ITMO Academy: пилотный курс"
    assert doc.topic_title == "Дерево отрезков, часть 2"
    assert doc.title == "Массовые операции"

    # Both `_EduResourceTextStudyFrame_title` preserved as <h2>!
    assert "<h2>Массовые операции</h2>" in doc.body_html
    assert "<h2>Отложенное проталкивание</h2>" in doc.body_html
    # Polygon/TeX styles mapped cleanly (NO invalid <p><h3> or <p><h4>!)
    assert "<h3>Прибавление на отрезке</h3>" in doc.body_html
    assert "<h4>Асимптотика решения</h4>" in doc.body_html
    assert "<p><h3>" not in doc.body_html
    assert "<p><h4>" not in doc.body_html
    assert "<strong>дерево отрезков</strong>" in doc.body_html
    assert "<em>операции на отрезке</em>" in doc.body_html
    assert "<code>modify(l, r, v)</code>" in doc.body_html
    assert "<u>инвариант</u>" in doc.body_html
    assert "<s>наивный цикл</s>" in doc.body_html
    # tex-graphics preserved, _EduFiles_file captured as SlideRef, comments/new-comments-box stripped!
    assert len(doc.images) == 1
    assert doc.images[0].local_path == "assets/images/img_aaa111.png"
    assert len(doc.slides) == 1
    assert doc.slides[0].title == "Edu_SegTree2.pdf"
    assert "Комментарии" not in doc.body_html
    assert "Playlist UI chrome" not in doc.body_html
    assert "↑ 22 ↓" not in doc.body_html


def test_real_syllabus_theory_links_and_canonical_lesson_ordering(tmp_path: Path):
    # Syllabus matching real Course 2 / Course 3 link text ("теория", "практика", "#comment-...")
    c3_html = """
    <html><body><div id="pageContent">
      <h1>Курс от сообщества</h1>
      <h2>Уроки</h2>
      <ul>
        <li><a href="/edu/course/3/lesson/10">Префиксные суммы и разностные массивы</a>
          <a href="/edu/course/3/lesson/10/1">теория</a>
          <a href="/edu/course/3/lesson/10/1/practice">практика</a>
          <a href="/edu/course/3/lesson/10/standings">Результаты практики</a>
        </li>
        <li><a href="/edu/course/3/lesson/18">Sparse Tables</a>
          <a href="/edu/course/3/lesson/18/1">теория</a>
        </li>
        <li><a href="/edu/course/3/lesson/10#comment-99999">Комментарий</a></li>
      </ul>
    </div></body></html>
    """
    syl = cf_parser.parse_course_syllabus("3", c3_html)
    # Generic <h2>Уроки</h2> must NOT collapse topics into 1 topic!
    assert [t.title for t in syl.topics] == ["Префиксные суммы и разностные массивы", "Sparse Tables"]
    assert len(syl.topics[0].lessons[0].steps) == 1
    assert syl.topics[0].lessons[0].steps[0].title == "Шаг 1"

    # Out-of-order steps in Course 2 (lesson 2 before lesson 3) -> corpus_builder enforces canonical 3, 2, 4...
    raw_dump = {
        "steps": [
            {
                "url": "https://codeforces.com/edu/course/3/lesson/19/1",
                "html": '<div id="pageContent"><video><source src="https://vimeo.com/19.mp4"/></video></div>',
            },
            {
                "url": "https://codeforces.com/edu/course/2/lesson/2/1",
                "html": '<div id="pageContent"><div class="_EduResourceTextStudyFrame_text"><div class="_EduResourceTextStudyFrame_title">Суффиксный массив</div><div class="_EduResourceTextStudyFrame_content"><div class="ttypography"><p>Сортировка циклических сдвигов строки длины $$$n$$$.</p></div></div></div></div>',
            },
            {
                "url": "https://codeforces.com/edu/course/2/lesson/3/1",
                "html": '<div id="pageContent"><div class="_EduResourceTextStudyFrame_text"><div class="_EduResourceTextStudyFrame_title">Описание шага</div><div class="_EduResourceTextStudyFrame_content"><div class="ttypography"><p>Этот шаг посвящен базовым определениям Z-функции строки и поиску подстроки.</p></div></div></div></div>',
            },
            {
                "url": "https://codeforces.com/edu/course/3/lesson/10/1",
                "html": '<div id="pageContent"><div class="_EduResourceTextStudyFrame_text"><div class="_EduResourceTextStudyFrame_title">Определение и построение</div><div class="_EduResourceTextStudyFrame_content"><div class="ttypography"><p>Префиксные суммы массива длины $$$n$$$ вычисляются за $$$O(n)$$$.</p></div></div></div></div>',
            },
        ]
    }
    corpus, _ = corpus_builder.build_corpus_from_dump(raw_dump, output_dir=tmp_path / "out")
    assert [c["id"] for c in corpus["courses"]] == ["2", "3"]
    # Course 2 MUST place Lesson 3 (Z-функция) BEFORE Lesson 2 (Суффиксный массив)!
    assert [t["title"] for t in corpus["courses"][0]["topics"]] == ["Z-функция", "Суффиксный массив"]
    # Generic "Описание шага" gets descriptive chapter title while retaining <h2>Описание шага</h2>
    z_step = corpus["courses"][0]["topics"][0]["lessons"][0]["steps"][0]
    assert z_step["title"] == "Z-функция. Шаг 1"
    assert "<h2>Описание шага</h2>" in z_step["body_html"]
    # Course 3 MUST place Lesson 10 BEFORE Lesson 19!
    assert [t["title"] for t in corpus["courses"][1]["topics"]] == [
        "Префиксные суммы и разностные массивы",
        "Dynamic Programming",
    ]


# ---------------------------------------------------------------------------
# 7. Attached PDF Slide Extraction (Edu_Z-функция.pdf)
# ---------------------------------------------------------------------------


def _make_minimal_pdf(pages_ascii_lines: list[list[str]]) -> bytes:
    """Build a tiny standards-compliant PDF with selectable text streams (zero external deps)."""
    objects: list[bytes] = []
    page_ids: list[int] = []

    # 1: Catalog, 2: Pages, 3: Helvetica Font
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(b"")  # placeholder for /Pages
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    for lines in pages_ascii_lines:
        stream_cmds = ["BT", "/F1 14 Tf", "50 750 Td", "18 TL"]
        for idx, ln in enumerate(lines):
            esc = ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
            stream_cmds.append(f"({esc}) Tj" if idx == 0 else f"T* ({esc}) Tj")
        stream_cmds.append("ET")
        stream_bytes = ("\n".join(stream_cmds) + "\n").encode("latin-1")

        content_id = len(objects) + 1
        objects.append(
            f"<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii") + stream_bytes + b"endstream"
        )
        page_id = len(objects) + 1
        page_ids.append(page_id)
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>".encode(
                "ascii"
            )
        )

    kids_str = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[1] = f"<< /Type /Pages /Kids [ {kids_str} ] /Count {len(page_ids)} >>".encode("ascii")

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj_num, obj_body in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{obj_num} 0 obj\n".encode("ascii"))
        out.extend(obj_body)
        out.extend(b"\nendobj\n")

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def test_pdf_slide_attachment_extraction_into_step_theory(tmp_path: Path):
    pdf_bytes = _make_minimal_pdf(
        [
            ["Z-Function Basics", "- Prefix and suffix definitions", "- Substring search in O(n + m)"],
            ["Linear Algorithm", "Maintain rightmost Z-block [l, r] with l <= i <= r."],
        ]
    )
    z_step_html = """
    <html><body><div id="pageContent">
      <div class="_EduResourceTextStudyFrame_text">
        <div class="_EduResourceTextStudyFrame_title">Описание шага</div>
        <div class="_EduResourceTextStudyFrame_content">
          <div class="ttypography">Этот шаг посвящен базовым определениям и формулировке задачи.</div>
        </div>
      </div>
      <div class="_EduFiles_files">
        <div class="_EduFiles_file"><a href="/edu/course/2/lesson/3/1/file/10">Edu_Z-функция.pdf</a></div>
      </div>
    </div></body></html>
    """
    raw_dump = {
        "steps": [{"url": "https://codeforces.com/edu/course/2/lesson/3/1", "html": z_step_html}],
        "files": [
            {
                "url": "https://codeforces.com/edu/course/2/lesson/3/1/file/10",
                "filename": "Edu_Z-функция.pdf",
                "step_url": "https://codeforces.com/edu/course/2/lesson/3/1",
                "data_b64": base64.b64encode(pdf_bytes).decode("ascii"),
            }
        ],
    }

    corpus, report = corpus_builder.build_corpus_from_dump(raw_dump, output_dir=tmp_path / "data")
    assert corpus["stats"]["extracted_pdf_files"] == 1
    assert corpus["stats"]["extracted_pdf_slides"] == 2
    assert len(corpus["assets"]["files"]) == 1
    assert (tmp_path / "data" / corpus["assets"]["files"][0]["local_path"]).is_file()

    step = corpus["courses"][0]["topics"][0]["lessons"][0]["steps"][0]
    _assert_valid_xml_fragment(step["body_html"])
    assert '<div class="callout slides-content">' in step["body_html"]
    assert "Edu_Z-функция.pdf" in step["body_html"]
    assert "Z-Function Basics" in step["body_html"]
    assert "Substring search in O(n + m)" in step["body_html"]
    assert "Linear Algorithm" in step["body_html"]


# ---------------------------------------------------------------------------
# 8. Browser Exporter JS & Python fetch_cf_edu.py Tests
# ---------------------------------------------------------------------------


def test_browser_exporter_js_syntax_and_catalog_completeness():
    import shutil
    import subprocess

    js_path = Path(__file__).resolve().parents[1] / "tools" / "browser_export_cf_edu.js"
    assert js_path.is_file()
    js_src = js_path.read_text(encoding="utf-8")

    # Verify fallback catalog covers all 44 steps across Course 2 (3,2,4,5,6,7,8,9) & Course 3 (10,18,19)
    for token in (
        'lesson_num: "3"',
        'lesson_num: "2"',
        'lesson_num: "4"',
        'lesson_num: "5"',
        'lesson_num: "6"',
        'lesson_num: "7"',
        'lesson_num: "8"',
        'lesson_num: "9"',
        'lesson_num: "10"',
        'lesson_num: "18"',
        'lesson_num: "19"',
        "credentials: \"include\"",
        "missing_image_urls",
        "cf_edu_raw_dump.json",
        "cf-challenge",
        "isLoginRedirect",
        "enterForm",
        "parseStepTuple",
    ):
        assert token in js_src

    # Verify balanced delimiters and optional `node --check`
    assert js_src.count("{") == js_src.count("}")
    assert js_src.count("(") == js_src.count(")")
    assert js_src.count("[") == js_src.count("]")

    node_bin = shutil.which("node")
    if node_bin:
        proc = subprocess.run([node_bin, "--check", str(js_path)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"node --check failed: {proc.stderr}"


def test_fetch_cf_edu_direct_fetch_challenge_guard_and_fill_images(tmp_path: Path):
    import httpx

    tools_dir = Path(__file__).resolve().parents[1] / "tools"
    if str(tools_dir) not in sys.path:
        sys.path.insert(0, str(tools_dir))
    import fetch_cf_edu  # noqa: E402

    pdf_bytes = _make_minimal_pdf([["Slide 1", "Binary search overview"]])

    def mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/edu/course/3" in url and "/lesson/" not in url:
            return httpx.Response(
                200,
                text="""
                <html><head><title>Курс от сообщества - Codeforces</title></head>
                <body><div id="pageContent">
                  <h1>Курс от сообщества</h1>
                  <a href="/edu/course/3/lesson/10">Префиксные суммы и разностные массивы</a>
                  <a href="/edu/course/3/lesson/10/1">теория</a>
                  <a href="/edu/course/3/lesson/10/1/practice">практика</a>
                </div></body></html>
                """,
            )
        if "/edu/course/3/lesson/10/1" in url:
            return httpx.Response(
                200,
                text="""
                <html><head><title>Префиксные суммы</title></head>
                <body><div id="pageContent">
                  <div class="_EduResourceTextStudyFrame_text">
                    <div class="_EduResourceTextStudyFrame_title">Определение и построение</div>
                    <div class="_EduResourceTextStudyFrame_content"><div class="ttypography">
                      <p>Массив префиксных сумм $$$b_i = \\sum_{j=0}^{i-1} a_j$$$.</p>
                      <p><img class="tex-graphics" src="https://espresso.codeforces.com/pref1.png" /></p>
                    </div></div>
                  </div>
                  <div class="_EduFiles_files">
                    <div class="_EduFiles_file"><a href="/edu/files/pref.pdf">pref.pdf</a></div>
                  </div>
                  <div class="comments">Strip me</div>
                </div></body></html>
                """,
            )
        if "/edu/course/3/lesson/" in url:
            # Remaining fallback steps for Course 3
            return httpx.Response(
                200,
                text='<html><body><div id="pageContent"><video><source src="https://player.vimeo.com/v.mp4"/></video></div></body></html>',
            )
        if url == "https://espresso.codeforces.com/pref1.png":
            return httpx.Response(200, content=_PNG_1X1, headers={"Content-Type": "image/png"})
        if "/edu/files/pref.pdf" in url:
            return httpx.Response(200, content=pdf_bytes, headers={"Content-Type": "application/pdf"})
        return httpx.Response(404, text="not found")

    client = httpx.Client(transport=httpx.MockTransport(mock_handler), follow_redirects=True)
    out_dump = tmp_path / "raw_dump.json"
    dump = fetch_cf_edu.fetch_edu_dump(
        cookies={"JSESSIONID": "demo", "39ce7": "tok"},
        output_path=out_dump,
        course_ids=["3"],
        delay_sec=0.0,
        client=client,
    )
    assert out_dump.is_file()
    assert len(dump["courses"]) == 1
    assert len(dump["steps"]) == 12  # Course 3 exact fallback + discovered steps (4 + 3 + 5)
    assert "https://espresso.codeforces.com/pref1.png" in dump["images"]
    assert len(dump["files"]) == 1
    assert "Strip me" not in dump["steps"][0]["html"]

    # Strict Cloudflare / 403 challenge guard MUST abort immediately (never bypass)
    def chal_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="<title>Just a moment...</title>", headers={"cf-mitigated": "challenge"})

    chal_client = httpx.Client(transport=httpx.MockTransport(chal_handler))
    with pytest.raises(fetch_cf_edu.ChallengeDetectedError):
        fetch_cf_edu.fetch_edu_dump(
            cookies={"JSESSIONID": "expired"},
            output_path=tmp_path / "never.json",
            course_ids=["2"],
            delay_sec=0.0,
            client=chal_client,
        )

    # `--fill-images` mode fills CORS-blocked CDN images & saves deduplicated assets
    browser_dump_path = tmp_path / "browser_dump.json"
    browser_dump_path.write_text(
        json.dumps(
            {
                "courses": [{"id": "3", "title": "Курс от сообщества"}],
                "steps": [
                    {
                        "url": "https://codeforces.com/edu/course/3/lesson/10/1",
                        "html": '<div id="pageContent"><div class="ttypography"><p>Теория $$$O(n)$$$.</p><img class="tex-graphics" src="https://espresso.codeforces.com/pref1.png" /></div></div>',
                    }
                ],
                "images": {},
                "files": [],
                "missing_image_urls": ["https://espresso.codeforces.com/pref1.png"],
                "missing_file_urls": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    filled = fetch_cf_edu.fill_missing_assets(
        browser_dump_path,
        assets_dir=tmp_path / "assets",
        delay_sec=0.0,
        client=client,
    )
    assert filled["missing_image_urls"] == []
    assert "https://espresso.codeforces.com/pref1.png" in filled["images"]
    assert list((tmp_path / "assets" / "images").glob("img_*.png"))

    # Round-trip filled dump straight into corpus_builder!
    corpus, _ = corpus_builder.build_corpus_from_dump(filled, output_dir=tmp_path / "corpus_out")
    assert corpus["stats"]["steps_count"] == 1
    assert corpus["stats"]["missing_local_images"] == 0
    assert corpus["stats"]["downloaded_unique_images"] == 1

    # Bug #1 regression: silent HTTP 200 redirect to /enter MUST abort with AuthenticationRequiredError!
    def login_redirect_handler(request: httpx.Request) -> httpx.Response:
        if "/enter" not in str(request.url):
            return httpx.Response(302, headers={"Location": "https://codeforces.com/enter?back=%2Fedu%2Fcourse%2F2"})
        return httpx.Response(200, text='<html><body><form id="enterForm"><input name="handleOrEmail"/></form></body></html>')

    redir_client = httpx.Client(transport=httpx.MockTransport(login_redirect_handler), follow_redirects=True)
    with pytest.raises(fetch_cf_edu.AuthenticationRequiredError):
        fetch_cf_edu.fetch_edu_dump(
            cookies={"JSESSIONID": "expired"},
            output_path=tmp_path / "never_auth.json",
            course_ids=["2"],
            delay_sec=0.0,
            client=redir_client,
        )

    # Bug #2 regression: unsorted & 5-segment discovered URLs merge without duplicating 4-segment fallback and sort numerically!
    def multi_seg_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/edu/course/3" in url and "/lesson/" not in url:
            return httpx.Response(
                200,
                text="""
                <html><body><div id="pageContent">
                  <h1>Курс от сообщества</h1>
                  <a href="/edu/course/3/lesson/18">Sparse Tables</a>
                  <a href="/edu/course/3/lesson/18/3">теория</a>
                  <a href="/edu/course/3/lesson/18/1/1">теория</a>
                  <a href="/edu/course/3/lesson/18/2">теория</a>
                </div></body></html>
                """,
            )
        return httpx.Response(
            200,
            text='<html><body><div id="pageContent"><div class="ttypography"><p>Теория шага.</p></div></div></body></html>',
        )

    ms_client = httpx.Client(transport=httpx.MockTransport(multi_seg_handler), follow_redirects=True)
    ms_dump = fetch_cf_edu.fetch_edu_dump(
        cookies={"JSESSIONID": "valid"},
        output_path=tmp_path / "ms_dump.json",
        course_ids=["3"],
        delay_sec=0.0,
        client=ms_client,
    )
    lesson18_steps = [s for s in ms_dump["steps"] if s["lesson_num"] == "18"]
    # Exactly 3 steps (no duplicate 4-segment /lesson/18/1 alongside 5-segment /lesson/18/1/1) in numeric order 1, 2, 3!
    assert [s["url"] for s in lesson18_steps] == [
        "https://codeforces.com/edu/course/3/lesson/18/1/1",
        "https://codeforces.com/edu/course/3/lesson/18/2",
        "https://codeforces.com/edu/course/3/lesson/18/3",
    ]
    assert [s["step_number"] for s in lesson18_steps] == [1, 2, 3]


