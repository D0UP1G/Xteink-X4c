"""Publication-grade EPUB 2+3 hybrid assembler engineered for Xteink X4 Classic (CrossPoint 2.1.0).

Produces standards-compliant, fast-loading EPUB archives optimized for 480x800
4-level grayscale E-Ink displays without frontlight or touch:
- Uncompressed ``mimetype`` stored strictly as ZIP entry #0 (``ZIP_STORED``)
- ``META-INF/container.xml``, ``OEBPS/content.opf`` (EPUB 2+3 hybrid cover & manifest)
- ``OEBPS/toc.ncx`` (hierarchical NCX matching CrossPoint's ``TocNcxParser``)
- ``OEBPS/nav.xhtml`` (EPUB 3 navigation matching CrossPoint's ``TocNavParser``)
- Embedded TTF fonts + CrossPoint-verified ``OEBPS/styles/book.css``
- Textbook structure: Cover, Title & Reader's Guide, Full TOC, Part Dividers,
  Topic Dividers, and one fast-loading XHTML chapter per Theory Step
- Strict ``xml.parsers.expat`` validation on every generated XML/XHTML document
  and NFC Unicode normalization for clean glyph rendering on E-Ink.
"""

from __future__ import annotations

import hashlib
import html
import html.entities
import io
import mimetypes
import re
import unicodedata
import xml.parsers.expat
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

try:
    from lxml import etree as _lxml_etree
    from lxml import html as _lxml_html

    _HAS_LXML = True
except ImportError:  # pragma: no cover
    _HAS_LXML = False


# ---------------------------------------------------------------------------
# Constants & CrossPoint firmware limits
# ---------------------------------------------------------------------------

EPUB_MIMETYPE = b"application/epub+zip"
CROSSPOINT_MAX_ANCHORS_PER_CHAPTER = 1024
SAFE_ANCHORS_PER_CHAPTER = 900
DEFAULT_BODY_FONT_FAMILY = "EduSerif"
DEFAULT_MATH_FONT_FAMILY = "EduMath"
DEFAULT_MONO_FONT_FAMILY = "EduMono"
STYLESHEET_HREF = "styles/x4c.css"

