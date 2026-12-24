#!/usr/bin/env python3
"""End-to-end reproducible build pipeline for the Codeforces EDU Theory Book (Xteink X4C).

Connects:
- ``edu-book/data/corpus.json`` (+ ``edu-book/data/assets/``) from ``corpus_builder.py``
- ``math_pipeline.py``, ``code_formatter.py``, ``image_processor.py``
- ``cover_gen.py`` + ``edu-book/assets/fonts/``
- ``epub_assembler.py``

Outputs:
1. Master Complete Book: ``edu-book/output/Codeforces_EDU_Theory_X4C.epub``
2. Per-Topic Pocket Books: ``edu-book/output/topics/<NN>_<slug>.epub``
3. Build Manifest & Stats: ``edu-book/output/build_report.json``
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import re
import sys
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Ensure edu-book/src is importable whether invoked as script or module
_SRC_DIR = Path(__file__).resolve().parent
_EDU_BOOK_ROOT = _SRC_DIR.parent
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from epub_assembler import (  # noqa: E402
    AssetFile,
    AssemblyResult,
    BookConfig,
    CourseInput,
    DEFAULT_BODY_FONT_FAMILY,
    DEFAULT_MONO_FONT_FAMILY,
    FontSpec,
    LessonInput,
    StepInput,
    TopicInput,
    assemble_epub,
    sanitize_xml_text,
    slugify,
    xml_escape,
)

# ---------------------------------------------------------------------------
# Default paths & X4C typography defaults (synced with x4c_epub_spec.md)
# ---------------------------------------------------------------------------

DEFAULT_CORPUS_PATH = _EDU_BOOK_ROOT / "data" / "corpus.json"
DEFAULT_DATA_DIR = _EDU_BOOK_ROOT / "data"
DEFAULT_FONTS_DIR = _EDU_BOOK_ROOT / "assets" / "fonts"
DEFAULT_OUTPUT_DIR = _EDU_BOOK_ROOT / "output"
DEFAULT_CACHE_DIR = _EDU_BOOK_ROOT / "build_cache"
MASTER_EPUB_FILENAME = "Codeforces_EDU_Theory_X4C.epub"

DEFAULT_CODE_MAX_COLS = 42
DEFAULT_MATH_MAX_WIDTH_PX = 430
DEFAULT_IMAGE_MAX_WIDTH_PX = 440

_PRE_BLOCK_RE = re.compile(
    r"<pre(?P<attrs>\b[^>]*)>(?P<inner>.*?)</pre>",
    re.IGNORECASE | re.DOTALL,
)
_CODE_WRAPPER_RE = re.compile(
    r"^\s*<code(?:\b[^>]*)>(?P<inner>.*)</code>\s*$",
    re.IGNORECASE | re.DOTALL,
)
_IMG_TAG_RE = re.compile(
    r"<img\b(?P<attrs>[^>]*?)/?>",
    re.IGNORECASE | re.DOTALL,
)
_SRC_ATTR_RE = re.compile(
    r"""\bsrc=(?P<q>["'])(?P<val>[^"']+)(?P=q)""",
    re.IGNORECASE,
)
_ALT_ATTR_RE = re.compile(
    r"""\balt=(?P<q>["'])(?P<val>[^"']*)(?P=q)""",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Dynamic sibling module loader (resilient to interface evolution)
# ---------------------------------------------------------------------------


def _try_import(module_name: str) -> Any | None:
    try:
        return importlib.import_module(module_name)
    except ImportError:
        return None


# ---------------------------------------------------------------------------
# Font discovery from edu-book/assets/fonts/
# ---------------------------------------------------------------------------


def discover_fonts(
    fonts_dir: Path,
    *,
    body_family: str = DEFAULT_BODY_FONT_FAMILY,
    mono_family: str = DEFAULT_MONO_FONT_FAMILY,
) -> tuple[list[FontSpec], str, str]:
    """Discover TTF/OTF font files in ``fonts_dir`` and classify family/weight/style.

    If a ``fonts_manifest.json`` file exists in ``fonts_dir`` (optional metadata
    from ``x4c-spec``), honor it directly. Otherwise classify standard filenames
    (e.g. ``DejaVuSerif-BoldItalic.ttf``, ``DejaVuSansMono-Bold.ttf``).
    """
    if not fonts_dir.is_dir():
        return [], body_family, mono_family

    manifest_path = fonts_dir / "fonts_manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        specs: list[FontSpec] = []
        resolved_body = manifest.get("body_font_family", body_family)
        resolved_mono = manifest.get("mono_font_family", mono_family)
        for entry in manifest.get("fonts", []):
            fpath = fonts_dir / entry["filename"]
            if fpath.is_file():
                specs.append(
                    FontSpec(
                        family=entry["family"],
                        path=fpath,
                        weight=entry.get("weight", "normal"),
                        style=entry.get("style", "normal"),
                    )
                )
        if specs:
            return specs, resolved_body, resolved_mono

    specs = []
    font_files = sorted(
        p for p in fonts_dir.iterdir()
        if p.is_file() and p.suffix.lower() in (".ttf", ".otf")
    )
    for fpath in font_files:
        stem_lower = fpath.stem.lower()
        is_mono = any(tok in stem_lower for tok in ("mono", "code", "console", "courier", "fira"))
        family = mono_family if is_mono else body_family
        is_bold = any(tok in stem_lower for tok in ("bold", "semibold", "demibold", "heavy"))
        is_italic = any(tok in stem_lower for tok in ("italic", "oblique", "slant"))
        specs.append(
            FontSpec(
                family=family,
                path=fpath,
                weight="bold" if is_bold else "normal",
                style="italic" if is_italic else "normal",
            )
        )
    return specs, body_family, mono_family


# ---------------------------------------------------------------------------
# Cover generation bridge (cover_gen.py)
# ---------------------------------------------------------------------------


def generate_cover_bytes(
    *,
    title: str,
    subtitle: str,
    meta_line: str,
    cache_path: Path,
    fonts_dir: Path | None = None,
    badge: str = "CODEFORCES EDU",
    volume_number: int | None = None,
    topic_slug: str = "",
    lesson_count: int | None = None,
    step_count: int | None = None,
    edition_note: str = "ITMO Academy · Курс от сообщества",
) -> bytes | None:
    """Invoke ``cover_gen.py`` if available to build a crisp 480x800 E-Ink cover PNG."""
    cover_mod = _try_import("cover_gen")
    if cover_mod is None:
        return None

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    fdir = fonts_dir if (fonts_dir is not None and fonts_dir.is_dir()) else None

    # Exact signatures from edu-book/src/cover_gen.py
    if volume_number is not None and hasattr(cover_mod, "generate_topic_cover"):
        try:
            res = cover_mod.generate_topic_cover(
                cache_path,
                topic_title=title,
                course_title=subtitle,
                volume_number=volume_number,
                lesson_count=lesson_count,
                step_count=step_count,
                topic_slug=topic_slug,
                fonts_dir=fdir,
            )
            data = _extract_cover_bytes(res, cache_path)
            if data:
                return data
        except (TypeError, FileNotFoundError):
            pass

    if volume_number is None and hasattr(cover_mod, "generate_master_cover"):
        try:
            res = cover_mod.generate_master_cover(
                cache_path,
                title=title,
                subtitle=subtitle,
                edition_note=edition_note,
                stats_line=meta_line,
                fonts_dir=fdir,
            )
            data = _extract_cover_bytes(res, cache_path)
            if data:
                return data
        except (TypeError, FileNotFoundError):
            pass

    for fn_name in ("generate_cover", "make_cover", "render_cover", "create_cover"):
        fn = getattr(cover_mod, fn_name, None)
        if not callable(fn):
            continue
        attempts = [
            {"output_path": cache_path, "title": title, "subtitle": subtitle},
            {"title": title, "subtitle": subtitle},
        ]
        for kwargs in attempts:
            try:
                res = fn(**kwargs)
                data = _extract_cover_bytes(res, cache_path)
                if data:
                    return data
            except (TypeError, FileNotFoundError):
                continue

    return None


def _extract_cover_bytes(result: Any, fallback_path: Path) -> bytes | None:
    if isinstance(result, (bytes, bytearray)):
        return bytes(result)
    if isinstance(result, Path) and result.is_file():
        return result.read_bytes()
    if isinstance(result, str) and Path(result).is_file():
        return Path(result).read_bytes()
    if fallback_path.is_file():
        return fallback_path.read_bytes()
    return None


# ---------------------------------------------------------------------------
# Step HTML Transformation: Code -> Math -> Images
# ---------------------------------------------------------------------------


def _format_pre_blocks(
    xhtml: str,
    code_mod: Any | None,
    *,
    max_cols: int = DEFAULT_CODE_MAX_COLS,
) -> tuple[str, int]:
    """Run ``<pre>...</pre>`` blocks through ``code_formatter.py`` if available."""
    if code_mod is None:
        return xhtml, len(_PRE_BLOCK_RE.findall(xhtml))

    count = 0

    def _replace_pre(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        inner = match.group("inner")
        m_code = _CODE_WRAPPER_RE.match(inner)
        raw_html = m_code.group("inner") if m_code else inner
        # Decode HTML entities back to verbatim source code before formatting
        import html as _html

        raw_code = _html.unescape(re.sub(r"<[^>]+>", "", raw_html))

        if hasattr(code_mod, "format_code_block_xhtml"):
            return str(code_mod.format_code_block_xhtml(raw_code, max_cols=max_cols))
        if hasattr(code_mod, "format_code_block"):
            formatted = code_mod.format_code_block(raw_code, max_cols=max_cols)
            if isinstance(formatted, str) and formatted.lstrip().startswith("<pre"):
                return formatted
            return f'<pre class="code-block">{xml_escape(str(formatted))}</pre>'
        if hasattr(code_mod, "format_code_xhtml"):
            return str(code_mod.format_code_xhtml(raw_code, max_cols=max_cols))
        return match.group(0)

    if hasattr(code_mod, "format_code_blocks_in_xhtml"):
        new_html = str(code_mod.format_code_blocks_in_xhtml(xhtml, max_cols=max_cols))
        return new_html, len(_PRE_BLOCK_RE.findall(new_html))

    if hasattr(code_mod, "process_xhtml_code_blocks"):
        new_html = str(code_mod.process_xhtml_code_blocks(xhtml, max_cols=max_cols))
        return new_html, len(_PRE_BLOCK_RE.findall(new_html))

    new_html = _PRE_BLOCK_RE.sub(_replace_pre, xhtml)
    return new_html, count


def _process_math(
    xhtml: str,
    math_mod: Any | None,
    math_assets_dir: Path,
    *,
    max_width_px: int = DEFAULT_MATH_MAX_WIDTH_PX,
) -> tuple[str, list[Path]]:
    """Run XHTML fragment through ``math_pipeline.process_xhtml_fragment_math``."""
    if math_mod is None or not hasattr(math_mod, "process_xhtml_fragment_math"):
        return xhtml, []

    math_assets_dir.mkdir(parents=True, exist_ok=True)
    fn = math_mod.process_xhtml_fragment_math
    try:
        processed, generated_paths = fn(
            xhtml,
            math_assets_dir,
            max_width_px=max_width_px,
            img_src_prefix="../images/",
        )
    except TypeError:
        try:
            processed, generated_paths = fn(xhtml, math_assets_dir, max_width_px=max_width_px)
        except TypeError:
            processed, generated_paths = fn(xhtml, math_assets_dir)
    return str(processed), [Path(p) for p in (generated_paths or [])]


def _process_single_image(
    source_path: Path,
    image_mod: Any | None,
    processed_images_dir: Path,
    *,
    max_width_px: int = DEFAULT_IMAGE_MAX_WIDTH_PX,
) -> Path:
    """Convert an image to X4C E-Ink PNG via ``image_processor.py`` when available."""
    if image_mod is None:
        return source_path

    processed_images_dir.mkdir(parents=True, exist_ok=True)

    for fn_name in ("process_image_to_eink_png", "process_image", "process_image_for_x4c", "convert_image"):
        fn = getattr(image_mod, fn_name, None)
        if not callable(fn):
            continue
        for kwargs in (
            {"max_width_px": max_width_px},
            {"max_width": max_width_px},
            {},
        ):
            try:
                res = fn(source_path, processed_images_dir, **kwargs)
                if isinstance(res, Path) and res.is_file():
                    return res
                res_path = getattr(res, "path", None)
                if isinstance(res_path, Path) and res_path.is_file():
                    return res_path
                if isinstance(res, tuple) and res and isinstance(res[0], Path) and res[0].is_file():
                    return res[0]
                if isinstance(res, str) and Path(res).is_file():
                    return Path(res)
            except TypeError:
                continue
    return source_path


def _resolve_and_rewrite_images(
    xhtml: str,
    *,
    data_dir: Path,
    math_assets_dir: Path,
    processed_images_dir: Path,
    image_mod: Any | None,
    math_generated: list[Path],
    asset_registry: dict[str, AssetFile],
    processed_cache: dict[Path, Path],
    warnings: list[str],
    max_image_width_px: int = DEFAULT_IMAGE_MAX_WIDTH_PX,
) -> tuple[str, int]:
    """Resolve all ``<img>`` tags in ``xhtml``, process diagrams, register EPUB assets,
    and normalize every ``src`` to ``../images/<filename>`` for ``OEBPS/text/*.xhtml``.
    """
    math_by_name = {p.name: p for p in math_generated if p.is_file()}
    image_count = 0

    def _rewrite_img(match: re.Match[str]) -> str:
        nonlocal image_count
        attrs = match.group("attrs")
        m_src = _SRC_ATTR_RE.search(attrs)
        if not m_src:
            return match.group(0)

        raw_src = m_src.group("val").strip()
        m_alt = _ALT_ATTR_RE.search(attrs)
        alt_text = m_alt.group("val") if m_alt else ""

        # Resolve source file on disk
        src_path: Path | None = None
        is_math_img = False

        # 1. Check math-generated assets first
        src_name = Path(raw_src).name
        if src_name in math_by_name:
            src_path = math_by_name[src_name]
            is_math_img = True
        elif (math_assets_dir / src_name).is_file():
            src_path = math_assets_dir / src_name
            is_math_img = True
        else:
            # 2. Check corpus data_dir relative paths (e.g. assets/images/img_xxx.png)
            rel_clean = raw_src.lstrip("/")
            while rel_clean.startswith("../"):
                rel_clean = rel_clean[3:]
            candidates = [
                data_dir / rel_clean,
                data_dir / "assets" / "images" / src_name,
                data_dir / "images" / src_name,
                Path(raw_src),
            ]
            for cand in candidates:
                if cand.is_file():
                    src_path = cand.resolve()
                    break

        if src_path is None or not src_path.is_file():
            warnings.append(f"Missing image asset referenced by step HTML: {raw_src}")
            if alt_text:
                return f'<span class="missing-img">[{xml_escape(alt_text)}]</span>'
            return ""

        # Process diagrams (skip re-processing math PNGs that are already rendered for E-Ink)
        if is_math_img:
            final_path = src_path
        else:
            if src_path not in processed_cache:
                processed_cache[src_path] = _process_single_image(
                    src_path,
                    image_mod,
                    processed_images_dir,
                    max_width_px=max_image_width_px,
                )
            final_path = processed_cache[src_path]

        # Ensure deterministic, collision-free filename inside OEBPS/images/
        target_name = final_path.name
        if target_name == "cover.png":
            digest = hashlib.sha256(final_path.read_bytes()).hexdigest()[:10]
            target_name = f"fig_{digest}.png"

        epub_href = f"images/{target_name}"
        if epub_href not in asset_registry:
            asset_registry[epub_href] = AssetFile(
                href=epub_href,
                source_path=final_path,
            )

        image_count += 1
        new_src = f"../{epub_href}"
        new_attrs = _SRC_ATTR_RE.sub(f'src="{xml_escape(new_src)}"', attrs, count=1)
        return f"<img{new_attrs}/>"

    rewritten = _IMG_TAG_RE.sub(_rewrite_img, xhtml)
    return rewritten, image_count


# ---------------------------------------------------------------------------
# Corpus JSON Loading & Normalization
# ---------------------------------------------------------------------------


def load_corpus_json(corpus_path: Path) -> dict[str, Any]:
    """Load canonical ``corpus.json`` produced by ``corpus_builder.py``."""
    data = json.loads(corpus_path.read_text(encoding="utf-8"))
    if "courses" not in data or not isinstance(data["courses"], list):
        raise ValueError(f"Invalid corpus JSON at {corpus_path}: missing 'courses' list")
    return data


def transform_corpus_to_courses(
    corpus: dict[str, Any],
    *,
    data_dir: Path,
    cache_dir: Path,
    code_max_cols: int = DEFAULT_CODE_MAX_COLS,
    math_max_width_px: int = DEFAULT_MATH_MAX_WIDTH_PX,
    image_max_width_px: int = DEFAULT_IMAGE_MAX_WIDTH_PX,
    enable_math: bool = True,
    enable_code: bool = True,
    enable_images: bool = True,
) -> tuple[list[CourseInput], dict[str, AssetFile], dict[str, Any]]:
    """Transform raw ``corpus.json`` into ready-to-assemble ``CourseInput`` objects and assets."""
    math_mod = _try_import("math_pipeline") if enable_math else None
    code_mod = _try_import("code_formatter") if enable_code else None
    image_mod = _try_import("image_processor") if enable_images else None

    math_assets_dir = cache_dir / "math"
    processed_images_dir = cache_dir / "images"
    math_assets_dir.mkdir(parents=True, exist_ok=True)
    processed_images_dir.mkdir(parents=True, exist_ok=True)

    asset_registry: dict[str, AssetFile] = {}
    processed_image_cache: dict[Path, Path] = {}
    warnings: list[str] = []

    courses_out: list[CourseInput] = []
    total_math_pngs: set[str] = set()
    total_diagram_imgs: set[str] = set()
    total_code_blocks = 0
    total_formulas = 0
    total_words = 0

    raw_courses = sorted(
        corpus.get("courses", []),
        key=lambda c: (int(c.get("order", 9999)), str(c.get("id", ""))),
    )

    for c_idx, raw_c in enumerate(raw_courses, start=1):
        c_title = sanitize_xml_text(raw_c.get("title") or f"Курс {c_idx}")
        c_subtitle = sanitize_xml_text(raw_c.get("subtitle") or "")
        c_desc = sanitize_xml_text(raw_c.get("description") or "")
        c_id = str(raw_c.get("id") or f"course-{c_idx}")

        raw_topics = sorted(
            raw_c.get("topics", []),
            key=lambda t: (int(t.get("order", 9999)), str(t.get("id", ""))),
        )
        topics_out: list[TopicInput] = []

        for t_idx, raw_t in enumerate(raw_topics, start=1):
            t_title = sanitize_xml_text(raw_t.get("title") or f"Раздел {t_idx}")
            t_slug = raw_t.get("slug") or slugify(t_title, fallback=f"topic_{t_idx:02d}")
            t_desc = sanitize_xml_text(raw_t.get("description") or "")
            t_id = str(raw_t.get("id") or f"{c_id}-t{t_idx}")

            raw_lessons = sorted(
                raw_t.get("lessons", []),
                key=lambda l: (int(l.get("order", 9999)), str(l.get("id", ""))),
            )
            lessons_out: list[LessonInput] = []

            for l_idx, raw_l in enumerate(raw_lessons, start=1):
                l_title = sanitize_xml_text(raw_l.get("title") or f"Урок {l_idx}")
                l_desc = sanitize_xml_text(raw_l.get("description") or "")
                l_id = str(raw_l.get("id") or f"{t_id}-l{l_idx}")

                raw_steps = sorted(
                    raw_l.get("steps", []),
                    key=lambda s: (int(s.get("order", s.get("step_number", 9999))), str(s.get("id", ""))),
                )
                steps_out: list[StepInput] = []

                for s_idx, raw_s in enumerate(raw_steps, start=1):
                    s_num = int(raw_s.get("step_number") or raw_s.get("order") or s_idx)
                    s_title = sanitize_xml_text(raw_s.get("title") or f"Шаг {s_num}")
                    s_id = str(raw_s.get("id") or f"{l_id}-s{s_num}")
                    s_url = str(raw_s.get("url") or raw_s.get("source_url") or "")
                    s_kind = str(raw_s.get("content_kind") or raw_s.get("kind") or "written_theory")
                    raw_body = str(raw_s.get("body_html") or raw_s.get("body_xhtml") or "")

                    # Pipeline: Code -> Math -> Images
                    body_after_code, code_cnt = _format_pre_blocks(
                        raw_body, code_mod, max_cols=code_max_cols
                    )
                    body_after_math, math_pngs = _process_math(
                        body_after_code,
                        math_mod,
                        math_assets_dir,
                        max_width_px=math_max_width_px,
                    )
                    for mp in math_pngs:
                        total_math_pngs.add(mp.name)

                    body_final, img_cnt = _resolve_and_rewrite_images(
                        body_after_math,
                        data_dir=data_dir,
                        math_assets_dir=math_assets_dir,
                        processed_images_dir=processed_images_dir,
                        image_mod=image_mod,
                        math_generated=math_pngs,
                        asset_registry=asset_registry,
                        processed_cache=processed_image_cache,
                        warnings=warnings,
                        max_image_width_px=image_max_width_px,
                    )

                    # Track diagrams vs math PNGs
                    for href in asset_registry:
                        fname = Path(href).name
                        if fname not in total_math_pngs and fname != "cover.png":
                            total_diagram_imgs.add(fname)

                    f_cnt = int(raw_s.get("formula_count") or 0)
                    w_cnt = int(raw_s.get("word_count") or 0)
                    total_code_blocks += code_cnt
                    total_formulas += f_cnt
                    total_words += w_cnt

                    steps_out.append(
                        StepInput(
                            step_id=s_id,
                            step_number=s_num,
                            title=s_title,
                            body_xhtml=body_final,
                            source_url=s_url,
                            lesson_title=sanitize_xml_text(raw_s.get("lesson_title") or l_title),
                            lesson_number=l_idx,
                            topic_title=sanitize_xml_text(raw_s.get("topic_title") or t_title),
                            course_title=sanitize_xml_text(raw_s.get("course_title") or c_title),
                            kind=s_kind,
                            word_count=w_cnt,
                            formula_count=f_cnt,
                            image_count=img_cnt,
                            code_block_count=code_cnt,
                        )
                    )

                if steps_out:
                    lessons_out.append(
                        LessonInput(
                            lesson_id=l_id,
                            lesson_number=l_idx,
                            title=l_title,
                            steps=steps_out,
                            description=l_desc,
                        )
                    )

            if lessons_out:
                topics_out.append(
                    TopicInput(
                        topic_id=t_id,
                        slug=t_slug,
                        topic_number=t_idx,
                        title=t_title,
                        lessons=lessons_out,
                        description=t_desc,
                        course_title=c_title,
                    )
                )

        if topics_out:
            courses_out.append(
                CourseInput(
                    course_id=c_id,
                    part_number=c_idx,
                    title=c_title,
                    subtitle=c_subtitle,
                    description=c_desc,
                    topics=topics_out,
                )
            )

    pipeline_stats = {
        "modules_loaded": {
            "math_pipeline": math_mod is not None,
            "code_formatter": code_mod is not None,
            "image_processor": image_mod is not None,
            "cover_gen": _try_import("cover_gen") is not None,
        },
        "math_png_count": len(total_math_pngs),
        "diagram_image_count": len(total_diagram_imgs),
        "total_unique_images": len(asset_registry),
        "total_code_blocks": total_code_blocks,
        "total_formulas_reported": total_formulas,
        "total_words_reported": total_words,
        "warnings": warnings,
    }
    return courses_out, asset_registry, pipeline_stats


def _collect_referenced_assets(
    courses: list[CourseInput],
    all_assets: dict[str, AssetFile],
) -> list[AssetFile]:
    """Filter ``all_assets`` down to only the assets referenced by ``courses`` (for pocket books)."""
    referenced: set[str] = set()
    for course in courses:
        for topic in course.topics:
            for lesson in topic.lessons:
                for step in lesson.steps:
                    for m in _IMG_TAG_RE.finditer(step.body_xhtml):
                        m_src = _SRC_ATTR_RE.search(m.group("attrs"))
                        if not m_src:
                            continue
                        val = m_src.group("val")
                        while val.startswith("../"):
                            val = val[3:]
                        if val in all_assets:
                            referenced.add(val)
    return [all_assets[k] for k in sorted(referenced)]


# ---------------------------------------------------------------------------
# End-to-End Orchestrator
# ---------------------------------------------------------------------------


def build_all_books(
    *,
    corpus_path: Path = DEFAULT_CORPUS_PATH,
    data_dir: Path | None = None,
    fonts_dir: Path = DEFAULT_FONTS_DIR,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    build_topics: bool = True,
    code_max_cols: int = DEFAULT_CODE_MAX_COLS,
    math_max_width_px: int = DEFAULT_MATH_MAX_WIDTH_PX,
    image_max_width_px: int = DEFAULT_IMAGE_MAX_WIDTH_PX,
    book_title: str = "Codeforces EDU: Теория алгоритмов",
    book_subtitle: str = "Полный курс ITMO Academy и сообщества · Издание для Xteink X4 Classic",
    custom_css_path: Path | None = None,
) -> dict[str, Any]:
    """Build Master Complete Book, Per-Topic Pocket Books, and ``build_report.json``."""
    t0 = time.monotonic()
    resolved_data_dir = data_dir or corpus_path.parent
    output_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    corpus = load_corpus_json(corpus_path)
    fonts, body_family, mono_family = discover_fonts(fonts_dir)

    custom_css: str | None = None
    if custom_css_path is not None and custom_css_path.is_file():
        custom_css = custom_css_path.read_text(encoding="utf-8")

    courses, asset_registry, pipeline_stats = transform_corpus_to_courses(
        corpus,
        data_dir=resolved_data_dir,
        cache_dir=cache_dir,
        code_max_cols=code_max_cols,
        math_max_width_px=math_max_width_px,
        image_max_width_px=image_max_width_px,
    )

    if not courses:
        raise ValueError(f"Corpus at {corpus_path} contains zero courses/topics/steps")

    total_topics = sum(len(c.topics) for c in courses)
    total_steps = sum(len(l.steps) for c in courses for t in c.topics for l in t.lessons)

    # 1. Build Master Complete Book
    master_cover_png = generate_cover_bytes(
        title="CODEFORCES EDU",
        subtitle=book_subtitle,
        meta_line=f"{len(courses)} курса · {total_topics} разделов · {total_steps} шагов · X4C",
        cache_path=cache_dir / "covers" / "master_cover.png",
        fonts_dir=fonts_dir,
        badge="CODEFORCES EDU",
    )

    master_config = BookConfig(
        title=book_title,
        subtitle=book_subtitle,
        language="ru",
        identifier="urn:codeforces-edu:x4c:master-theory-book:v1",
        description=(
            "Полное автономное собрание теоретических материалов Codeforces EDU "
            "(ITMO Academy: пилотный курс и Курс от сообщества), сверстанное "
            "специально для Xteink X4 Classic (CrossPoint 2.1.0, 480×800 E-Ink)."
        ),
        cover_png=master_cover_png,
        fonts=fonts,
        body_font_family=body_family,
        mono_font_family=mono_family,
        custom_css=custom_css,
        include_part_dividers=True,
        include_readers_guide=True,
        include_full_toc_page=True,
    )

    master_path = output_dir / MASTER_EPUB_FILENAME
    master_result: AssemblyResult = assemble_epub(
        courses,
        master_config,
        master_path,
        assets=list(asset_registry.values()),
    )

    # 2. Build Per-Topic Pocket Books: output/topics/<NN>_<slug>.epub
    topic_reports: list[dict[str, Any]] = []
    if build_topics:
        topics_out_dir = output_dir / "topics"
        topics_out_dir.mkdir(parents=True, exist_ok=True)
        global_topic_num = 0
        for course in courses:
            for topic in course.topics:
                global_topic_num += 1
                topic_slug = slugify(topic.slug or topic.title, fallback=f"topic_{global_topic_num:02d}")
                topic_filename = f"{global_topic_num:02d}_{topic_slug}.epub"
                topic_path = topics_out_dir / topic_filename

                pocket_topic = TopicInput(
                    topic_id=topic.topic_id,
                    slug=topic.slug,
                    topic_number=1,
                    title=topic.title,
                    lessons=topic.lessons,
                    description=topic.description,
                    course_title=course.title,
                )
                pocket_course = CourseInput(
                    course_id=course.course_id,
                    part_number=1,
                    title=course.title,
                    subtitle=course.subtitle,
                    topics=[pocket_topic],
                )
                pocket_steps = sum(len(l.steps) for l in topic.lessons)
                pocket_cover = generate_cover_bytes(
                    title=topic.title,
                    subtitle=course.title,
                    meta_line=f"Том {global_topic_num:02d} · {len(topic.lessons)} ур. · {pocket_steps} шаг.",
                    cache_path=cache_dir / "covers" / f"topic_{global_topic_num:02d}_{topic_slug}.png",
                    fonts_dir=fonts_dir,
                    badge=f"EDU · ТОМ {global_topic_num:02d}",
                    volume_number=global_topic_num,
                    topic_slug=topic_slug,
                    lesson_count=len(topic.lessons),
                    step_count=pocket_steps,
                )

                pocket_config = BookConfig(
                    title=f"{topic.title} — Codeforces EDU",
                    subtitle=course.title,
                    language="ru",
                    identifier=f"urn:codeforces-edu:x4c:topic:{global_topic_num:02d}:{topic_slug}:v1",
                    description=topic.description or f"Раздел «{topic.title}» из курса {course.title}.",
                    cover_png=pocket_cover,
                    fonts=fonts,
                    body_font_family=body_family,
                    mono_font_family=mono_family,
                    custom_css=custom_css,
                    include_part_dividers=False,
                    include_readers_guide=False,
                    include_full_toc_page=True,
                )
                pocket_assets = _collect_referenced_assets([pocket_course], asset_registry)
                pocket_res = assemble_epub(
                    [pocket_course],
                    pocket_config,
                    topic_path,
                    assets=pocket_assets,
                )
                topic_reports.append(
                    {
                        "number": global_topic_num,
                        "slug": topic_slug,
                        "title": topic.title,
                        "course": course.title,
                        "path": str(topic_path),
                        "size_bytes": pocket_res.epub_bytes_size,
                        "lesson_count": pocket_res.lesson_count,
                        "step_count": pocket_res.step_count,
                        "image_count": pocket_res.image_count,
                        "font_total_bytes": pocket_res.font_total_bytes,
                    }
                )

    elapsed_sec = round(time.monotonic() - t0, 3)

    # 3. Write build_report.json
    font_details = [
        {
            "family": f.family,
            "filename": f.resolved_filename,
            "weight": f.weight,
            "style": f.style,
            "bytes": f.path.stat().st_size if f.path.is_file() else 0,
        }
        for f in fonts
    ]

    report: dict[str, Any] = {
        "schema_version": "1.0",
        "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "elapsed_seconds": elapsed_sec,
        "corpus_path": str(corpus_path),
        "corpus_stats": corpus.get("stats", {}),
        "pipeline": pipeline_stats,
        "fonts": {
            "body_family": body_family,
            "mono_family": mono_family,
            "count": len(font_details),
            "total_bytes": sum(f["bytes"] for f in font_details),
            "files": font_details,
        },
        "master_book": {
            "path": str(master_path),
            "size_bytes": master_result.epub_bytes_size,
            "spine_count": master_result.spine_count,
            "chapter_count": master_result.chapter_count,
            "toc_entry_count": master_result.toc_entry_count,
            "toc_max_depth": master_result.toc_max_depth,
            "course_count": master_result.course_count,
            "topic_count": master_result.topic_count,
            "lesson_count": master_result.lesson_count,
            "step_count": master_result.step_count,
            "image_count": master_result.image_count,
            "image_total_bytes": master_result.image_total_bytes,
            "font_count": master_result.font_count,
            "font_total_bytes": master_result.font_total_bytes,
            "max_chapter_bytes": master_result.max_chapter_bytes,
            "max_anchors_found": master_result.max_anchors_found,
            "warnings": master_result.warnings,
        },
        "topic_books": topic_reports,
        "topic_books_count": len(topic_reports),
    }

    report_path = output_dir / "build_report.json"
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return report


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build the Codeforces EDU Theory Book EPUB(s) optimized for Xteink X4 Classic."
    )
    parser.add_argument(
        "--corpus",
        type=Path,
        default=DEFAULT_CORPUS_PATH,
        help="Path to canonical corpus.json (default: edu-book/data/corpus.json)",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Base directory for corpus asset paths (default: parent of --corpus)",
    )
    parser.add_argument(
        "--fonts-dir",
        type=Path,
        default=DEFAULT_FONTS_DIR,
        help="Directory containing curated TTF fonts (default: edu-book/assets/fonts)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Output directory for EPUBs and build_report.json (default: edu-book/output)",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=DEFAULT_CACHE_DIR,
        help="Cache directory for rendered math PNGs, processed images, and covers",
    )
    parser.add_argument(
        "--custom-css",
        type=Path,
        default=None,
        help="Optional custom CSS stylesheet overriding the default X4C stylesheet",
    )
    parser.add_argument(
        "--code-max-cols",
        type=int,
        default=DEFAULT_CODE_MAX_COLS,
        help="Max characters per line for wrapped code blocks (default: 42 per x4c_epub_spec.md)",
    )
    parser.add_argument(
        "--math-max-width",
        type=int,
        default=DEFAULT_MATH_MAX_WIDTH_PX,
        help="Max width in pixels for display math PNGs (default: 430)",
    )
    parser.add_argument(
        "--image-max-width",
        type=int,
        default=DEFAULT_IMAGE_MAX_WIDTH_PX,
        help="Max width in pixels for processed diagrams (default: 440)",
    )
    parser.add_argument(
        "--skip-topics",
        action="store_true",
        help="Build only the Master Complete Book (skip per-topic pocket books)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    report = build_all_books(
        corpus_path=args.corpus,
        data_dir=args.data_dir,
        fonts_dir=args.fonts_dir,
        output_dir=args.output_dir,
        cache_dir=args.cache_dir,
        build_topics=not args.skip_topics,
        code_max_cols=args.code_max_cols,
        math_max_width_px=args.math_max_width,
        image_max_width_px=args.image_max_width,
        custom_css_path=args.custom_css,
    )
    mb = report["master_book"]
    print(
        f"Built master EPUB: {mb['path']} "
        f"({mb['size_bytes'] / 1024:.1f} KiB, "
        f"{mb['course_count']} courses, {mb['topic_count']} topics, "
        f"{mb['step_count']} theory steps, {mb['image_count']} images, "
        f"{mb['font_count']} fonts)"
    )
    if report["topic_books_count"]:
        print(f"Built {report['topic_books_count']} per-topic pocket EPUBs.")
    print(f"Report written to {args.output_dir / 'build_report.json'} in {report['elapsed_seconds']}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