_XML_ILLEGAL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f]")
_XML_BUILTIN_ENTITIES = frozenset({"amp", "lt", "gt", "quot", "apos"})
_NAMED_ENTITY_RE = re.compile(r"&([a-zA-Z][a-zA-Z0-9]*);")
_BARE_AMP_RE = re.compile(r"&(?!(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]*);)")
_VOID_HTML_TAG_RE = re.compile(
    r"<(area|base|br|col|embed|hr|img|input|link|meta|param|source|track|wbr)(\b[^<>]*?)(?<!/)>",
    re.IGNORECASE,
)
_FORBIDDEN_BLOCK_TAG_RE = re.compile(
    r"<(script|style|iframe|object|embed|form|audio|video|canvas|svg-unsupported)\b[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)
_FORBIDDEN_SELF_CLOSING_RE = re.compile(
    r"<(script|style|iframe|object|embed|input|button)\b[^>]*/?>",
    re.IGNORECASE,
)
_ID_ATTR_RE = re.compile(r"""<([a-zA-Z0-9:_-]+)(\b[^>]*?)\s+id=(["'])([^"']*)\3""", re.DOTALL)
_DUPLICATE_STEP_PREFIX_RE = re.compile(
    r"^(?:шаг|step)\s+\d+(?:\.\d+)*\s*[:.\-—–]?\s*",
    re.IGNORECASE,
)
_HEADING_TAG_RE = re.compile(r"<h[1-6]\b", re.IGNORECASE)

_ROMAN_NUMERALS = (
    (1000, "M"),
    (900, "CM"),
    (500, "D"),
    (400, "CD"),
    (100, "C"),
    (90, "XC"),
    (50, "L"),
    (40, "XL"),
    (10, "X"),
    (9, "IX"),
    (5, "V"),
    (4, "IV"),
    (1, "I"),
)


# ---------------------------------------------------------------------------
# Public Data Model
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class FontSpec:
    """An embedded font face to bundle into OEBPS/fonts/ and declare via @font-face."""

    family: str
    path: Path
    weight: str = "normal"  # "normal" | "bold"
    style: str = "normal"  # "normal" | "italic"
    filename: str | None = None

    @property
    def resolved_filename(self) -> str:
        return self.filename or self.path.name

    @property
    def href(self) -> str:
        return f"fonts/{self.resolved_filename}"

    @property
    def css_src(self) -> str:
        return f"../fonts/{self.resolved_filename}"

    @property
    def media_type(self) -> str:
        suffix = Path(self.resolved_filename).suffix.lower()
        if suffix == ".otf":
            return "font/otf"
        if suffix == ".ttf":
            return "font/ttf"
        return "application/octet-stream"


@dataclass(slots=True)
class AssetFile:
    """Binary image or media asset to embed in the EPUB under OEBPS/<href>."""

    href: str  # Relative to OEBPS/, e.g. "images/fig_01.png"
    data: bytes | None = None
    source_path: Path | None = None
    media_type: str | None = None
    properties: str | None = None
    item_id: str | None = None

    def read_bytes(self) -> bytes:
        if self.data is not None:
            return self.data
        if self.source_path is not None:
            return self.source_path.read_bytes()
        raise ValueError(f"AssetFile {self.href!r} has neither data nor source_path")

    @property
    def resolved_media_type(self) -> str:
        if self.media_type:
            return self.media_type
        ext = Path(self.href).suffix.lower()
        if ext == ".png":
            return "image/png"
        if ext in (".jpg", ".jpeg"):
            return "image/jpeg"
        if ext == ".gif":
            return "image/gif"
        if ext == ".svg":
            return "image/svg+xml"
        guessed, _ = mimetypes.guess_type(self.href)
        return guessed or "application/octet-stream"


@dataclass(slots=True)
class StepInput:
    """One Codeforces EDU theory step -> rendered as a dedicated XHTML chapter."""

    step_id: str
    step_number: int
    title: str
    body_xhtml: str
    source_url: str = ""
    lesson_title: str = ""
    lesson_number: int = 0
    topic_title: str = ""
    course_title: str = ""
    kind: str = "theory"  # "theory" | "transcript" | "video_note" | "mixed"
    word_count: int = 0
    formula_count: int = 0
    image_count: int = 0
    code_block_count: int = 0


@dataclass(slots=True)
class LessonInput:
    """A lesson grouping one or more theory steps."""

    lesson_id: str
    lesson_number: int
    title: str
    steps: list[StepInput] = field(default_factory=list)
    description: str = ""


@dataclass(slots=True)
class TopicInput:
    """A topic/module containing ordered lessons."""

    topic_id: str
    slug: str
    topic_number: int
    title: str
    lessons: list[LessonInput] = field(default_factory=list)
    description: str = ""
    course_title: str = ""


@dataclass(slots=True)
class CourseInput:
    """A Codeforces EDU course (e.g. ITMO Academy, Community Course) -> Part."""

    course_id: str
    part_number: int
    title: str
    topics: list[TopicInput] = field(default_factory=list)
    subtitle: str = ""
    description: str = ""


@dataclass(slots=True)
class BookConfig:
    """Configuration for assembling an X4C-optimized EPUB book."""

    title: str
    subtitle: str = "Теория алгоритмов и структур данных"
    author: str = "Codeforces EDU (ITMO Academy & Community)"
    language: str = "ru"
    identifier: str = ""
    publisher: str = "Codeforces EDU Offline Edition — Xteink X4 Classic"
    description: str = ""
    cover_png: bytes | None = None
    cover_path: Path | None = None
    fonts: list[FontSpec] = field(default_factory=list)
    body_font_family: str = DEFAULT_BODY_FONT_FAMILY
    math_font_family: str = DEFAULT_MATH_FONT_FAMILY
    mono_font_family: str = DEFAULT_MONO_FONT_FAMILY
    custom_css: str | None = None
    extra_css: str = ""
    include_part_dividers: bool = True
    include_readers_guide: bool = True
    include_full_toc_page: bool = True
    max_anchors_per_chapter: int = SAFE_ANCHORS_PER_CHAPTER
    modified_utc: str | None = None


@dataclass(slots=True)
class TocNode:
    """Hierarchical navigation entry mirrored to both toc.ncx and nav.xhtml."""

    title: str
    href: str  # Relative to OEBPS/, e.g. "text/p01_part.xhtml"
    children: list[TocNode] = field(default_factory=list)


@dataclass(slots=True)
class AssemblyResult:
    """Summary & metrics returned by ``assemble_epub``."""

    output_path: Path | None
    epub_bytes_size: int
    spine_count: int
    chapter_count: int
    toc_entry_count: int
    toc_max_depth: int
    font_count: int
    font_total_bytes: int
    image_count: int
    image_total_bytes: int
    course_count: int
    topic_count: int
    lesson_count: int
    step_count: int
    max_chapter_bytes: int
    max_anchors_found: int
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _ChapterRecord:
    item_id: str
    href: str  # Relative to OEBPS/, e.g. "text/000_cover.xhtml"
    title: str
    xhtml_bytes: bytes
    anchor_count: int = 0
    is_step_chapter: bool = False
    linear: bool = True


# ---------------------------------------------------------------------------
# Text, XML, and XHTML Helpers
# ---------------------------------------------------------------------------


def to_roman(number: int) -> str:
    """Convert positive integer to uppercase Roman numeral (1 -> I, 2 -> II)."""
    if number <= 0:
        return str(number)
    n = number
    parts: list[str] = []
    for value, numeral in _ROMAN_NUMERALS:
        while n >= value:
            parts.append(numeral)
            n -= value
    return "".join(parts)


def sanitize_xml_text(text: str | None) -> str:
    """Normalize text to NFC and remove illegal XML 1.0 control characters."""
    if not text:
        return ""
    cleaned = _XML_ILLEGAL_CHARS_RE.sub("", text)
    return unicodedata.normalize("NFC", cleaned)


def xml_escape(text: str | None) -> str:
    """Sanitize and XML-escape text for safe inclusion in elements & attributes."""
    return html.escape(sanitize_xml_text(text), quote=True)


def replace_html_named_entities(markup: str) -> str:
    """Convert non-XML HTML named entities (e.g. &nbsp;, &mdash;) into UTF-8.

    Expat in XML mode only recognizes the 5 built-in XML entities
    (amp, lt, gt, quot, apos) plus numeric character references. Any other
    named entity causes a fatal XML parse error in CrossPoint.
    """

    def _replace_entity(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in _XML_BUILTIN_ENTITIES:
            return match.group(0)
        decoded = html.entities.html5.get(f"{name};")
        if decoded is None:
            # Unknown entity: escape the ampersand so XML stays well-formed
            return f"&amp;{name};"
        # Re-escape XML metacharacters if an entity resolves to <, >, or &
        decoded = decoded.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return decoded

    result = _NAMED_ENTITY_RE.sub(_replace_entity, markup)
    result = _BARE_AMP_RE.sub("&amp;", result)
    return result


def validate_xml_with_expat(xml_bytes: bytes, label: str = "document") -> None:
    """Validate XML bytes using ``xml.parsers.expat`` (matching CrossPoint)."""
    parser = xml.parsers.expat.ParserCreate()
    try:
        parser.Parse(xml_bytes, True)
    except xml.parsers.expat.ExpatError as exc:
        raise ValueError(
            f"Expat XML validation failed for {label} at line {exc.lineno}, "
            f"col {exc.offset}: {xml.parsers.expat.ErrorString(exc.code)}"
        ) from exc


def count_navigable_anchors(xhtml_text: str) -> int:
    """Count navigable element ``id`` attributes (excluding ``<span>``), matching CrossPoint."""
    count = 0
    for match in _ID_ATTR_RE.finditer(xhtml_text):
        tag = match.group(1).lower()
        if tag != "span":
            count += 1
    return count


def _trim_excess_anchors(fragment: str, max_anchors: int) -> str:
    """If a chapter exceeds ``max_anchors``, strip excess ``id`` attrs from non-heading tags."""
    if count_navigable_anchors(fragment) <= max_anchors:
        return fragment

    kept = 0

    def _strip_if_excess(match: re.Match[str]) -> str:
        nonlocal kept
        tag = match.group(1)
        attrs_before = match.group(2)
        tag_lower = tag.lower()
        if tag_lower == "span":
            return match.group(0)
        if kept < max_anchors:
            kept += 1
            return match.group(0)
        # Drop excess id attribute while keeping element and preceding attributes
        return f"<{tag}{attrs_before}"

    return _ID_ATTR_RE.sub(_strip_if_excess, fragment)


def _repair_html_fragment_to_xhtml(fragment: str) -> str:
    """Repair malformed HTML into well-formed XHTML fragment via lxml (if available)."""
    if not _HAS_LXML:
        # Fallback: escape raw text safely so Expat never crashes
        return f"<p>{xml_escape(fragment)}</p>"

    wrapped = f"<div>{fragment}</div>"
    try:
        root = _lxml_html.fragment_fromstring(wrapped, create_parent=False)
    except Exception:
        nodes = _lxml_html.fragments_fromstring(fragment)
        root = _lxml_etree.Element("div")
        for node in nodes:
            if isinstance(node, str):
                p = _lxml_etree.SubElement(root, "p")
                p.text = node
            else:
                root.append(node)

    # Remove script/style/iframe/etc. elements cleanly
    for bad in root.xpath(".//script | .//style | .//iframe | .//object | .//embed | .//form | .//input | .//button"):
        parent = bad.getparent()
        if parent is not None:
            parent.remove(bad)

    # Strip invalid XML attribute names or boolean attributes without values
    for elem in root.iter():
        if not isinstance(elem.tag, str):
            continue
        for attr_name in list(elem.attrib.keys()):
            if not re.match(r"^[A-Za-z_:][A-Za-z0-9._:-]*$", attr_name):
                del elem.attrib[attr_name]

    serialized_parts: list[str] = []
    if root.text and root.text.strip():
        serialized_parts.append(f"<p>{xml_escape(root.text)}</p>")
    for child in root:
        serialized_parts.append(
            _lxml_etree.tostring(child, encoding="unicode", method="xml")
        )
    return "\n".join(serialized_parts)


def ensure_valid_xhtml_fragment(
    fragment: str,
    *,
    max_anchors: int = SAFE_ANCHORS_PER_CHAPTER,
) -> tuple[str, int, list[str]]:
    """Sanitize and validate an HTML/XHTML fragment so Expat parses it with zero errors.

    Returns ``(clean_xhtml_fragment, anchor_count, warnings)``.
    """
    warnings: list[str] = []
    cleaned = sanitize_xml_text(fragment)
    cleaned = _FORBIDDEN_BLOCK_TAG_RE.sub("", cleaned)
    cleaned = _FORBIDDEN_SELF_CLOSING_RE.sub("", cleaned)
    cleaned = replace_html_named_entities(cleaned)
    cleaned = _VOID_HTML_TAG_RE.sub(lambda m: f"<{m.group(1)}{m.group(2)}/>", cleaned)

    probe = f'<div xmlns="http://www.w3.org/1999/xhtml">{cleaned}</div>'.encode("utf-8")
    try:
        validate_xml_with_expat(probe, "fragment")
    except ValueError:
        warnings.append("Repaired non-well-formed HTML fragment via lxml XML serializer")
        repaired = _repair_html_fragment_to_xhtml(cleaned)
        repaired = sanitize_xml_text(repaired)
        repaired = replace_html_named_entities(repaired)
        probe2 = f'<div xmlns="http://www.w3.org/1999/xhtml">{repaired}</div>'.encode("utf-8")
        validate_xml_with_expat(probe2, "repaired-fragment")
        cleaned = repaired

    anchor_count = count_navigable_anchors(cleaned)
    if anchor_count > max_anchors:
        warnings.append(
            f"Trimmed chapter anchors from {anchor_count} to {max_anchors} for CrossPoint safety"
        )
        cleaned = _trim_excess_anchors(cleaned, max_anchors)
        anchor_count = count_navigable_anchors(cleaned)

    return cleaned, anchor_count, warnings


def normalize_step_heading(step_number: int, title: str) -> str:
    """Format a clean step title avoiding duplicated 'Шаг N. Шаг N: ...' prefixes."""
    clean = sanitize_xml_text(title).strip()
    if not clean:
        return f"Шаг {step_number}"
    if _DUPLICATE_STEP_PREFIX_RE.match(clean):
        return clean
    return f"Шаг {step_number}. {clean}"


def slugify(text: str, fallback: str = "item") -> str:
    """Create a deterministic ASCII filename-safe slug (with Cyrillic transliteration)."""
    translit = {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo",
        "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
        "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
        "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
        "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    }
    lowered = sanitize_xml_text(text).lower()
    mapped = "".join(translit.get(ch, ch) for ch in lowered)
    slug = re.sub(r"[^a-z0-9]+", "_", mapped).strip("_")
    return slug[:64] or fallback


def _make_manifest_id(prefix: str, href: str, used_ids: set[str]) -> str:
    """Generate a valid XML NCName ID unique within the OPF manifest."""
    stem = re.sub(r"[^a-zA-Z0-9_-]+", "_", Path(href).stem).strip("_") or "item"
    base = f"{prefix}_{stem}"
    if not base[0].isalpha():
        base = f"id_{base}"
    candidate = base
    suffix = 2
    while candidate in used_ids:
        candidate = f"{base}_{suffix}"
        suffix += 1
    used_ids.add(candidate)
    return candidate


# ---------------------------------------------------------------------------
# Stylesheet Generation (CrossPoint 2.1.0 X4C Optimized)
# ---------------------------------------------------------------------------


def generate_font_face_css(
    fonts: Iterable[FontSpec],
    *,
    body_family: str = DEFAULT_BODY_FONT_FAMILY,
    math_family: str = DEFAULT_MATH_FONT_FAMILY,
) -> str:
    """Emit CrossPoint-compatible ``@font-face`` rules for embedded TTF/OTF fonts.

    CrossPoint's ``CssParser::parseFontFace`` resolves ``url(...)`` relative to
    the CSS file directory (``OEBPS/styles/`` -> ``../fonts/<file>.ttf``).

    Per ``x4c_epub_spec.md`` §2.3, emits an ``EduMath`` alias pointing to the
    exact same ``EduSerif`` TTF files so inline math, Greek, floor/ceil, and
    headings render with full-coverage TTFs even under CrossPoint's default
    ``PublisherFonts::Accents`` setting (with zero extra EPUB file size).
    """
    font_list = list(fonts)
    blocks: list[str] = []

    def _fmt_block(family: str, font: FontSpec) -> str:
        weight = "bold" if font.weight.lower() in ("bold", "700", "600", "800", "900") else "normal"
        style = "italic" if font.style.lower() in ("italic", "oblique") else "normal"
        fmt = "opentype" if Path(font.resolved_filename).suffix.lower() == ".otf" else "truetype"
        return (
            "@font-face {\n"
            f'  font-family: "{family}";\n'
            f"  font-weight: {weight};\n"
            f"  font-style: {style};\n"
            f'  src: url("{font.css_src}") format("{fmt}");\n'
            "}"
        )

    for font in font_list:
        blocks.append(_fmt_block(font.family, font))

    # Emit math alias family pointing to body serif faces if not already declared
    has_math_explicit = any(f.family == math_family for f in font_list)
    if math_family and math_family != body_family and not has_math_explicit:
        for font in font_list:
            if font.family == body_family:
                blocks.append(_fmt_block(math_family, font))

    return "\n\n".join(blocks)


def generate_book_css(config: BookConfig) -> str:
    """Build the canonical CrossPoint X4C stylesheet (``OEBPS/styles/x4c.css``).

    Strictly aligned with ``edu-book/docs/x4c_epub_spec.md``:
    - Dual-family ``EduSerif`` + ``EduMath`` alias + ``EduMono`` for ``Accents`` mode
    - Shaded boxes strictly use ``#e8e8e8`` (luminance 232, inside CrossPoint's ``128..239`` band)
    - ``rem`` font sizes to prevent nested compounding
    - Framed ``<pre>`` at ``0.58rem`` (``white-space: pre``) fitting <= 42 chars on 480px portrait
    - Zero CSS ``width``/``height`` on formula ``<img>`` tags
    """
    if config.custom_css is not None:
        base_css = config.custom_css
        if config.fonts and "@font-face" not in base_css:
            font_rules = generate_font_face_css(
                config.fonts,
                body_family=config.body_font_family,
                math_family=config.math_font_family,
            )
            base_css = f"{font_rules}\n\n{base_css}"
        if config.extra_css:
            base_css = f"{base_css}\n\n{config.extra_css}"
        return base_css.strip() + "\n"

    font_faces = generate_font_face_css(
        config.fonts,
        body_family=config.body_font_family,
        math_family=config.math_font_family,
    )
    has_body = any(f.family == config.body_font_family for f in config.fonts)
    has_mono = any(f.family == config.mono_font_family for f in config.fonts)

    body_family = f'"{config.body_font_family}", serif' if has_body else "serif"
    math_family = f'"{config.math_font_family}", serif' if has_body else "serif"
    mono_family = f'"{config.mono_font_family}", monospace' if has_mono else "monospace"

    rules = f"""/* Codeforces EDU Theory Book — Xteink X4 Classic (CrossPoint 2.1.0, 480x800 E-Ink) */

/* === Base Body & Prose === */
body {{
  font-family: {body_family};
  margin: 0;
  padding: 0;
}}

p {{
  margin-top: 0.25em;
  margin-bottom: 0.45em;
  text-align: justify;
}}

/* === Breadcrumb & Chapter Hierarchy === */
.breadcrumb,
.step-breadcrumb {{
  font-family: {mono_family};
  font-size: 0.72rem;
  text-align: left;
  margin-top: 0;
  margin-bottom: 0.4em;
  padding-bottom: 4px;
  border-bottom: 1px solid #000000;
}}

h1 {{
  font-family: {math_family};
  font-size: 1.4rem;
  font-weight: bold;
  text-align: left;
  margin-top: 0.35em;
  margin-bottom: 0.6em;
  padding-bottom: 4px;
  border-bottom: 2px solid #000000;
}}

h2 {{
  font-family: {math_family};
  font-size: 1.2rem;
  font-weight: bold;
  text-align: left;
  margin-top: 0.9em;
  margin-bottom: 0.4em;
  padding-bottom: 2px;
  border-bottom: 1px solid #000000;
}}

h3 {{
  font-family: {math_family};
  font-size: 1.05rem;
  font-weight: bold;
  text-align: left;
  margin-top: 0.75em;
  margin-bottom: 0.3em;
}}

h4 {{
  font-family: {math_family};
  font-size: 1rem;
  font-weight: bold;
  text-align: left;
  margin-top: 0.6em;
  margin-bottom: 0.25em;
}}

hr {{
  border-top: 1px solid #000000;
  margin-top: 0.8em;
  margin-bottom: 0.8em;
}}

/* === Inline Math & Symbols (Active in Accents + All Modes) === */
.math,
.math-inline,
.sym {{
  font-family: {math_family};
  font-size: 1rem;
}}

.math-var {{
  font-family: {math_family};
  font-style: italic;
}}

/* === Display Formula & Diagram Figures === */
figure,
.diagram {{
  text-align: center;
  margin-top: 0.6em;
  margin-bottom: 0.6em;
  margin-left: 0;
  margin-right: 0;
}}

figure.formula,
.math-display,
.math-block {{
  text-align: center;
  margin-top: 0.5em;
  margin-bottom: 0.5em;
  padding: 4px 2px;
}}

figcaption,
p.caption {{
  font-family: {math_family};
  font-size: 0.85rem;
  font-style: italic;
  text-align: center;
  margin-top: 0.25em;
  margin-bottom: 0.4em;
}}

/* === Code Blocks & Inline Code (0.58rem fits <= 42 chars on 480px portrait) === */
code,
kbd,
samp,
tt {{
  font-family: {mono_family};
  font-size: 0.85rem;
}}

pre,
pre.code-block {{
  font-family: {mono_family};
  font-size: 0.58rem;
  white-space: pre;
  text-align: left;
  border: 1px solid #000000;
  background-color: #e8e8e8;
  padding: 5px 6px;
  margin-top: 0.5em;
  margin-bottom: 0.65em;
}}

pre code {{
  font-family: {mono_family};
  font-size: 0.58rem;
}}

/* === Callout Boxes (#e8e8e8 = lum 232 -> CrossPoint LightGray shading) === */
div.callout,
.callout-proof,
.callout-hint,
.callout-note {{
  border-left: 3px solid #000000;
  border-top: 1px solid #000000;
  border-right: 1px solid #000000;
  border-bottom: 1px solid #000000;
  background-color: #e8e8e8;
  padding: 6px 8px;
  margin-top: 0.6em;
  margin-bottom: 0.7em;
  text-align: left;
}}

div.callout.spoiler {{
  border-left: 3px solid #000000;
  border-top: 1px dashed #000000;
  border-right: 1px dashed #000000;
  border-bottom: 1px dashed #000000;
  background-color: #e8e8e8;
}}

div.callout-theorem,
div.callout-definition,
div.callout-invariant,
div.callout-lemma {{
  border-left: 4px solid #000000;
  border-top: 2px solid #000000;
  border-right: 1px solid #000000;
  border-bottom: 2px solid #000000;
  background-color: #e8e8e8;
  padding: 6px 8px;
  margin-top: 0.6em;
  margin-bottom: 0.7em;
  text-align: left;
}}

div.callout.video-notes,
div.callout.video-placeholder {{
  border-left: 3px double #000000;
  border-top: 1px solid #000000;
  border-right: 1px solid #000000;
  border-bottom: 1px solid #000000;
  background-color: #ffffff;
}}

div.callout h4,
.callout-title {{
  font-family: {math_family};
  font-size: 0.95rem;
  font-weight: bold;
  text-align: left;
  margin-top: 0;
  margin-bottom: 0.3em;
}}

blockquote {{
  border-left: 3px solid #000000;
  padding: 4px 8px;
  margin-top: 0.5em;
  margin-bottom: 0.6em;
  margin-left: 0.3em;
  margin-right: 0;
  font-style: italic;
  text-align: left;
}}

/* === Lists === */
ul,
ol {{
  margin-top: 0.3em;
  margin-bottom: 0.5em;
  padding-left: 1.1em;
}}

li {{
  margin-top: 0.15em;
  margin-bottom: 0.25em;
}}

/* === Tables (CrossPoint Grid Engine: <= 4 columns, inline cells only) === */
table {{
  border: 1px solid #000000;
  margin-top: 0.5em;
  margin-bottom: 0.6em;
}}

th,
td {{
  border: 1px solid #000000;
  padding: 3px 4px;
  font-size: 0.85rem;
  text-align: left;
}}

th {{
  font-weight: bold;
}}

/* === Structural Front Matter & Dividers === */
.cover-page {{
  text-align: center;
  margin: 0;
  padding: 0;
}}

div.divider-page {{
  margin-top: 1.2em;
  margin-bottom: 0.9em;
  padding: 10px 10px;
  border-top: 3px double #000000;
  border-bottom: 3px double #000000;
  text-align: center;
}}

div.topic-divider {{
  margin-top: 0.6em;
  margin-bottom: 0.85em;
  padding: 8px 10px;
  border-top: 2px solid #000000;
  border-bottom: 2px solid #000000;
  background-color: #e8e8e8;
  text-align: left;
}}

.book-kicker,
.part-kicker,
.topic-kicker {{
  font-family: {mono_family};
  font-size: 0.8rem;
  text-transform: uppercase;
  text-align: center;
  margin-bottom: 0.4em;
}}

.topic-kicker {{
  text-align: left;
}}

.book-title,
.part-title,
.topic-title {{
  font-family: {math_family};
  font-size: 1.5rem;
  font-weight: bold;
  text-align: center;
  border-bottom: none;
  margin-top: 0.2em;
  margin-bottom: 0.5em;
}}

.topic-title {{
  text-align: left;
  font-size: 1.4rem;
}}

.book-subtitle,
.part-subtitle {{
  font-size: 0.95rem;
  font-style: italic;
  text-align: center;
  margin-bottom: 0.4em;
}}

.book-meta {{
  font-family: {mono_family};
  font-size: 0.8rem;
  text-align: center;
  margin-bottom: 0.25em;
}}

.stats-box {{
  margin-top: 0.7em;
  margin-bottom: 0.8em;
  padding: 6px 8px;
  border: 1px solid #000000;
  background-color: #e8e8e8;
  font-size: 0.88rem;
  text-align: left;
}}

.topic-summary {{
  font-size: 0.88rem;
  text-align: left;
  margin-bottom: 0;
}}

/* === Full TOC Page === */
.toc-list {{
  list-style-type: none;
  padding-left: 0;
}}

.toc-part {{
  font-family: {math_family};
  font-weight: bold;
  font-size: 1.05rem;
  margin-top: 0.75em;
  margin-bottom: 0.25em;
  padding-bottom: 2px;
  border-bottom: 1px solid #000000;
  text-align: left;
}}

.toc-topic {{
  font-family: {math_family};
  font-weight: bold;
  margin-top: 0.4em;
  margin-bottom: 0.15em;
  padding-left: 0.4em;
  text-align: left;
}}

.toc-lesson {{
  margin-top: 0.15em;
  margin-bottom: 0.12em;
  padding-left: 0.95em;
  font-size: 0.92rem;
  text-align: left;
}}

.toc-step {{
  margin-top: 0.1em;
  margin-bottom: 0.1em;
  padding-left: 1.4em;
  font-size: 0.86rem;
  text-align: left;
}}

/* === Step Footer === */
.step-footer {{
  margin-top: 1.2em;
  padding-top: 4px;
  border-top: 1px solid #000000;
  font-family: {mono_family};
  font-size: 0.72rem;
  text-align: left;
}}

.page-break {{
  page-break-before: always;
}}
"""

    sections = [s for s in (font_faces, rules.strip(), config.extra_css.strip()) if s]
    return "\n\n".join(sections) + "\n"


# ---------------------------------------------------------------------------
# XHTML Page Builders
# ---------------------------------------------------------------------------


def wrap_xhtml_document(
    title: str,
    body_html: str,
    *,
    language: str = "ru",
    stylesheet_href: str = f"../{STYLESHEET_HREF}",
    body_class: str | None = None,
) -> bytes:
    """Wrap an XHTML body fragment into a valid EPUB 2+3 XHTML 1.1 / HTML5 XML document."""
    esc_title = xml_escape(title)
    esc_lang = xml_escape(language or "ru")
    body_attr = f' class="{xml_escape(body_class)}"' if body_class else ""
    doc = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<!DOCTYPE html>\n"
        f'<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="{esc_lang}" lang="{esc_lang}">\n'
        "<head>\n"
        '  <meta charset="utf-8"/>\n'
        f"  <title>{esc_title}</title>\n"
        f'  <link rel="stylesheet" type="text/css" href="{xml_escape(stylesheet_href)}"/>\n'
        "</head>\n"
        f"<body{body_attr}>\n"
        f"{body_html}\n"
        "</body>\n"
        "</html>\n"
    )
    xml_bytes = doc.encode("utf-8")
    validate_xml_with_expat(xml_bytes, label=f"xhtml:{title}")
    return xml_bytes


def _build_cover_page(config: BookConfig, cover_href: str) -> _ChapterRecord:
    rel_src = f"../{cover_href}"
    body = (
        '<div class="cover-page">\n'
        f'  <img src="{xml_escape(rel_src)}" alt="{xml_escape(config.title)}"/>\n'
        "</div>"
    )
    xhtml_bytes = wrap_xhtml_document(
        f"{config.title} — Обложка",
        body,
        language=config.language,
        body_class="cover-page",
    )
    return _ChapterRecord(
        item_id="ch_cover",
        href="text/000_cover.xhtml",
        title="Обложка",
        xhtml_bytes=xhtml_bytes,
    )


def _build_title_and_guide_page(
    config: BookConfig,
    courses: list[CourseInput],
    *,
    topic_count: int,
    lesson_count: int,
    step_count: int,
) -> _ChapterRecord:
    course_rows: list[str] = []
    for course in courses:
        t_cnt = len(course.topics)
        s_cnt = sum(len(lesson.steps) for topic in course.topics for lesson in topic.lessons)
        roman = to_roman(course.part_number)
        subtitle_part = f" — {xml_escape(course.subtitle)}" if course.subtitle else ""
        course_rows.append(
            f"<li><strong>Часть {roman}. {xml_escape(course.title)}</strong>"
            f"{subtitle_part} ({t_cnt} разд., {s_cnt} шаг.)</li>"
        )

    courses_html = (
        "<h2>Содержание издания</h2>\n<ul>\n" + "\n".join(course_rows) + "\n</ul>"
        if course_rows
        else ""
    )

    desc_html = f"<p>{xml_escape(config.description)}</p>" if config.description else ""
    subtitle_html = (
        f'<p class="book-subtitle">{xml_escape(config.subtitle)}</p>'
        if config.subtitle
        else ""
    )

    guide_html = ""
    if config.include_readers_guide:
        guide_html = (
            '<div class="guide-section">\n'
            "  <h2>Памятка читателя (Xteink X4 Classic)</h2>\n"
            '  <p>Книга свёрстана специально для портретного E-Ink экрана 480<span class="sym">×</span>800 '
            "(CrossPoint Reader) с встроенными шрифтами, полностью покрывающими "
            "кириллицу, латиницу, греческий алфавит и математическую нотацию.</p>\n"
            '  <div class="callout callout-theorem">\n'
            "    <h4>Определения, теоремы и инварианты</h4>\n"
            "    <p>Ключевые формальные утверждения и инварианты алгоритмов выделены "
            "рамкой с жирной левой полосой и светло-серым фоном.</p>\n"
            "  </div>\n"
            '  <div class="callout spoiler">\n'
            "    <h4>Доказательства, разборы и раскрытые спойлеры</h4>\n"
            "    <p>Все интерактивные спойлеры Codeforces EDU раскрыты прямо в тексте "
            "внутри отдельных блоков, чтобы доказательства и подсказки читались офлайн.</p>\n"
            "  </div>\n"
            '  <pre class="code-block">// Код адаптирован под экран X4C (≤42):\n'
            "// длинные строки переносятся с ↳\n"
            "int mid = l + (r - l) / 2;</pre>\n"
            "  <p>Навигация: в верхнем колонтитуле каждого шага указан путь "
            "<strong>Курс · Раздел · Урок</strong>. Используйте оглавление устройства "
            "для быстрого перехода между частями, разделами и шагами теории.</p>\n"
            "</div>"
        )

    body = (
        '<div class="divider-page">\n'
        '  <p class="book-kicker">Codeforces EDU · Offline Textbook</p>\n'
        f'  <h1 class="book-title">{xml_escape(config.title)}</h1>\n'
        f"  {subtitle_html}\n"
        f'  <p class="book-meta">{xml_escape(config.author)}</p>\n'
        f'  <p class="book-meta">{xml_escape(config.publisher)}</p>\n'
        "</div>\n"
        f"{desc_html}\n"
        '<div class="stats-box">\n'
        f"  <strong>Объём книги:</strong> курсов: {len(courses)} · разделов: {topic_count} · "
        f"уроков: {lesson_count} · теоретических шагов: {step_count}\n"
        "</div>\n"
        f"{courses_html}\n"
        f"{guide_html}"
    )

    xhtml_bytes = wrap_xhtml_document(
        f"{config.title} — О книге",
        body,
        language=config.language,
    )
    return _ChapterRecord(
        item_id="ch_title_guide",
        href="text/001_title_guide.xhtml",
        title="О книге и памятка читателя",
        xhtml_bytes=xhtml_bytes,
    )


def _build_full_toc_page(
    config: BookConfig,
    toc_entries: list[dict[str, Any]],
) -> _ChapterRecord:
    """Build a readable, clickable Full Table of Contents chapter in the spine."""
    lines: list[str] = ["<h1>Оглавление</h1>"]
    for part in toc_entries:
        if config.include_part_dividers and part.get("href"):
            rel = Path(part["href"]).name
            lines.append(
                f'<p class="toc-part"><a href="{xml_escape(rel)}">'
                f'{xml_escape(part["label"])}</a></p>'
            )
        for topic in part["topics"]:
            rel_t = Path(topic["href"]).name
            lines.append(
                f'<p class="toc-topic"><a href="{xml_escape(rel_t)}">'
                f'{xml_escape(topic["label"])}</a></p>'
            )
            for lesson in topic["lessons"]:
                if lesson.get("show_lesson_heading") and lesson.get("href"):
                    rel_l = Path(lesson["href"]).name
                    lines.append(
                        f'<p class="toc-lesson"><a href="{xml_escape(rel_l)}">'
                        f'{xml_escape(lesson["label"])}</a></p>'
                    )
                for step in lesson["steps"]:
                    rel_s = Path(step["href"]).name
                    cls = "toc-step" if lesson.get("show_lesson_heading") else "toc-lesson"
                    lines.append(
                        f'<p class="{cls}"><a href="{xml_escape(rel_s)}">'
                        f'{xml_escape(step["label"])}</a></p>'
                    )

    body = "\n".join(lines)
    xhtml_bytes = wrap_xhtml_document(
        "Оглавление",
        body,
        language=config.language,
    )
    return _ChapterRecord(
        item_id="ch_toc",
        href="text/002_toc.xhtml",
        title="Оглавление",
        xhtml_bytes=xhtml_bytes,
    )


def _build_part_divider_page(
    config: BookConfig,
    course: CourseInput,
    topic_links: list[tuple[str, str, int, int]],
    href: str,
    item_id: str,
) -> _ChapterRecord:
    roman = to_roman(course.part_number)
    subtitle_html = (
        f'<p class="part-subtitle">{xml_escape(course.subtitle)}</p>'
        if course.subtitle
        else ""
    )
    desc_html = (
        f"<p>{xml_escape(course.description)}</p>" if course.description else ""
    )
    topic_items: list[str] = []
    for idx, (t_title, t_href, l_cnt, s_cnt) in enumerate(topic_links, start=1):
        rel = Path(t_href).name
        topic_items.append(
            f'<li><a href="{xml_escape(rel)}">{idx}. {xml_escape(t_title)}</a> '
            f"({l_cnt} ур., {s_cnt} шаг.)</li>"
        )
    topics_list = (
        "<h2>Разделы курса</h2>\n<ol>\n" + "\n".join(topic_items) + "\n</ol>"
        if topic_items
        else ""
    )
    body = (
        '<div class="divider-page">\n'
        f'  <p class="part-kicker">Часть {roman}</p>\n'
        f'  <h1 class="part-title">{xml_escape(course.title)}</h1>\n'
        f"  {subtitle_html}\n"
        "</div>\n"
        f"{desc_html}\n"
        f"{topics_list}"
    )
    xhtml_bytes = wrap_xhtml_document(
        f"Часть {roman}. {course.title}",
        body,
        language=config.language,
    )
    return _ChapterRecord(
        item_id=item_id,
        href=href,
        title=f"Часть {roman}. {course.title}",
        xhtml_bytes=xhtml_bytes,
    )


def _build_topic_divider_page(
    config: BookConfig,
    course: CourseInput,
    topic: TopicInput,
    lesson_summaries: list[tuple[LessonInput, list[tuple[StepInput, str]]]],
    href: str,
    item_id: str,
) -> _ChapterRecord:
    roman = to_roman(course.part_number)
    total_steps = sum(len(steps) for _, steps in lesson_summaries)
    kicker = (
        f"Часть {roman} · {course.title}"
        if config.include_part_dividers
        else course.title
    )
    desc_html = (
        f"<p>{xml_escape(topic.description)}</p>" if topic.description else ""
    )

    lesson_blocks: list[str] = []
    for lesson, step_pairs in lesson_summaries:
        if not step_pairs:
            continue
        if len(step_pairs) == 1 and lesson.title.strip().lower() == step_pairs[0][0].title.strip().lower():
            st, st_href = step_pairs[0]
            rel = Path(st_href).name
            lesson_blocks.append(
                f'<li><a href="{xml_escape(rel)}">{xml_escape(lesson.title)}</a></li>'
            )
        else:
            sub_items = []
            for st, st_href in step_pairs:
                rel = Path(st_href).name
                label = normalize_step_heading(st.step_number, st.title)
                sub_items.append(f'<li><a href="{xml_escape(rel)}">{xml_escape(label)}</a></li>')
            sub_html = "\n<ul>\n" + "\n".join(sub_items) + "\n</ul>"
            lesson_blocks.append(
                f"<li><strong>Урок {lesson.lesson_number}. {xml_escape(lesson.title)}</strong>{sub_html}</li>"
            )

    summary_list = (
        "<h2>Программа раздела</h2>\n<ol>\n" + "\n".join(lesson_blocks) + "\n</ol>"
        if lesson_blocks
        else ""
    )

    body = (
        '<div class="topic-divider">\n'
        f'  <p class="topic-kicker">{xml_escape(kicker)}</p>\n'
        f'  <h1 class="topic-title">{topic.topic_number}. {xml_escape(topic.title)}</h1>\n'
        f'  <p class="topic-summary">Уроков: {len(lesson_summaries)} · Теоретических шагов: {total_steps}</p>\n'
        "</div>\n"
        f"{desc_html}\n"
        f"{summary_list}"
    )

    xhtml_bytes = wrap_xhtml_document(
        f"{topic.topic_number}. {topic.title}",
        body,
        language=config.language,
    )
    return _ChapterRecord(
        item_id=item_id,
        href=href,
        title=f"{topic.topic_number}. {topic.title}",
        xhtml_bytes=xhtml_bytes,
    )


def _build_step_chapter(
    config: BookConfig,
    course: CourseInput,
    topic: TopicInput,
    lesson: LessonInput,
    step: StepInput,
    href: str,
    item_id: str,
) -> tuple[_ChapterRecord, list[str]]:
    course_label = step.course_title or course.title
    topic_label = step.topic_title or topic.title
    lesson_label = step.lesson_title or lesson.title

    breadcrumb_parts = [p.strip() for p in (course_label, topic_label, lesson_label) if p and p.strip()]
    # Deduplicate adjacent identical labels (e.g. if lesson title equals topic title)
    dedup_bc: list[str] = []
    for part in breadcrumb_parts:
        if not dedup_bc or dedup_bc[-1].lower() != part.lower():
            dedup_bc.append(part)
    breadcrumb_text = " · ".join(dedup_bc)

    heading = normalize_step_heading(step.step_number, step.title)
    clean_fragment, anchor_count, warnings = ensure_valid_xhtml_fragment(
        step.body_xhtml,
        max_anchors=config.max_anchors_per_chapter,
    )

    # Avoid emitting duplicate <h1> if body already starts with the exact same h1
    body_parts: list[str] = [
        f'<p class="breadcrumb step-breadcrumb">{xml_escape(breadcrumb_text)}</p>',
        f"<h1>{xml_escape(heading)}</h1>",
        clean_fragment if clean_fragment.strip() else "<p>Материал данного шага отсутствует.</p>",
    ]

    if step.source_url:
        # Plain text reference (not a dead offline link)
        body_parts.append(
            '<div class="step-footer">\n'
            f"  Источник: {xml_escape(step.source_url)}\n"
            "</div>"
        )

    body_html = "\n".join(body_parts)
    xhtml_bytes = wrap_xhtml_document(
        heading,
        body_html,
        language=config.language,
    )
    record = _ChapterRecord(
        item_id=item_id,
        href=href,
        title=heading,
        xhtml_bytes=xhtml_bytes,
        anchor_count=anchor_count,
        is_step_chapter=True,
    )
    return record, warnings


# ---------------------------------------------------------------------------
# Package Metadata & Navigation XML Builders
# ---------------------------------------------------------------------------


def _compute_toc_stats(nodes: list[TocNode], depth: int = 1) -> tuple[int, int]:
    """Return ``(total_entries, max_depth)`` for a TocNode tree."""
    total = 0
    max_d = 0
    for node in nodes:
        total += 1
        max_d = max(max_d, depth)
        if node.children:
            child_total, child_depth = _compute_toc_stats(node.children, depth + 1)
            total += child_total
            max_d = max(max_d, child_depth)
    return total, max_d


def _clean_toc_label(label: str) -> str:
    """Strip soft hyphens (U+00AD) and normalize TOC labels to NFC per x4c_epub_spec.md §6.3."""
    return sanitize_xml_text(label).replace("\u00ad", "").strip()


def _render_ncx_navpoints(
    nodes: list[TocNode],
    play_order: list[int],
    indent: str = "    ",
) -> str:
    """Render hierarchical ``<navPoint>`` elements matching CrossPoint's ``TocNcxParser``.

    CrossPoint requires ``<navLabel><text>...</text></navLabel>`` and
    ``<content src="..."/>`` strictly BEFORE any nested ``<navPoint>``.
    """
    lines: list[str] = []
    for node in nodes:
        play_order[0] += 1
        order = play_order[0]
        label = _clean_toc_label(node.title)
        lines.append(f'{indent}<navPoint id="navPoint-{order}" playOrder="{order}">')
        lines.append(f"{indent}  <navLabel><text>{xml_escape(label)}</text></navLabel>")
        lines.append(f'{indent}  <content src="{xml_escape(node.href)}"/>')
        if node.children:
            lines.append(_render_ncx_navpoints(node.children, play_order, indent + "  "))
        lines.append(f"{indent}</navPoint>")
    return "\n".join(lines)


def build_toc_ncx(
    *,
    book_id: str,
    title: str,
    toc_nodes: list[TocNode],
) -> bytes:
    """Build valid EPUB 2 ``OEBPS/toc.ncx`` validated with Expat."""
    _, max_depth = _compute_toc_stats(toc_nodes)
    max_depth = max(1, max_depth)
    play_order = [0]
    navpoints_xml = _render_ncx_navpoints(toc_nodes, play_order)
    ncx = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        "  <head>\n"
        f'    <meta name="dtb:uid" content="{xml_escape(book_id)}"/>\n'
        f'    <meta name="dtb:depth" content="{max_depth}"/>\n'
        '    <meta name="dtb:totalPageCount" content="0"/>\n'
        '    <meta name="dtb:maxPageNumber" content="0"/>\n'
        "  </head>\n"
        f"  <docTitle><text>{xml_escape(title)}</text></docTitle>\n"
        "  <navMap>\n"
        f"{navpoints_xml}\n"
        "  </navMap>\n"
        "</ncx>\n"
    )
    ncx_bytes = ncx.encode("utf-8")
    validate_xml_with_expat(ncx_bytes, label="OEBPS/toc.ncx")
    return ncx_bytes


def _render_nav_ol(nodes: list[TocNode], indent: str = "      ") -> str:
    """Render nested ``<ol><li><a href="...">...</a>...</li></ol>`` matching ``TocNavParser``."""
    lines: list[str] = [f"{indent}<ol>"]
    for node in nodes:
        label = _clean_toc_label(node.title)
        if node.children:
            lines.append(
                f'{indent}  <li><a href="{xml_escape(node.href)}">{xml_escape(label)}</a>'
            )
            lines.append(_render_nav_ol(node.children, indent + "    "))
            lines.append(f"{indent}  </li>")
        else:
            lines.append(
                f'{indent}  <li><a href="{xml_escape(node.href)}">{xml_escape(label)}</a></li>'
            )
    lines.append(f"{indent}</ol>")
    return "\n".join(lines)


def build_nav_xhtml(
    *,
    title: str,
    language: str,
    toc_nodes: list[TocNode],
    cover_page_href: str | None = None,
    toc_page_href: str | None = None,
    start_page_href: str | None = None,
) -> bytes:
    """Build valid EPUB 3 ``OEBPS/nav.xhtml`` matching CrossPoint's ``TocNavParser``."""
    ol_xml = _render_nav_ol(toc_nodes, indent="      ")
    landmarks_items: list[str] = []
    if cover_page_href:
        landmarks_items.append(
            f'        <li><a epub:type="cover" href="{xml_escape(cover_page_href)}">Обложка</a></li>'
        )
    if toc_page_href:
        landmarks_items.append(
            f'        <li><a epub:type="toc" href="{xml_escape(toc_page_href)}">Оглавление</a></li>'
        )
    if start_page_href:
        landmarks_items.append(
            f'        <li><a epub:type="bodymatter" href="{xml_escape(start_page_href)}">Начало</a></li>'
        )

    landmarks_section = ""
    if landmarks_items:
        landmarks_section = (
            '  <nav epub:type="landmarks" hidden="hidden">\n'
            "    <h2>Ориентиры</h2>\n"
            "    <ol>\n"
            + "\n".join(landmarks_items)
            + "\n    </ol>\n"
            "  </nav>\n"
        )

    nav_doc = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<!DOCTYPE html>\n"
        f'<html xmlns="http://www.w3.org/1999/xhtml" '
        f'xmlns:epub="http://www.idpf.org/2007/ops" '
        f'xml:lang="{xml_escape(language)}" lang="{xml_escape(language)}">\n'
        "<head>\n"
        '  <meta charset="utf-8"/>\n'
        f"  <title>{xml_escape(title)} — Содержание</title>\n"
        f'  <link rel="stylesheet" type="text/css" href="{STYLESHEET_HREF}"/>\n'
        "</head>\n"
        "<body>\n"
        '  <nav epub:type="toc" id="toc">\n'
        "    <h1>Содержание</h1>\n"
        f"{ol_xml}\n"
        "  </nav>\n"
        f"{landmarks_section}"
        "</body>\n"
        "</html>\n"
    )
    nav_bytes = nav_doc.encode("utf-8")
    validate_xml_with_expat(nav_bytes, label="OEBPS/nav.xhtml")
    return nav_bytes


def build_container_xml() -> bytes:
    """Build standard ``META-INF/container.xml``."""
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        "  <rootfiles>\n"
        '    <rootfile full-path="OEBPS/content.opf" '
        'media-type="application/oebps-package+xml"/>\n'
        "  </rootfiles>\n"
        "</container>\n"
    )
    data = xml.encode("utf-8")
    validate_xml_with_expat(data, label="META-INF/container.xml")
    return data


def build_content_opf(
    *,
    config: BookConfig,
    book_id: str,
    modified_utc: str,
    manifest_entries: list[tuple[str, str, str, str | None]],
    spine_entries: list[tuple[str, bool]],
    cover_image_id: str | None = None,
    cover_page_href: str | None = None,
    toc_page_href: str | None = None,
    start_page_href: str | None = None,
) -> bytes:
    """Build EPUB 2+3 hybrid ``OEBPS/content.opf`` validated with Expat."""
    meta_lines = [
        f'    <dc:identifier id="BookId">{xml_escape(book_id)}</dc:identifier>',
        f"    <dc:title>{xml_escape(config.title)}</dc:title>",
        f"    <dc:creator>{xml_escape(config.author)}</dc:creator>",
        f"    <dc:language>{xml_escape(config.language)}</dc:language>",
        f"    <dc:publisher>{xml_escape(config.publisher)}</dc:publisher>",
        f'    <meta property="dcterms:modified">{xml_escape(modified_utc)}</meta>',
    ]
    if config.description:
        meta_lines.append(
            f"    <dc:description>{xml_escape(config.description)}</dc:description>"
        )
    if cover_image_id:
        # EPUB 2 cover metadata — CrossPoint's Tier 1 OPF lookup
        meta_lines.append(
            f'    <meta name="cover" content="{xml_escape(cover_image_id)}"/>'
        )

    manifest_lines: list[str] = []
    for item_id, href, media_type, props in manifest_entries:
        prop_attr = f' properties="{xml_escape(props)}"' if props else ""
        manifest_lines.append(
            f'    <item id="{xml_escape(item_id)}" href="{xml_escape(href)}" '
            f'media-type="{xml_escape(media_type)}"{prop_attr}/>'
        )

    spine_lines: list[str] = []
    for item_id, linear in spine_entries:
        linear_attr = "" if linear else ' linear="no"'
        spine_lines.append(f'    <itemref idref="{xml_escape(item_id)}"{linear_attr}/>')

    guide_lines: list[str] = []
    if cover_page_href:
        guide_lines.append(
            f'    <reference type="cover" title="Обложка" href="{xml_escape(cover_page_href)}"/>'
        )
    if toc_page_href:
        guide_lines.append(
            f'    <reference type="toc" title="Оглавление" href="{xml_escape(toc_page_href)}"/>'
        )
    if start_page_href:
        guide_lines.append(
            f'    <reference type="text" title="Начало" href="{xml_escape(start_page_href)}"/>'
        )

    guide_block = ""
    if guide_lines:
        guide_block = "  <guide>\n" + "\n".join(guide_lines) + "\n  </guide>\n"

    opf = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
        'unique-identifier="BookId" xml:lang="'
        + xml_escape(config.language)
        + '">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:opf="http://www.idpf.org/2007/opf">\n'
        + "\n".join(meta_lines)
        + "\n  </metadata>\n"
        "  <manifest>\n"
        + "\n".join(manifest_lines)
        + "\n  </manifest>\n"
        '  <spine toc="ncx">\n'
        + "\n".join(spine_lines)
        + "\n  </spine>\n"
        + guide_block
        + "</package>\n"
    )
    opf_bytes = opf.encode("utf-8")
    validate_xml_with_expat(opf_bytes, label="OEBPS/content.opf")
    return opf_bytes


# ---------------------------------------------------------------------------
# Core EPUB Assembly Entrypoint
# ---------------------------------------------------------------------------


def assemble_epub_bytes(
    courses: list[CourseInput],
    config: BookConfig,
    assets: Iterable[AssetFile] = (),
) -> tuple[bytes, AssemblyResult]:
    """Assemble a complete EPUB 2+3 archive in memory and return ``(bytes, AssemblyResult)``."""
    warnings: list[str] = []
    book_id = config.identifier.strip() if config.identifier else ""
    if not book_id:
        digest = hashlib.sha256(f"{config.title}|{config.author}".encode("utf-8")).hexdigest()[:16]
        book_id = f"urn:codeforces-edu:x4c:{digest}"

    modified_utc = config.modified_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Resolve cover bytes
    cover_bytes: bytes | None = config.cover_png
    if cover_bytes is None and config.cover_path is not None and config.cover_path.is_file():
        cover_bytes = config.cover_path.read_bytes()

    cover_href: str | None = "images/cover.png" if cover_bytes is not None else None

    # 2. Collect binary assets (deduplicated by normalized href)
    asset_map: dict[str, AssetFile] = {}
    if cover_bytes is not None:
        asset_map["images/cover.png"] = AssetFile(
            href="images/cover.png",
            data=cover_bytes,
            media_type="image/png",
            properties="cover-image",
            item_id="cover-image",
        )
    for asset in assets:
        norm_href = asset.href.lstrip("/")
        if norm_href.startswith("OEBPS/"):
            norm_href = norm_href[len("OEBPS/"):]
        if norm_href == "images/cover.png" and cover_bytes is not None:
            continue
        asset_map[norm_href] = AssetFile(
            href=norm_href,
            data=asset.data,
            source_path=asset.source_path,
            media_type=asset.media_type,
            properties=asset.properties,
            item_id=asset.item_id,
        )

    # 3. Pre-plan chapter paths and build course/topic/lesson/step chapters
    total_topics = sum(len(c.topics) for c in courses)
    total_lessons = sum(len(t.lessons) for c in courses for t in c.topics)
    total_steps = sum(len(l.steps) for c in courses for t in c.topics for l in t.lessons)

    body_chapters: list[_ChapterRecord] = []
    toc_nodes: list[TocNode] = []
    full_toc_model: list[dict[str, Any]] = []

    # Frontmatter chapters (Cover, Title & Guide, Full TOC)
    front_chapters: list[_ChapterRecord] = []
    cover_page_href: str | None = None
    if cover_href is not None:
        cover_ch = _build_cover_page(config, cover_href)
        front_chapters.append(cover_ch)
        cover_page_href = cover_ch.href

    title_guide_ch = _build_title_and_guide_page(
        config,
        courses,
        topic_count=total_topics,
        lesson_count=total_lessons,
        step_count=total_steps,
    )
    front_chapters.append(title_guide_ch)
    toc_nodes.append(TocNode(title="О книге", href=title_guide_ch.href))

    toc_page_href: str | None = "text/002_toc.xhtml" if config.include_full_toc_page else None
    if toc_page_href is not None:
        toc_nodes.append(TocNode(title="Оглавление", href=toc_page_href))

    first_content_href: str | None = None

    for c_idx, course in enumerate(courses, start=1):
        part_href = f"text/p{c_idx:02d}_part.xhtml"
        part_id = f"ch_p{c_idx:02d}_part"
        roman = to_roman(course.part_number)
        part_label = f"Часть {roman}. {course.title}"

        # Precompute topic hrefs so part divider can link to them
        topic_link_rows: list[tuple[str, str, int, int]] = []
        for t_idx, topic in enumerate(course.topics, start=1):
            t_href = f"text/p{c_idx:02d}_t{t_idx:02d}_topic.xhtml"
            t_lessons = len(topic.lessons)
            t_steps = sum(len(l.steps) for l in topic.lessons)
            topic_link_rows.append((topic.title, t_href, t_lessons, t_steps))

        part_toc_children: list[TocNode] = []
        part_model: dict[str, Any] = {
            "label": part_label,
            "href": part_href if config.include_part_dividers else None,
            "topics": [],
        }

        if config.include_part_dividers:
            part_ch = _build_part_divider_page(
                config, course, topic_link_rows, part_href, part_id
            )
            body_chapters.append(part_ch)
            if first_content_href is None:
                first_content_href = part_href

        for t_idx, topic in enumerate(course.topics, start=1):
            t_href = f"text/p{c_idx:02d}_t{t_idx:02d}_topic.xhtml"
            t_id = f"ch_p{c_idx:02d}_t{t_idx:02d}_topic"
            topic_label = f"{topic.topic_number}. {topic.title}"

            lesson_summaries: list[tuple[LessonInput, list[tuple[StepInput, str]]]] = []
            topic_step_chapters: list[_ChapterRecord] = []
            topic_toc_children: list[TocNode] = []
            topic_model: dict[str, Any] = {
                "label": topic_label,
                "href": t_href,
                "lessons": [],
            }

            for l_idx, lesson in enumerate(topic.lessons, start=1):
                step_pairs: list[tuple[StepInput, str]] = []
                step_toc_nodes: list[TocNode] = []
                lesson_step_models: list[dict[str, Any]] = []

                for s_idx, step in enumerate(lesson.steps, start=1):
                    s_href = f"text/p{c_idx:02d}_t{t_idx:02d}_l{l_idx:02d}_s{s_idx:02d}.xhtml"
                    s_id = f"ch_p{c_idx:02d}_t{t_idx:02d}_l{l_idx:02d}_s{s_idx:02d}"
                    ch_rec, ch_warnings = _build_step_chapter(
                        config, course, topic, lesson, step, s_href, s_id
                    )
                    warnings.extend(ch_warnings)
                    topic_step_chapters.append(ch_rec)
                    step_pairs.append((step, s_href))
                    step_toc_label = normalize_step_heading(step.step_number, step.title)
                    step_toc_nodes.append(TocNode(title=step_toc_label, href=s_href))
                    lesson_step_models.append({"label": step_toc_label, "href": s_href})

                if not step_pairs:
                    continue

                lesson_summaries.append((lesson, step_pairs))

                # Determine whether to group steps under a Lesson TOC level:
                # If a lesson has >1 step (or its title differs meaningfully from a single step),
                # show the lesson heading; otherwise link directly to avoid redundant nesting.
                single_identical = (
                    len(step_pairs) == 1
                    and lesson.title.strip().lower() == step_pairs[0][0].title.strip().lower()
                )
                if single_identical:
                    topic_toc_children.append(
                        TocNode(
                            title=f"Урок {lesson.lesson_number}. {lesson.title}",
                            href=step_pairs[0][1],
                        )
                    )
                    topic_model["lessons"].append(
                        {
                            "label": f"Урок {lesson.lesson_number}. {lesson.title}",
                            "href": step_pairs[0][1],
                            "show_lesson_heading": False,
                            "steps": [
                                {
                                    "label": f"Урок {lesson.lesson_number}. {lesson.title}",
                                    "href": step_pairs[0][1],
                                }
                            ],
                        }
                    )
                else:
                    lesson_label = f"Урок {lesson.lesson_number}. {lesson.title}"
                    topic_toc_children.append(
                        TocNode(
                            title=lesson_label,
                            href=step_pairs[0][1],
                            children=step_toc_nodes if len(step_toc_nodes) > 1 else [],
                        )
                    )
                    topic_model["lessons"].append(
                        {
                            "label": lesson_label,
                            "href": step_pairs[0][1],
                            "show_lesson_heading": len(step_toc_nodes) > 1,
                            "steps": lesson_step_models
                            if len(step_toc_nodes) > 1
                            else [{"label": lesson_label, "href": step_pairs[0][1]}],
                        }
                    )

            topic_ch = _build_topic_divider_page(
                config, course, topic, lesson_summaries, t_href, t_id
            )
            body_chapters.append(topic_ch)
            body_chapters.extend(topic_step_chapters)
            if first_content_href is None:
                first_content_href = t_href

            part_toc_children.append(
                TocNode(title=topic_label, href=t_href, children=topic_toc_children)
            )
            part_model["topics"].append(topic_model)

        if config.include_part_dividers:
            toc_nodes.append(
                TocNode(title=part_label, href=part_href, children=part_toc_children)
            )
        else:
            toc_nodes.extend(part_toc_children)
        full_toc_model.append(part_model)

    if config.include_full_toc_page:
        full_toc_ch = _build_full_toc_page(config, full_toc_model)
        front_chapters.append(full_toc_ch)

    all_chapters = front_chapters + body_chapters

    # 4. Build CSS, NCX, NAV, OPF, container.xml
    css_text = generate_book_css(config)
    css_bytes = css_text.encode("utf-8")

    toc_ncx_bytes = build_toc_ncx(
        book_id=book_id,
        title=config.title,
        toc_nodes=toc_nodes,
    )
    nav_xhtml_bytes = build_nav_xhtml(
        title=config.title,
        language=config.language,
        toc_nodes=toc_nodes,
        cover_page_href=cover_page_href,
        toc_page_href=toc_page_href,
        start_page_href=first_content_href or title_guide_ch.href,
    )
    container_bytes = build_container_xml()

    # Build manifest & spine
    used_ids: set[str] = {"ncx", "nav", "style_x4c"}
    manifest_entries: list[tuple[str, str, str, str | None]] = [
        ("ncx", "toc.ncx", "application/x-dtbncx+xml", None),
        ("nav", "nav.xhtml", "application/xhtml+xml", "nav"),
        ("style_x4c", STYLESHEET_HREF, "text/css", None),
    ]

    # Fonts
    font_payloads: list[tuple[str, bytes]] = []
    seen_font_hrefs: set[str] = set()
    for font in config.fonts:
        if font.href in seen_font_hrefs:
            continue
        if not font.path.is_file():
            raise FileNotFoundError(f"Embedded font file not found: {font.path}")
        font_data = font.path.read_bytes()
        seen_font_hrefs.add(font.href)
        font_id = _make_manifest_id("font", font.href, used_ids)
        manifest_entries.append((font_id, font.href, font.media_type, None))
        font_payloads.append((font.href, font_data))

    # Images / Assets
    asset_payloads: list[tuple[str, bytes]] = []
    cover_image_id: str | None = None
    for href in sorted(asset_map.keys()):
        asset = asset_map[href]
        raw = asset.read_bytes()
        if asset.item_id and asset.item_id not in used_ids:
            aid = asset.item_id
            used_ids.add(aid)
        else:
            aid = _make_manifest_id("img", href, used_ids)
        if asset.properties == "cover-image" or href == "images/cover.png":
            cover_image_id = aid
        manifest_entries.append((aid, href, asset.resolved_media_type, asset.properties))
        asset_payloads.append((href, raw))

    # Chapters
    spine_entries: list[tuple[str, bool]] = []
    for ch in all_chapters:
        used_ids.add(ch.item_id)
        manifest_entries.append((ch.item_id, ch.href, "application/xhtml+xml", None))
        spine_entries.append((ch.item_id, ch.linear))

    opf_bytes = build_content_opf(
        config=config,
        book_id=book_id,
        modified_utc=modified_utc,
        manifest_entries=manifest_entries,
        spine_entries=spine_entries,
        cover_image_id=cover_image_id,
        cover_page_href=cover_page_href,
        toc_page_href=toc_page_href,
        start_page_href=first_content_href or title_guide_ch.href,
    )

    # 5. Package deterministic ZIP with uncompressed mimetype strictly as entry #0
    buf = io.BytesIO()
    fixed_date = (2026, 1, 1, 0, 0, 0)

    def _write_entry(
        zf: zipfile.ZipFile,
        arcname: str,
        payload: bytes,
        compress_type: int = zipfile.ZIP_DEFLATED,
    ) -> None:
        info = zipfile.ZipInfo(arcname, date_time=fixed_date)
        info.compress_type = compress_type
        info.external_attr = 0o644 << 16
        zf.writestr(info, payload, compress_type=compress_type)

    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        # Entry #0 MUST be uncompressed mimetype
        _write_entry(zf, "mimetype", EPUB_MIMETYPE, compress_type=zipfile.ZIP_STORED)
        _write_entry(zf, "META-INF/container.xml", container_bytes)
        _write_entry(zf, "OEBPS/content.opf", opf_bytes)
        _write_entry(zf, "OEBPS/toc.ncx", toc_ncx_bytes)
        _write_entry(zf, "OEBPS/nav.xhtml", nav_xhtml_bytes)
        _write_entry(zf, f"OEBPS/{STYLESHEET_HREF}", css_bytes)

        for href, fbytes in font_payloads:
            _write_entry(zf, f"OEBPS/{href}", fbytes)

        for href, abytes in asset_payloads:
            # PNG/JPG are already compressed; ZIP_STORED avoids wasted CPU/RAM on ESP32 inflate
            ext = Path(href).suffix.lower()
            ctype = zipfile.ZIP_STORED if ext in (".png", ".jpg", ".jpeg", ".gif") else zipfile.ZIP_DEFLATED
            _write_entry(zf, f"OEBPS/{href}", abytes, compress_type=ctype)

        for ch in all_chapters:
            _write_entry(zf, f"OEBPS/{ch.href}", ch.xhtml_bytes)

    epub_bytes = buf.getvalue()
    toc_total, toc_depth = _compute_toc_stats(toc_nodes)
    max_ch_bytes = max((len(ch.xhtml_bytes) for ch in all_chapters), default=0)
    max_anchors = max((ch.anchor_count for ch in all_chapters), default=0)

    result = AssemblyResult(
        output_path=None,
        epub_bytes_size=len(epub_bytes),
        spine_count=len(spine_entries),
        chapter_count=sum(1 for ch in all_chapters if ch.is_step_chapter),
        toc_entry_count=toc_total,
        toc_max_depth=toc_depth,
        font_count=len(font_payloads),
        font_total_bytes=sum(len(b) for _, b in font_payloads),
        image_count=len(asset_payloads),
        image_total_bytes=sum(len(b) for _, b in asset_payloads),
        course_count=len(courses),
        topic_count=total_topics,
        lesson_count=total_lessons,
        step_count=total_steps,
        max_chapter_bytes=max_ch_bytes,
        max_anchors_found=max_anchors,
        warnings=warnings,
    )
    return epub_bytes, result


def assemble_epub(
    courses: list[CourseInput],
    config: BookConfig,
    output_path: Path,
    assets: Iterable[AssetFile] = (),
) -> AssemblyResult:
    """Assemble and write an EPUB file to ``output_path``."""
    epub_bytes, result = assemble_epub_bytes(courses, config, assets=assets)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(epub_bytes)
    result.output_path = output_path
    return result
