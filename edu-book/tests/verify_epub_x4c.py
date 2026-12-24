#!/usr/bin/env python3
"""CrossPoint Xteink X4C (480x800, 4-level E-Ink) EPUB Verifier & Visual Inspector.

Comprehensive QA suite auditing EPUB archives built for Xteink X4 Classic running
CrossPoint 2.1.0 firmware (ESP32-S3, 8 MB PSRAM, 480x800 4-level grayscale E-Ink):

  1. EPUB ZIP container & mimetype (entry #0, ZIP_STORED, exact bytes)
  2. Strict Expat XML validation (META-INF/container.xml, OPF, toc.ncx, nav.xhtml,
     and EVERY XHTML chapter) — matching CrossPoint's exact XML_ParserCreate() engine
  3. CrossPoint structural invariants (TocNcxParser navLabel-before-content order,
     TocNavParser <nav epub:type="toc">, manifest/spine integrity, anchor count <= 1024,
     CSS rule/font-face limits, DOM depth, table column limits)
  4. Zero raw unrendered LaTeX leaks outside <pre>/<code>
  5. Zero broken <img> src, stylesheet href, or internal <a href="#anchor"> links
  6. Zero missing glyphs across EVERY Unicode codepoint in EVERY XHTML/TOC/OPF file
     against the embedded TTF/OTF fonts (using fontTools when installed + exact
     pure-Python OpenType cmap parser fallback, with prose vs monospace context checks)
  7. Image & font budget checks (font < 4 MB, PSRAM budget, PNG/JPEG integrity,
     content image width <= 448 px, cover 480x800, CrossPoint PNG bit-depth, non-interlaced,
     PNG_MAX_BUFFERED_PIXELS=16416 row buffer check, no transparent-black alpha bugs)
  8. Content purity (zero practice problem / contest chrome leaks) & corpus completeness
  9. Code line width check (<pre> lines <= max_code_cols, no raw tabs)
 10. Optional CrossPoint Host C++ ChapterHtmlSlimParser verification (--cpp-check)
 11. 480x800 4-level grayscale E-Ink visual page renderer (--render-dir) using the
     EXACT embedded TTF fonts from the EPUB

Usage:
    python3 edu-book/tests/verify_epub_x4c.py path/to/book.epub
    python3 edu-book/tests/verify_epub_x4c.py path/to/book.epub \\
        --corpus edu-book/data/corpus.json \\
        --max-code-cols 52 \\
        --cpp-check \\
        --render-dir /path/to/screenshots \\
        --json /tmp/verify_report.json
"""

from __future__ import annotations

import argparse
import html
import io
import json
import os
import posixpath
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unicodedata
import urllib.parse
import zipfile
import zlib
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.parsers import expat

# Optional accelerators (graceful stdlib/CLI fallbacks if absent)
try:
    from fontTools.ttLib import TTFont as _FT_TTFont  # type: ignore

    HAS_FONTTOOLS = True
except ImportError:
    _FT_TTFont = None
    HAS_FONTTOOLS = False

try:
    from PIL import Image as _PIL_Image  # type: ignore

    HAS_PIL = True
except ImportError:
    _PIL_Image = None
    HAS_PIL = False


# ---------------------------------------------------------------------------
# CrossPoint X4C Firmware Constants (verified against firmware/ source)
# ---------------------------------------------------------------------------

X4C_SCREEN_WIDTH = 480
X4C_SCREEN_HEIGHT = 800
MAX_CONTENT_IMAGE_WIDTH = 448
MAX_ANCHORS_PER_CHAPTER = 1024
MAX_CSS_RULES = 1500
MAX_CSS_FONT_FACES = 32
MAX_CSS_FONT_FACE_HREF = 255
MAX_CSS_ANCESTORS = 16
MAX_GRID_TABLE_COLUMNS = 4
MAX_FONT_BYTES = 4 * 1024 * 1024  # BookFontSystem.cpp: MAX_FONT_BYTES = 4 MB
PSRAM_FONT_FAIL_BYTES = 4_500_000  # Hard ceiling inside 8 MB PSRAM with headroom
PSRAM_FONT_WARN_BYTES = 2_500_000  # Recommended comfortable total font budget
PNG_MAX_BUFFERED_PIXELS = 16416  # firmware/platformio.ini: -DPNG_MAX_BUFFERED_PIXELS=16416
DEFAULT_MAX_CODE_COLS = 52
GENERIC_FONT_FAMILIES = frozenset(
    {"serif", "sans-serif", "monospace", "cursive", "fantasy", "inherit", "initial", "unset", "system-ui"}
)

# Ignorable formatting/control codepoints when checking font glyph coverage
IGNORABLE_CODEPOINTS = frozenset(
    {
        0x0009,  # TAB
        0x000A,  # LF
        0x000D,  # CR
        0x00AD,  # SOFT HYPHEN
        0x200B,  # ZERO WIDTH SPACE
        0x200C,  # ZWNJ
        0x200D,  # ZWJ
        0x200E,  # LRM
        0x200F,  # RLM
        0x2028,  # LINE SEPARATOR
        0x2029,  # PARAGRAPH SEPARATOR
        0x2060,  # WORD JOINER
        0xFE0E,  # VARIATION SELECTOR-15
        0xFE0F,  # VARIATION SELECTOR-16
        0xFEFF,  # BOM / ZWNBSP
    }
)


# ---------------------------------------------------------------------------
# Raw LaTeX Leak & Content Purity Patterns
# ---------------------------------------------------------------------------

LATEX_LEAK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("triple_dollar", re.compile(r"\$\$\$")),
    ("double_dollar", re.compile(r"(?<!\$)\$\$(?!\$)")),
    ("tex_display_delim", re.compile(r"\\[\[\]]")),
    ("tex_inline_delim", re.compile(r"\\[\(\)]")),
    (
        "tex_command",
        re.compile(
            r"\\(?:"
            r"d?t?frac|sum|prod|sqrt|binom|choose|tbinom|dbinom|"
            r"le|ge|leq|geq|leqslant|geqslant|ne|neq|approx|equiv|sim|simeq|cong|"
            r"text|textbf|textit|textrm|mathrm|mathbf|mathit|mathcal|mathbb|mathtt|mathsf|operatorname|"
            r"begin|end|left|right|big|Big|bigg|Bigg|"
            r"overline|underline|widehat|hat|tilde|widetilde|vec|bar|dot|ddot|"
            r"cdot|cdots|ldots|dots|vdots|ddots|times|div|pm|mp|oplus|otimes|circ|bullet|"
            r"infty|lfloor|rfloor|lceil|rceil|langle|rangle|"
            r"alpha|beta|gamma|delta|epsilon|varepsilon|zeta|eta|theta|vartheta|iota|kappa|"
            r"lambda|mu|nu|xi|pi|varpi|rho|varrho|sigma|varsigma|tau|upsilon|phi|varphi|chi|psi|omega|"
            r"Gamma|Delta|Theta|Lambda|Xi|Pi|Sigma|Upsilon|Phi|Psi|Omega|"
            r"in|notin|ni|subset|subseteq|supset|supseteq|cup|cap|setminus|emptyset|varnothing|"
            r"forall|exists|nexists|neg|lnot|land|lor|wedge|vee|"
            r"to|gets|rightarrow|leftarrow|leftrightarrow|Rightarrow|Leftarrow|Leftrightarrow|iff|implies|mapsto|"
            r"bmod|pmod|mod|log|ln|lg|exp|min|max|inf|sup|lim|gcd|lcm|arg|deg|det|dim|sin|cos|tan|"
            r"quad|qquad|hspace|vspace|displaystyle|textstyle|scriptstyle|limits|nolimits|"
            r"stackrel|overset|underset|substack|phantom|color|textcolor|boxed"
            r")(?![A-Za-z])"
        ),
    ),
    ("tex_brace_sub_sup", re.compile(r"[A-Za-z0-9\)\]][_^]\{[^{}]{1,40}\}")),
]

# Practice problem / contest UI chrome patterns (checked outside <pre>/<code>)
PURITY_LEAK_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("time_limit_en", re.compile(r"time\s+limit\s+per\s+test", re.IGNORECASE)),
    ("memory_limit_en", re.compile(r"memory\s+limit\s+per\s+test", re.IGNORECASE)),
    ("time_limit_ru", re.compile(r"ограничение\s+по\s+времени\s+на\s+тест", re.IGNORECASE)),
    ("memory_limit_ru", re.compile(r"ограничение\s+по\s+памяти\s+на\s+тест", re.IGNORECASE)),
    ("std_io_en", re.compile(r"\bstandard\s+(?:input|output)\b", re.IGNORECASE)),
    ("std_io_ru", re.compile(r"\bстандартный\s+(?:ввод|вывод)\b", re.IGNORECASE)),
    ("standings_ru", re.compile(r"\bположение\s+участников\b", re.IGNORECASE)),
    ("my_submissions_ru", re.compile(r"\bмои\s+посылки\b", re.IGNORECASE)),
    ("submit_solution_ru", re.compile(r"\bотослать\s+решение\b", re.IGNORECASE)),
    ("virtual_part_ru", re.compile(r"\bвиртуальное\s+участие\b", re.IGNORECASE)),
    ("virtual_part_en", re.compile(r"\bvirtual\s+participation\b", re.IGNORECASE)),
    ("cf_footer", re.compile(r"Codeforces\s*\(c\)\s*Copyright", re.IGNORECASE)),
    ("server_time", re.compile(r"\bServer\s+time\s*:", re.IGNORECASE)),
    ("mobile_switch", re.compile(r"\bSwitch\s+to\s+(?:mobile|desktop)\b", re.IGNORECASE)),
    ("custom_invocation", re.compile(r"\b(?:Custom\s+Invocation|Запуск\s+кода)\b", re.IGNORECASE)),
]


# ---------------------------------------------------------------------------
# Finding & Audit Report Data Model
# ---------------------------------------------------------------------------


@dataclass
class Finding:
    severity: str  # "FAIL" | "WARN" | "INFO"
    category: str
    message: str
    location: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "category": self.category,
            "message": self.message,
            "location": self.location,
            "detail": self.detail,
        }


@dataclass
class AuditReport:
    epub_path: str
    findings: list[Finding] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)

    def add(self, severity: str, category: str, message: str, location: str = "", detail: str = "") -> None:
        self.findings.append(Finding(severity, category, message, location, detail))

    def fail(self, category: str, message: str, location: str = "", detail: str = "") -> None:
        self.add("FAIL", category, message, location, detail)

    def warn(self, category: str, message: str, location: str = "", detail: str = "") -> None:
        self.add("WARN", category, message, location, detail)

    def info(self, category: str, message: str, location: str = "", detail: str = "") -> None:
        self.add("INFO", category, message, location, detail)

    @property
    def fails(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "FAIL"]

    @property
    def warns(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "WARN"]

    @property
    def passed(self) -> bool:
        return len(self.fails) == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "epub_path": self.epub_path,
            "passed": self.passed,
            "fail_count": len(self.fails),
            "warn_count": len(self.warns),
            "metrics": self.metrics,
            "findings": [f.to_dict() for f in self.findings],
        }


# ---------------------------------------------------------------------------
# Helper: Path Normalization (matching CrossPoint FsHelpers::normalisePath)
# ---------------------------------------------------------------------------


def resolve_epub_path(base_file: str, href: str) -> tuple[str, str]:
    """Resolve a relative href from `base_file` inside the EPUB ZIP.

    Returns (normalized_zip_path, decoded_fragment).
    """
    raw = href.strip()
    if "#" in raw:
        path_part, frag = raw.split("#", 1)
    else:
        path_part, frag = raw, ""
    path_decoded = urllib.parse.unquote(path_part)
    frag_decoded = urllib.parse.unquote(frag)
    if not path_decoded:
        return base_file, frag_decoded
    base_dir = posixpath.dirname(base_file)
    joined = posixpath.join(base_dir, path_decoded) if base_dir else path_decoded
    norm = posixpath.normpath(joined).lstrip("/")
    return norm, frag_decoded


def is_external_href(href: str) -> bool:
    low = href.strip().lower()
    return low.startswith(("http://", "https://", "mailto:", "tel:", "ftp://", "javascript:"))


# ---------------------------------------------------------------------------
# Helper: Strict Expat XML Parser Wrapper
# ---------------------------------------------------------------------------


def parse_xml_expat_strict(data: bytes) -> tuple[bool, str]:
    """Validate XML strictly with xml.parsers.expat (same parser CrossPoint uses)."""
    parser = expat.ParserCreate()
    try:
        parser.Parse(data, True)
        return True, ""
    except expat.ExpatError as exc:
        return False, f"line {exc.lineno}, col {exc.offset}: {expat.ErrorString(exc.code)}"


# ---------------------------------------------------------------------------
# Helper: OpenType/TrueType Font cmap Extractor (fontTools + Pure-Python fallback)
# ---------------------------------------------------------------------------


def validate_font_header(data: bytes) -> tuple[bool, str]:
    if len(data) < 12:
        return False, f"too small ({len(data)} bytes)"
    magic = data[:4]
    if magic in (b"\x00\x01\x00\x00", b"true", b"typ1"):
        return True, "TTF"
    if magic == b"OTTO":
        return True, "OTF"
    if magic == b"ttcf":
        return True, "TTC"
    return False, f"unsupported font magic {magic!r}"


def _parse_ttf_cmap_pure_python(data: bytes) -> set[int]:
    """Exact pure-Python OpenType/TrueType Unicode cmap extractor (formats 0, 4, 6, 12, 13)."""
    if len(data) < 12:
        raise ValueError("Truncated sfnt header")
    sfnt_version, num_tables = struct.unpack_from(">4sH", data, 0)
    if sfnt_version == b"ttcf":
        # TrueType Collection: pick face 0
        _, _, num_fonts = struct.unpack_from(">4sII", data, 0)
        if num_fonts == 0:
            raise ValueError("Empty TTC")
        face_offset = struct.unpack_from(">I", data, 12)[0]
        sfnt_version, num_tables = struct.unpack_from(">4sH", data, face_offset)
        dir_offset = face_offset + 12
    else:
        dir_offset = 12

    cmap_offset = None
    cmap_length = 0
    for i in range(num_tables):
        rec_off = dir_offset + i * 16
        if rec_off + 16 > len(data):
            break
        tag, _checksum, offset, length = struct.unpack_from(">4sIII", data, rec_off)
        if tag == b"cmap":
            cmap_offset = offset
            cmap_length = length
            break

    if cmap_offset is None or cmap_offset + 4 > len(data):
        raise ValueError("Missing cmap table")

    _version, num_subtables = struct.unpack_from(">HH", data, cmap_offset)
    subtables: list[tuple[int, int, int, int]] = []  # (priority, platform, encoding, abs_offset)
    for i in range(num_subtables):
        rec = cmap_offset + 4 + i * 8
        if rec + 8 > len(data):
            break
        platform_id, encoding_id, rel_offset = struct.unpack_from(">HHI", data, rec)
        abs_off = cmap_offset + rel_offset
        if abs_off + 2 > len(data):
            continue
        fmt = struct.unpack_from(">H", data, abs_off)[0]
        # Prefer Unicode full repertoire (3,10) / (0,4) / (0,6), then Unicode BMP (3,1) / (0,3)
        priority = 99
        if (platform_id == 3 and encoding_id == 10) or (platform_id == 0 and encoding_id in (4, 6)):
            priority = 0 if fmt in (12, 13) else 2
        elif (platform_id == 3 and encoding_id == 1) or (platform_id == 0 and encoding_id in (0, 1, 2, 3)):
            priority = 1 if fmt == 4 else 3
        elif platform_id == 1 and encoding_id == 0:
            priority = 10
        subtables.append((priority, platform_id, encoding_id, abs_off))

    subtables.sort(key=lambda x: x[0])
    codepoints: set[int] = set()

    # Collect from best Unicode subtables (full + BMP union if both exist, preferring highest priority)
    for priority, _plat, _enc, abs_off in subtables:
        if priority >= 10 and codepoints:
            break
        fmt = struct.unpack_from(">H", data, abs_off)[0]
        if fmt == 12 or fmt == 13:
            if abs_off + 16 > len(data):
                continue
            _fmt, _res, _length, _lang, num_groups = struct.unpack_from(">HHIII", data, abs_off)
            pos = abs_off + 16
            for _ in range(num_groups):
                if pos + 12 > len(data):
                    break
                start_cp, end_cp, start_gid = struct.unpack_from(">III", data, pos)
                pos += 12
                if fmt == 12:
                    # Only include glyphs mapped to non-.notdef (gid != 0)
                    for cp in range(start_cp, min(end_cp, 0x10FFFF) + 1):
                        if start_gid + (cp - start_cp) != 0:
                            codepoints.add(cp)
                else:
                    if start_gid != 0:
                        for cp in range(start_cp, min(end_cp, 0x10FFFF) + 1):
                            codepoints.add(cp)
            if codepoints:
                return codepoints
        elif fmt == 4:
            if abs_off + 14 > len(data):
                continue
            _fmt, length, _lang, seg_count_x2 = struct.unpack_from(">HHHH", data, abs_off)
            seg_count = seg_count_x2 // 2
            end_codes_off = abs_off + 14
            start_codes_off = end_codes_off + seg_count_x2 + 2  # +2 reservedPad
            id_delta_off = start_codes_off + seg_count_x2
            id_range_off = id_delta_off + seg_count_x2
            for s in range(seg_count):
                end_cp = struct.unpack_from(">H", data, end_codes_off + 2 * s)[0]
                start_cp = struct.unpack_from(">H", data, start_codes_off + 2 * s)[0]
                if start_cp == 0xFFFF and end_cp == 0xFFFF:
                    break
                id_delta = struct.unpack_from(">h", data, id_delta_off + 2 * s)[0]
                range_off_pos = id_range_off + 2 * s
                id_range_offset = struct.unpack_from(">H", data, range_off_pos)[0]
                for cp in range(start_cp, end_cp + 1):
                    if id_range_offset == 0:
                        gid = (cp + id_delta) & 0xFFFF
                    else:
                        glyph_addr = range_off_pos + id_range_offset + 2 * (cp - start_cp)
                        if glyph_addr + 2 > len(data):
                            continue
                        raw_gid = struct.unpack_from(">H", data, glyph_addr)[0]
                        gid = ((raw_gid + id_delta) & 0xFFFF) if raw_gid != 0 else 0
                    if gid != 0:
                        codepoints.add(cp)
            if codepoints:
                return codepoints
        elif fmt == 6:
            if abs_off + 10 > len(data):
                continue
            _fmt, _len, _lang, first_code, entry_count = struct.unpack_from(">HHHHH", data, abs_off)
            pos = abs_off + 10
            for j in range(entry_count):
                if pos + 2 > len(data):
                    break
                gid = struct.unpack_from(">H", data, pos)[0]
                pos += 2
                if gid != 0:
                    codepoints.add(first_code + j)
            if codepoints:
                return codepoints
        elif fmt == 0:
            if abs_off + 262 > len(data):
                continue
            for cp in range(256):
                if data[abs_off + 6 + cp] != 0:
                    codepoints.add(cp)
            if codepoints:
                return codepoints

    return codepoints


def extract_font_codepoints(data: bytes) -> set[int]:
    """Extract all Unicode codepoints mapped to non-zero glyphs in a TTF/OTF binary."""
    if HAS_FONTTOOLS and _FT_TTFont is not None:
        with _FT_TTFont(io.BytesIO(data), lazy=True) as font:
            cmap = font.getBestCmap()
            if cmap:
                return set(cmap.keys())
    return _parse_ttf_cmap_pure_python(data)


# ---------------------------------------------------------------------------
# Helper: PNG / JPEG Integrity & CrossPoint Compatibility Inspector
# ---------------------------------------------------------------------------


@dataclass
class ImageInspection:
    fmt: str  # "PNG" | "JPEG" | "GIF" | "UNKNOWN"
    width: int = 0
    height: int = 0
    bit_depth: int = 8
    color_type: int = -1  # PNG color type: 0=G, 2=RGB, 3=PLTE, 4=GA, 6=RGBA
    interlace: int = 0
    has_alpha: bool = False
    has_trns: bool = False
    transparent_pixels: int = 0
    transparent_black_pixels: int = 0
    is_uniform: bool = False
    uniform_value: int | None = None
    error: str = ""


def _png_bytes_per_pixel(color_type: int) -> int:
    return {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color_type, 1)


def required_png_internal_buffer_bytes(width: int, color_type: int, bit_depth: int) -> int:
    """Exact mirror of PngToFramebufferConverter.cpp::requiredPngInternalBufferBytes."""
    if color_type in (0, 3) and bit_depth < 8:
        pitch = (width * bit_depth + 7) // 8
    else:
        pitch = width * _png_bytes_per_pixel(color_type)
    return ((pitch + 1) * 2) + 32


def is_crosspoint_supported_png_depth(color_type: int, bit_depth: int) -> bool:
    """Exact mirror of PngToFramebufferConverter.cpp::isSupportedBitDepth."""
    if bit_depth == 8:
        return True
    if bit_depth not in (1, 2, 4):
        return False
    return color_type in (0, 3)


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _unfilter_png_scanlines(raw: bytes, width: int, height: int, color_type: int, bit_depth: int) -> list[bytes]:
    """Reconstruct non-interlaced PNG scanlines for pixel inspection (pure Python)."""
    samples_per_pixel = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
    bits_per_pixel = samples_per_pixel * bit_depth
    row_bytes = (width * bits_per_pixel + 7) // 8
    bpp = max(1, (bits_per_pixel + 7) // 8)
    expected = height * (1 + row_bytes)
    if len(raw) < expected:
        raise ValueError(f"Decompressed IDAT too short: got {len(raw)}, expected {expected}")

    rows: list[bytes] = []
    prev = bytes(row_bytes)
    pos = 0
    for _y in range(height):
        ftype = raw[pos]
        pos += 1
        src = raw[pos : pos + row_bytes]
        pos += row_bytes
        out = bytearray(row_bytes)
        if ftype == 0:
            out[:] = src
        elif ftype == 1:  # Sub
            for i in range(row_bytes):
                left = out[i - bpp] if i >= bpp else 0
                out[i] = (src[i] + left) & 0xFF
        elif ftype == 2:  # Up
            for i in range(row_bytes):
                out[i] = (src[i] + prev[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(row_bytes):
                left = out[i - bpp] if i >= bpp else 0
                up = prev[i]
                out[i] = (src[i] + ((left + up) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(row_bytes):
                left = out[i - bpp] if i >= bpp else 0
                up = prev[i]
                up_left = prev[i - bpp] if i >= bpp else 0
                out[i] = (src[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"Invalid PNG filter type {ftype}")
        prev = bytes(out)
        rows.append(prev)
    return rows


def _inspect_png_pure(data: bytes) -> ImageInspection:
    info = ImageInspection(fmt="PNG")
    if len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n":
        info.error = "Invalid PNG signature"
        return info

    pos = 8
    idat_parts: list[bytes] = []
    plte: bytes = b""
    trns: bytes = b""
    seen_ihdr = False
    seen_iend = False

    while pos + 8 <= len(data):
        length, ctype = struct.unpack_from(">I4s", data, pos)
        pos += 8
        if pos + length + 4 > len(data):
            info.error = f"Truncated PNG chunk {ctype!r}"
            return info
        cdata = data[pos : pos + length]
        crc_expected = struct.unpack_from(">I", data, pos + length)[0]
        crc_actual = zlib.crc32(ctype + cdata) & 0xFFFFFFFF
        if crc_actual != crc_expected:
            info.error = f"CRC mismatch in chunk {ctype!r}"
            return info
        pos += length + 4

        if ctype == b"IHDR":
            if length != 13:
                info.error = f"Invalid IHDR length {length}"
                return info
            w, h, bd, ct, comp, filt, interlace = struct.unpack(">IIBBBBB", cdata)
            info.width = w
            info.height = h
            info.bit_depth = bd
            info.color_type = ct
            info.interlace = interlace
            info.has_alpha = ct in (4, 6)
            seen_ihdr = True
            if comp != 0 or filt != 0:
                info.error = f"Unsupported PNG compression/filter ({comp}/{filt})"
                return info
        elif ctype == b"PLTE":
            plte = cdata
        elif ctype == b"tRNS":
            trns = cdata
            info.has_trns = True
            info.has_alpha = True
        elif ctype == b"IDAT":
            idat_parts.append(cdata)
        elif ctype == b"IEND":
            seen_iend = True
            break

    if not seen_ihdr or not seen_iend or not idat_parts:
        info.error = "Missing IHDR, IDAT, or IEND chunk"
        return info

    if info.width <= 0 or info.height <= 0:
        info.error = f"Invalid dimensions {info.width}x{info.height}"
        return info

    try:
        raw = zlib.decompress(b"".join(idat_parts))
    except zlib.error as exc:
        info.error = f"Corrupt PNG zlib stream: {exc}"
        return info

    # Inspect pixels if non-interlaced and standard 8-bit/packed depth
    if info.interlace == 0 and info.bit_depth in (1, 2, 4, 8):
        try:
            rows = _unfilter_png_scanlines(raw, info.width, info.height, info.color_type, info.bit_depth)
        except ValueError as exc:
            info.error = str(exc)
            return info

        min_lum = 255
        max_lum = 0
        w = info.width
        ct = info.color_type
        bd = info.bit_depth

        for row in rows:
            if ct == 6 and bd == 8:  # RGBA
                for x in range(0, w * 4, 4):
                    r, g, b, a = row[x], row[x + 1], row[x + 2], row[x + 3]
                    lum = (77 * r + 150 * g + 29 * b) >> 8
                    if a < 255:
                        info.transparent_pixels += 1
                        if a < 128 and lum < 128:
                            info.transparent_black_pixels += 1
                    if lum < min_lum:
                        min_lum = lum
                    if lum > max_lum:
                        max_lum = lum
            elif ct == 4 and bd == 8:  # GA
                for x in range(0, w * 2, 2):
                    lum, a = row[x], row[x + 1]
                    if a < 255:
                        info.transparent_pixels += 1
                        if a < 128 and lum < 128:
                            info.transparent_black_pixels += 1
                    if lum < min_lum:
                        min_lum = lum
                    if lum > max_lum:
                        max_lum = lum
            elif ct == 2 and bd == 8:  # RGB
                trns_rgb = struct.unpack(">HHH", trns[:6]) if len(trns) >= 6 else None
                for x in range(0, w * 3, 3):
                    r, g, b = row[x], row[x + 1], row[x + 2]
                    lum = (77 * r + 150 * g + 29 * b) >> 8
                    if trns_rgb and (r, g, b) == trns_rgb:
                        info.transparent_pixels += 1
                        if lum < 128:
                            info.transparent_black_pixels += 1
                    if lum < min_lum:
                        min_lum = lum
                    if lum > max_lum:
                        max_lum = lum
            elif ct == 0:  # Grayscale
                trns_g = struct.unpack(">H", trns[:2])[0] if len(trns) >= 2 else None
                if bd == 8:
                    mn = min(row[:w])
                    mx = max(row[:w])
                    if mn < min_lum:
                        min_lum = mn
                    if mx > max_lum:
                        max_lum = mx
                    if trns_g is not None:
                        cnt = row[:w].count(trns_g & 0xFF)
                        info.transparent_pixels += cnt
                        if (trns_g & 0xFF) < 128:
                            info.transparent_black_pixels += cnt
                else:
                    max_s = (1 << bd) - 1
                    for px in range(w):
                        bit_off = px * bd
                        shift = 8 - bd - (bit_off & 7)
                        sample = (row[bit_off >> 3] >> shift) & max_s
                        lum = (sample * 255) // max_s
                        if lum < min_lum:
                            min_lum = lum
                        if lum > max_lum:
                            max_lum = lum
                        if trns_g is not None and sample == trns_g:
                            info.transparent_pixels += 1
                            if lum < 128:
                                info.transparent_black_pixels += 1
            elif ct == 3:  # Indexed PLTE
                max_s = (1 << bd) - 1
                n_pal = len(plte) // 3
                for px in range(w):
                    if bd == 8:
                        idx = row[px]
                    else:
                        bit_off = px * bd
                        shift = 8 - bd - (bit_off & 7)
                        idx = (row[bit_off >> 3] >> shift) & max_s
                    if idx < n_pal:
                        r, g, b = plte[3 * idx], plte[3 * idx + 1], plte[3 * idx + 2]
                        lum = (77 * r + 150 * g + 29 * b) >> 8
                    else:
                        lum = 0
                    a = trns[idx] if idx < len(trns) else 255
                    if a < 255:
                        info.transparent_pixels += 1
                        if a < 128 and lum < 128:
                            info.transparent_black_pixels += 1
                    if lum < min_lum:
                        min_lum = lum
                    if lum > max_lum:
                        max_lum = lum

        if min_lum == max_lum:
            info.is_uniform = True
            info.uniform_value = min_lum

    return info


def _inspect_jpeg_pure(data: bytes) -> ImageInspection:
    info = ImageInspection(fmt="JPEG")
    if len(data) < 4 or data[:2] != b"\xff\xd8":
        info.error = "Invalid JPEG SOI marker"
        return info
    pos = 2
    sof_found = False
    while pos + 2 <= len(data):
        if data[pos] != 0xFF:
            pos += 1
            continue
        while pos < len(data) and data[pos] == 0xFF:
            pos += 1
        if pos >= len(data):
            break
        marker = data[pos]
        pos += 1
        if marker == 0xD9:  # EOI
            break
        if marker == 0xDA:  # SOS
            break
        if marker in (0x01, 0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8):
            continue
        if pos + 2 > len(data):
            info.error = "Truncated JPEG segment length"
            return info
        seg_len = struct.unpack_from(">H", data, pos)[0]
        if seg_len < 2 or pos + seg_len > len(data):
            info.error = f"Invalid JPEG segment length {seg_len}"
            return info
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            if seg_len < 7:
                info.error = "Truncated JPEG SOF frame"
                return info
            info.bit_depth = data[pos + 2]
            info.height, info.width = struct.unpack_from(">HH", data, pos + 3)
            sof_found = True
            break
        pos += seg_len

    if not sof_found or info.width <= 0 or info.height <= 0:
        info.error = "Could not locate valid JPEG SOF dimensions"
    return info


def inspect_image_bytes(data: bytes, filename: str = "") -> ImageInspection:
    """Validate and inspect embedded image bytes (PNG/JPEG/GIF)."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        info = _inspect_png_pure(data)
        if not info.error and HAS_PIL and _PIL_Image is not None:
            try:
                with _PIL_Image.open(io.BytesIO(data)) as im:
                    im.load()
            except Exception as exc:
                info.error = f"Pillow decode error: {exc}"
        return info

    if data[:2] == b"\xff\xd8":
        info = _inspect_jpeg_pure(data)
        if not info.error and HAS_PIL and _PIL_Image is not None:
            try:
                with _PIL_Image.open(io.BytesIO(data)) as im:
                    im.load()
                    gray = im.convert("L")
                    lo, hi = gray.getextrema()
                    if lo == hi:
                        info.is_uniform = True
                        info.uniform_value = lo
            except Exception as exc:
                info.error = f"Pillow JPEG decode error: {exc}"
        return info

    if data[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack_from("<HH", data, 6)
        return ImageInspection(fmt="GIF", width=w, height=h)

    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ImageInspection(fmt="WEBP", error="WebP is unsupported by CrossPoint firmware")

    if data.lstrip().startswith((b"<svg", b"<?xml")):
        return ImageInspection(fmt="SVG", error="SVG is unsupported by CrossPoint firmware")

    return ImageInspection(fmt="UNKNOWN", error=f"Unrecognized image format for {filename}")


# ---------------------------------------------------------------------------
# Helper: CSS & @font-face Parser (matching CrossPoint CssParser.cpp)
# ---------------------------------------------------------------------------


@dataclass
class ParsedFontFace:
    family_raw: str
    family_norm: str
    bold: bool
    italic: bool
    src_raw: str
    resolved_path: str
    skipped_format: bool
    css_path: str


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)


def _unquote_css(val: str) -> str:
    v = val.strip()
    if len(v) >= 2 and v[0] in ("'", '"') and v[-1] == v[0]:
        return v[1:-1].strip()
    return v


def parse_css_for_crosspoint(css_text: str, css_zip_path: str) -> dict[str, Any]:
    """Extract @font-face rules, rule count, and font-family usages matching CssParser.cpp."""
    clean = _strip_css_comments(css_text)
    font_faces: list[ParsedFontFace] = []
    rule_count = 0
    font_family_usages: list[tuple[str, str, str]] = []  # (selector, first_family, raw_value)
    bg_color_usages: list[tuple[str, str]] = []  # (selector, raw_value)

    # Extract @font-face blocks
    ff_re = re.compile(r"@font-face\s*\{([^}]*)\}", re.IGNORECASE | re.DOTALL)
    for m in ff_re.finditer(clean):
        body = m.group(1)
        family_raw = ""
        bold = False
        italic = False
        src_val = ""
        for decl in body.split(";"):
            if ":" not in decl:
                continue
            k, v = decl.split(":", 1)
            k = k.strip().lower()
            v = v.strip()
            if k == "font-family":
                family_raw = _unquote_css(v)
            elif k == "font-weight":
                low = v.lower()
                if low in ("bold", "bolder") or (low.isdigit() and int(low) >= 600):
                    bold = True
            elif k == "font-style":
                if v.lower() != "normal":
                    italic = True
            elif k == "src":
                src_val = v

        resolved = ""
        skipped_all = True
        for um in re.finditer(r"url\(\s*([^)]+)\s*\)", src_val, re.IGNORECASE):
            url = _unquote_css(um.group(1))
            ext = posixpath.splitext(url.split("?")[0].split("#")[0])[1].lower().lstrip(".")
            if ext in ("woff", "woff2", "svg") or not url or url.lower().startswith("data:"):
                continue
            resolved, _ = resolve_epub_path(css_zip_path, url)
            skipped_all = False
            break

        font_faces.append(
            ParsedFontFace(
                family_raw=family_raw,
                family_norm=family_raw.lower(),
                bold=bold,
                italic=italic,
                src_raw=src_val,
                resolved_path=resolved,
                skipped_format=skipped_all,
                css_path=css_zip_path,
            )
        )

    # Remove @font-face and other @-rules to count normal CSS rules
    no_at = ff_re.sub("", clean)
    for m in re.finditer(r"([^{}@]+)\{([^{}]*)\}", no_at, re.DOTALL):
        selector_group = m.group(1).strip()
        decls = m.group(2)
        selectors = [s.strip() for s in selector_group.split(",") if s.strip()]
        rule_count += len(selectors)
        for decl in decls.split(";"):
            if ":" not in decl:
                continue
            k, v = decl.split(":", 1)
            if k.strip().lower() == "font-family":
                first = _unquote_css(v.split(",", 1)[0])
                for sel in selectors:
                    font_family_usages.append((sel, first, v.strip()))
            elif k.strip().lower() in ("background-color", "background"):
                for sel in selectors:
                    bg_color_usages.append((sel, v.strip()))

    return {
        "font_faces": font_faces,
        "rule_count": rule_count,
        "font_family_usages": font_family_usages,
        "bg_color_usages": bg_color_usages,
    }


def _parse_hex_luminance(val: str) -> int | None:
    """Return 0..255 grayscale luminance for #RGB or #RRGGBB CSS hex colors."""
    m = re.search(r"#([0-9a-fA-F]{3}|[0-9a-fA-F]{6})\b", val)
    if not m:
        return None
    h = m.group(1)
    if len(h) == 3:
        r, g, b = int(h[0] * 2, 16), int(h[1] * 2, 16), int(h[2] * 2, 16)
    else:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return (77 * r + 150 * g + 29 * b) >> 8


# ---------------------------------------------------------------------------
# Helper: XHTML Chapter Analyzer (Expat-driven, exact line tracking)
# ---------------------------------------------------------------------------


@dataclass
class ChapterAnalysis:
    zip_path: str
    expat_ok: bool = True
    expat_error: str = ""
    has_html: bool = False
    has_body: bool = False
    max_depth: int = 0
    anchor_ids: list[str] = field(default_factory=list)
    duplicate_ids: list[str] = field(default_factory=list)
    img_srcs: list[tuple[str, str, int]] = field(default_factory=list)  # (src, alt, lineno)
    a_hrefs: list[tuple[str, int]] = field(default_factory=list)
    css_hrefs: list[tuple[str, int]] = field(default_factory=list)
    max_table_cols: int = 0
    pre_blocks: list[tuple[int, str]] = field(default_factory=list)  # (start_line, text)
    latex_leaks: list[tuple[str, int, str]] = field(default_factory=list)  # (rule, lineno, snippet)
    purity_leaks: list[tuple[str, int, str]] = field(default_factory=list)
    # Codepoint usage by style context -> Counter[int]
    codepoints_by_context: dict[str, Counter[int]] = field(default_factory=lambda: defaultdict(Counter))
    codepoint_sample: dict[tuple[str, int], tuple[int, str]] = field(default_factory=dict)
    visible_text_len: int = 0
    visible_text_full: str = ""
    headings: list[tuple[str, str]] = field(default_factory=list)  # (tag, text)
    has_callout: bool = False
    has_table: bool = False
    has_formula_img: bool = False
    has_diagram_img: bool = False
    has_inline_math: bool = False
    has_cyrillic: bool = False
    nested_supsub_lines: list[int] = field(default_factory=list)
    pre_br_lines: list[int] = field(default_factory=list)
    unprotected_accents_glyphs: list[tuple[int, int, str]] = field(default_factory=list)  # (cp, lineno, snippet)
    cf_dom_residue: list[tuple[int, str]] = field(default_factory=list)  # (lineno, class_attr)


def _needs_accents_protection(cp: int) -> bool:
    """Codepoints absent from CrossPoint built-in NotoSans (require EduMath/EduMono in Accents mode)."""
    if 0x0370 <= cp <= 0x03FF:  # Greek & Coptic
        return True
    if 0x2308 <= cp <= 0x230B:  # Floor & Ceiling
        return True
    if 0x27E6 <= cp <= 0x27EB:  # Math double/angle brackets
        return True
    if 0x27F5 <= cp <= 0x27FF:  # Long arrows
        return True
    if 0x2A7D <= cp <= 0x2A7E:  # Slanted inequalities ⩽⩾
        return True
    if cp in (0x2102, 0x210D, 0x2115, 0x2119, 0x211A, 0x211D, 0x2124, 0x2113, 0x2135):  # ℂℍℕℙℚℝℤℓℵ
        return True
    return False


def analyze_xhtml_chapter(zip_path: str, data: bytes) -> ChapterAnalysis:
    """Parse one XHTML document strictly with Expat and extract all QA signals."""
    res = ChapterAnalysis(zip_path=zip_path)
    parser = expat.ParserCreate()

    tag_stack: list[str] = []
    seen_ids: set[str] = set()
    skip_depth = 0
    in_body = False
    in_pre_depth = 0
    in_code_depth = 0
    in_bold_depth = 0
    in_italic_depth = 0
    in_supsub_depth = 0
    in_accents_protected_depth = 0
    accents_protected_stack: list[bool] = []
    in_heading_tag: str | None = None
    heading_buf: list[str] = []
    pre_buf: list[str] = []
    pre_start_line = 0
    prose_chunks: list[tuple[int, str]] = []
    visible_chunks: list[str] = []

    # Table column counter stack
    table_row_cols: list[int] = []

    def _current_style_ctx() -> str:
        if in_pre_depth > 0 or in_code_depth > 0:
            return "mono"
        if in_bold_depth > 0 and in_italic_depth > 0:
            return "bold_italic"
        if in_bold_depth > 0:
            return "bold"
        if in_italic_depth > 0:
            return "italic"
        return "regular"

    def start_el(name: str, attrs: dict[str, str]) -> None:
        nonlocal skip_depth, in_body, in_pre_depth, in_code_depth
        nonlocal in_bold_depth, in_italic_depth, in_supsub_depth, in_accents_protected_depth
        nonlocal in_heading_tag, pre_start_line

        local = name.split(":")[-1].lower()
        tag_stack.append(local)
        if len(tag_stack) > res.max_depth:
            res.max_depth = len(tag_stack)

        lineno = parser.CurrentLineNumber

        if local == "html":
            res.has_html = True
        elif local == "body":
            res.has_body = True
            in_body = True

        if local in ("script", "style", "head", "title", "meta", "link"):
            if local == "link":
                rel = attrs.get("rel", "").lower()
                href = attrs.get("href", "")
                if "stylesheet" in rel and href:
                    res.css_hrefs.append((href, lineno))
            if local != "head":
                skip_depth += 1
            return

        if skip_depth > 0:
            return

        # Anchor IDs
        el_id = attrs.get("id")
        if el_id:
            res.anchor_ids.append(el_id)
            if el_id in seen_ids:
                res.duplicate_ids.append(el_id)
            seen_ids.add(el_id)

        cls = attrs.get("class", "").lower()
        cls_tokens = set(cls.split())
        if any(k in cls for k in ("_eduresource", "mathjax", "mjx-", "tex-font-style-", "tex-span", "ttypography")):
            if len(res.cf_dom_residue) < 20:
                res.cf_dom_residue.append((lineno, attrs.get("class", "")))
        if any(k in cls for k in ("callout", "spoiler", "proof", "theorem", "definition", "note")):
            res.has_callout = True
        if local == "blockquote":
            res.has_callout = True
        if any(k in cls for k in ("math", "formula", "tex")) or local in ("sup", "sub"):
            res.has_inline_math = True

        # Track Accents-mode protection (EduMath/EduMono elements per x4c_epub_spec.md §2.3)
        is_protected = (
            local in ("h1", "h2", "h3", "h4", "h5", "h6", "pre", "code", "kbd", "samp", "tt", "figcaption")
            or bool(cls_tokens & {"math", "sym", "math-var", "caption", "callout-title", "breadcrumb", "part-title", "topic-title", "part-kicker", "topic-kicker"})
        )
        accents_protected_stack.append(is_protected)
        if is_protected:
            in_accents_protected_depth += 1

        if local in ("sup", "sub"):
            if in_supsub_depth > 0:
                res.nested_supsub_lines.append(lineno)
            in_supsub_depth += 1

        if local == "br" and in_pre_depth > 0:
            res.pre_br_lines.append(lineno)

        if local == "img":
            src = attrs.get("src", "")
            alt = attrs.get("alt", "")
            res.img_srcs.append((src, alt, lineno))
            if any(k in src.lower() or k in cls for k in ("math", "formula", "eq_", "eq-")):
                res.has_formula_img = True
            elif "cover" not in src.lower():
                res.has_diagram_img = True
        elif local == "a":
            href = attrs.get("href", "")
            if href:
                res.a_hrefs.append((href, lineno))

        if local == "pre":
            if in_pre_depth == 0:
                pre_buf.clear()
                pre_start_line = lineno
            in_pre_depth += 1
        elif local == "code":
            in_code_depth += 1
        elif local in ("b", "strong", "h1", "h2", "h3", "h4", "h5", "h6", "th"):
            in_bold_depth += 1
            if local in ("h1", "h2", "h3", "h4", "h5", "h6"):
                in_heading_tag = local
                heading_buf.clear()
        elif local in ("i", "em", "var"):
            in_italic_depth += 1

        if local == "table":
            res.has_table = True
        elif local == "tr":
            table_row_cols.append(0)
        elif local in ("td", "th") and table_row_cols:
            colspan = 1
            try:
                colspan = max(1, int(attrs.get("colspan", "1")))
            except ValueError:
                colspan = 1
            table_row_cols[-1] += colspan
            if table_row_cols[-1] > res.max_table_cols:
                res.max_table_cols = table_row_cols[-1]

    def end_el(name: str) -> None:
        nonlocal skip_depth, in_body, in_pre_depth, in_code_depth
        nonlocal in_bold_depth, in_italic_depth, in_supsub_depth, in_accents_protected_depth, in_heading_tag

        local = name.split(":")[-1].lower()
        if tag_stack:
            tag_stack.pop()

        if local in ("script", "style", "title", "meta", "link"):
            if skip_depth > 0:
                skip_depth -= 1
            return

        if accents_protected_stack and accents_protected_stack.pop():
            in_accents_protected_depth = max(0, in_accents_protected_depth - 1)
        if local in ("sup", "sub"):
            in_supsub_depth = max(0, in_supsub_depth - 1)

        if local == "body":
            in_body = False
        elif local == "pre":
            in_pre_depth = max(0, in_pre_depth - 1)
            if in_pre_depth == 0:
                res.pre_blocks.append((pre_start_line, "".join(pre_buf)))
                pre_buf.clear()
        elif local == "code":
            in_code_depth = max(0, in_code_depth - 1)
        elif local in ("b", "strong", "h1", "h2", "h3", "h4", "h5", "h6", "th"):
            in_bold_depth = max(0, in_bold_depth - 1)
            if in_heading_tag == local:
                txt = " ".join("".join(heading_buf).split())
                if txt:
                    res.headings.append((local, txt))
                in_heading_tag = None
                heading_buf.clear()
        elif local in ("i", "em", "var"):
            in_italic_depth = max(0, in_italic_depth - 1)
        elif local == "tr" and table_row_cols:
            table_row_cols.pop()

    def char_data(text: str) -> None:
        if skip_depth > 0 or not in_body:
            return
        lineno = parser.CurrentLineNumber

        if in_pre_depth > 0:
            pre_buf.append(text)
        if in_heading_tag is not None:
            heading_buf.append(text)

        ctx = _current_style_ctx()
        for ch in text:
            cp = ord(ch)
            if cp < 0x20 or cp in IGNORABLE_CODEPOINTS:
                continue
            res.codepoints_by_context[ctx][cp] += 1
            if (ctx, cp) not in res.codepoint_sample:
                snippet = " ".join(text.split())[:80]
                res.codepoint_sample[(ctx, cp)] = (lineno, snippet)
            if 0x0400 <= cp <= 0x04FF:
                res.has_cyrillic = True
            if in_accents_protected_depth == 0 and _needs_accents_protection(cp):
                if len(res.unprotected_accents_glyphs) < 20:
                    res.unprotected_accents_glyphs.append((cp, lineno, " ".join(text.split())[:80]))

        stripped = text.strip()
        if stripped:
            res.visible_text_len += len(stripped)
            visible_chunks.append(text)
            if in_pre_depth == 0 and in_code_depth == 0:
                prose_chunks.append((lineno, text))

    parser.StartElementHandler = start_el
    parser.EndElementHandler = end_el
    parser.CharacterDataHandler = char_data

    try:
        parser.Parse(data, True)
    except expat.ExpatError as exc:
        res.expat_ok = False
        res.expat_error = f"line {exc.lineno}, col {exc.offset}: {expat.ErrorString(exc.code)}"
        return res

    res.visible_text_full = " ".join("".join(visible_chunks).split())

    # Coalesce adjacent prose chunks on nearby lines so patterns spanning inline tags
    # (or split by expat buffer boundaries) are still detected cleanly.
    merged_lines: dict[int, list[str]] = defaultdict(list)
    for ln, txt in prose_chunks:
        merged_lines[ln].append(txt)

    # Also build full prose string for cross-tag patterns like "time limit per test"
    full_prose = " ".join(t for _, t in prose_chunks)

    for ln, parts in sorted(merged_lines.items()):
        line_text = "".join(parts)
        for rule_name, rx in LATEX_LEAK_PATTERNS:
            for m in rx.finditer(line_text):
                start = max(0, m.start() - 25)
                end = min(len(line_text), m.end() + 25)
                snippet = " ".join(line_text[start:end].split())
                res.latex_leaks.append((rule_name, ln, f"{m.group(0)!r} in '...{snippet}...'"))

    for rule_name, rx in PURITY_LEAK_PATTERNS:
        m = rx.search(full_prose)
        if m:
            start = max(0, m.start() - 30)
            end = min(len(full_prose), m.end() + 30)
            snippet = " ".join(full_prose[start:end].split())
            # Find approximate line
            hit_ln = 0
            for ln, parts in sorted(merged_lines.items()):
                if m.group(0).lower() in "".join(parts).lower():
                    hit_ln = ln
                    break
            res.purity_leaks.append((rule_name, hit_ln, f"{m.group(0)!r} in '...{snippet}...'"))

    return res


# ---------------------------------------------------------------------------
# OPF / NCX / Nav CrossPoint Structural Parsers
# ---------------------------------------------------------------------------


def parse_container_xml(data: bytes) -> tuple[str | None, str]:
    """Mirror CrossPoint ContainerParser.cpp using strict Expat."""
    parser = expat.ParserCreate()
    state = "START"
    full_path: str | None = None

    def start(name: str, attrs: dict[str, str]) -> None:
        nonlocal state, full_path
        if state == "START" and name == "container":
            state = "IN_CONTAINER"
        elif state == "IN_CONTAINER" and name == "rootfiles":
            state = "IN_ROOTFILES"
        elif state == "IN_ROOTFILES" and name == "rootfile":
            if attrs.get("media-type") == "application/oebps-package+xml" and attrs.get("full-path"):
                full_path = attrs["full-path"]

    def end(name: str) -> None:
        nonlocal state
        if state == "IN_ROOTFILES" and name == "rootfiles":
            state = "IN_CONTAINER"
        elif state == "IN_CONTAINER" and name == "container":
            state = "START"

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    try:
        parser.Parse(data, True)
    except expat.ExpatError as exc:
        return None, f"line {exc.lineno}, col {exc.offset}: {expat.ErrorString(exc.code)}"
    return full_path, ""


def parse_opf(data: bytes, opf_path: str) -> tuple[dict[str, Any], str]:
    """Mirror CrossPoint ContentOpfParser.cpp using strict Expat."""
    parser = expat.ParserCreate()
    info: dict[str, Any] = {
        "title": "",
        "creator": "",
        "language": "",
        "identifier": "",
        "cover_meta_id": "",
        "cover_href": "",
        "manifest": {},  # id -> {href, resolved, media_type, properties}
        "manifest_dupes": [],
        "spine": [],  # list of idref
        "spine_toc": "",
        "ncx_path": "",
        "nav_path": "",
        "css_paths": [],
    }
    state = "START"
    text_target: str | None = None
    buf: list[str] = []

    def local(n: str) -> str:
        return n.split(":")[-1]

    def start(name: str, attrs: dict[str, str]) -> None:
        nonlocal state, text_target
        ln = local(name)
        if state == "START" and ln == "package":
            state = "IN_PACKAGE"
        elif state == "IN_PACKAGE" and ln == "metadata":
            state = "IN_METADATA"
        elif state == "IN_PACKAGE" and ln == "manifest":
            state = "IN_MANIFEST"
        elif state == "IN_PACKAGE" and ln == "spine":
            state = "IN_SPINE"
            info["spine_toc"] = attrs.get("toc", "")
        elif state == "IN_METADATA":
            if ln in ("title", "creator", "language", "identifier"):
                text_target = ln
                buf.clear()
            elif ln == "meta":
                if attrs.get("name", "").lower() == "cover" and attrs.get("content"):
                    info["cover_meta_id"] = attrs["content"]
        elif state == "IN_MANIFEST" and ln == "item":
            item_id = attrs.get("id", "")
            href = attrs.get("href", "")
            mtype = attrs.get("media-type", "")
            props = attrs.get("properties", "")
            resolved, _ = resolve_epub_path(opf_path, href)
            if item_id in info["manifest"]:
                info["manifest_dupes"].append(item_id)
            info["manifest"][item_id] = {
                "href": href,
                "resolved": resolved,
                "media_type": mtype,
                "properties": props,
            }
            if mtype == "application/x-dtbncx+xml" and not info["ncx_path"]:
                info["ncx_path"] = resolved
            if "nav" in props.split() and not info["nav_path"]:
                info["nav_path"] = resolved
            if "cover-image" in props.split() and mtype.lower().startswith("image/"):
                info["cover_href"] = resolved
            if item_id == info["cover_meta_id"] and mtype.lower().startswith("image/") and not info["cover_href"]:
                info["cover_href"] = resolved
            if mtype == "text/css":
                info["css_paths"].append(resolved)
        elif state == "IN_SPINE" and ln == "itemref":
            idref = attrs.get("idref", "")
            if idref:
                info["spine"].append(idref)

    def end(name: str) -> None:
        nonlocal state, text_target
        ln = local(name)
        if state == "IN_METADATA" and text_target == ln:
            val = " ".join("".join(buf).split())
            if val and not info[ln]:
                info[ln] = val
            text_target = None
            buf.clear()
        elif state == "IN_METADATA" and ln == "metadata":
            state = "IN_PACKAGE"
        elif state == "IN_MANIFEST" and ln == "manifest":
            state = "IN_PACKAGE"
        elif state == "IN_SPINE" and ln == "spine":
            state = "IN_PACKAGE"

    def cdata(s: str) -> None:
        if text_target is not None:
            buf.append(s)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = cdata
    try:
        parser.Parse(data, True)
    except expat.ExpatError as exc:
        return info, f"line {exc.lineno}, col {exc.offset}: {expat.ErrorString(exc.code)}"
    return info, ""


def parse_toc_ncx(data: bytes, ncx_path: str) -> tuple[dict[str, Any], str]:
    """Mirror CrossPoint TocNcxParser.cpp invariants using strict Expat."""
    parser = expat.ParserCreate()
    entries: list[dict[str, Any]] = []
    order_errors: list[str] = []
    max_depth = 0
    depth = 0
    # Track per-open-navPoint state to verify CrossPoint's navLabel -> content -> nested order
    np_stack: list[dict[str, Any]] = []
    in_text = False
    label_buf: list[str] = []

    def start(name: str, attrs: dict[str, str]) -> None:
        nonlocal depth, max_depth, in_text
        ln = name.split(":")[-1]
        if ln == "navPoint":
            if np_stack and not np_stack[-1]["saw_content"]:
                order_errors.append(
                    f"line {parser.CurrentLineNumber}: nested <navPoint> appeared before parent <content> "
                    f"(breaks CrossPoint TocNcxParser!)"
                )
            depth += 1
            max_depth = max(max_depth, depth)
            np_stack.append(
                {
                    "id": attrs.get("id", ""),
                    "depth": depth,
                    "label": "",
                    "src": "",
                    "saw_label": False,
                    "saw_content": False,
                    "line": parser.CurrentLineNumber,
                }
            )
        elif ln == "text" and np_stack:
            in_text = True
            label_buf.clear()
        elif ln == "content" and np_stack:
            top = np_stack[-1]
            if not top["saw_label"]:
                order_errors.append(
                    f"line {parser.CurrentLineNumber}: <content> appeared before <navLabel><text> "
                    f"(breaks CrossPoint TocNcxParser!)"
                )
            top["saw_content"] = True
            src = attrs.get("src", "")
            top["src"] = src
            resolved, frag = resolve_epub_path(ncx_path, src) if src else ("", "")
            entries.append(
                {
                    "label": top["label"],
                    "src": src,
                    "resolved": resolved,
                    "fragment": frag,
                    "depth": top["depth"],
                    "line": top["line"],
                }
            )

    def end(name: str) -> None:
        nonlocal depth, in_text
        ln = name.split(":")[-1]
        if ln == "text" and in_text:
            in_text = False
            if np_stack:
                np_stack[-1]["label"] = " ".join("".join(label_buf).split())
                np_stack[-1]["saw_label"] = True
            label_buf.clear()
        elif ln == "navPoint" and np_stack:
            top = np_stack.pop()
            if not top["saw_content"]:
                order_errors.append(f"line {top['line']}: <navPoint id={top['id']!r}> missing <content>")
            if not top["label"]:
                order_errors.append(f"line {top['line']}: <navPoint id={top['id']!r}> has empty <navLabel><text>")
            depth = max(0, depth - 1)

    def cdata(s: str) -> None:
        if in_text:
            label_buf.append(s)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = cdata
    try:
        parser.Parse(data, True)
    except expat.ExpatError as exc:
        return {"entries": entries, "order_errors": order_errors, "max_depth": max_depth}, (
            f"line {exc.lineno}, col {exc.offset}: {expat.ErrorString(exc.code)}"
        )
    return {"entries": entries, "order_errors": order_errors, "max_depth": max_depth}, ""


def parse_toc_nav(data: bytes, nav_path: str) -> tuple[dict[str, Any], str]:
    """Mirror CrossPoint TocNavParser.cpp invariants using strict Expat."""
    parser = expat.ParserCreate()
    found_nav_toc = False
    in_nav_toc = False
    ol_depth = 0
    max_depth = 0
    in_a = False
    a_href = ""
    a_line = 0
    a_buf: list[str] = []
    entries: list[dict[str, Any]] = []
    span_only_lis = 0
    li_has_a_stack: list[bool] = []

    def start(name: str, attrs: dict[str, str]) -> None:
        nonlocal found_nav_toc, in_nav_toc, ol_depth, max_depth, in_a, a_href, a_line
        ln = name.split(":")[-1].lower()
        if ln == "nav":
            t = attrs.get("epub:type", "") or attrs.get("type", "")
            if "toc" in t.split():
                found_nav_toc = True
                in_nav_toc = True
        elif in_nav_toc:
            if ln == "ol":
                ol_depth += 1
                max_depth = max(max_depth, ol_depth)
            elif ln == "li":
                li_has_a_stack.append(False)
            elif ln == "a":
                in_a = True
                a_href = attrs.get("href", "")
                a_line = parser.CurrentLineNumber
                a_buf.clear()
                if li_has_a_stack:
                    li_has_a_stack[-1] = True

    def end(name: str) -> None:
        nonlocal in_nav_toc, ol_depth, in_a, span_only_lis
        ln = name.split(":")[-1].lower()
        if ln == "nav" and in_nav_toc:
            in_nav_toc = False
        elif in_nav_toc:
            if ln == "a" and in_a:
                in_a = False
                label = " ".join("".join(a_buf).split())
                resolved, frag = resolve_epub_path(nav_path, a_href) if a_href else ("", "")
                entries.append(
                    {
                        "label": label,
                        "href": a_href,
                        "resolved": resolved,
                        "fragment": frag,
                        "depth": ol_depth,
                        "line": a_line,
                    }
                )
                a_buf.clear()
            elif ln == "li" and li_has_a_stack:
                if not li_has_a_stack.pop():
                    span_only_lis += 1
            elif ln == "ol":
                ol_depth = max(0, ol_depth - 1)

    def cdata(s: str) -> None:
        if in_a:
            a_buf.append(s)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = cdata
    try:
        parser.Parse(data, True)
    except expat.ExpatError as exc:
        return {
            "found_nav_toc": found_nav_toc,
            "entries": entries,
            "max_depth": max_depth,
            "span_only_lis": span_only_lis,
        }, f"line {exc.lineno}, col {exc.offset}: {expat.ErrorString(exc.code)}"
    return {
        "found_nav_toc": found_nav_toc,
        "entries": entries,
        "max_depth": max_depth,
        "span_only_lis": span_only_lis,
    }, ""


# ---------------------------------------------------------------------------
# CrossPoint Host C++ ChapterHtmlSlimParser Integration (Optional --cpp-check)
# ---------------------------------------------------------------------------

_CPP_HARNESS_SRC = r"""
#include <Epub.h>
#include <Epub/Page.h>
#include <Epub/parsers/ChapterHtmlSlimParser.h>
#include <Epub/css/CssParser.h>
#include <GfxRenderer.h>
#include <HalStorage.h>

#include <cstdio>
#include <cstring>
#include <filesystem>
#include <iostream>
#include <memory>
#include <string>
#include <vector>

namespace fs = std::filesystem;

int main(int argc, char** argv) {
  if (argc < 2) {
    std::fprintf(stderr, "Usage: %s <css_dir_or_empty> <xhtml_file>...\n", argv[0]);
    return 2;
  }
  std::string cssFile = argv[1];
  GfxRenderer renderer;
  CssParser cssParser{"/tmp"};
  if (!cssFile.empty() && cssFile != "-") {
    HalFile f;
    if (f.open(cssFile.c_str(), "rb")) {
      cssParser.loadFromStream(f, "");
      f.close();
    }
  }

  int failures = 0;
  for (int i = 2; i < argc; ++i) {
    std::string filepath = argv[i];
    size_t pageCount = 0;
    ChapterHtmlSlimParser parser{
        nullptr,
        filepath,
        renderer,
        0,
        1.0f,
        false,
        0,
        456,
        759,
        false,
        false,
        [&](std::unique_ptr<Page>, uint16_t, uint16_t, uint32_t) { ++pageCount; },
        true,
        "",
        "",
        0,
        {},
        nullptr,
        &cssParser,
    };
    const bool ok = parser.parseAndBuildPages();
    const size_t anchors = parser.getAnchors().size();
    if (!ok) {
      ++failures;
      std::printf("FAIL\t%s\tpages=%zu\tanchors=%zu\n", filepath.c_str(), pageCount, anchors);
    } else {
      std::printf("OK\t%s\tpages=%zu\tanchors=%zu\n", filepath.c_str(), pageCount, anchors);
    }
  }
  return failures == 0 ? 0 : 1;
}
"""


def _find_firmware_root() -> Path | None:
    here = Path(__file__).resolve()
    for parent in [here.parent, *here.parents]:
        cand = parent / "firmware"
        if (cand / "lib" / "Epub" / "Epub" / "parsers" / "ChapterHtmlSlimParser.cpp").is_file():
            return cand
    return None


def build_crosspoint_cpp_harness(firmware_root: Path) -> tuple[Path | None, str]:
    """Compile CrossPoint's real ChapterHtmlSlimParser into a standalone host CLI binary."""
    cache_dir = Path(tempfile.gettempdir()) / "x4c_crosspoint_cpp_harness"
    cache_dir.mkdir(parents=True, exist_ok=True)
    bin_path = cache_dir / "crosspoint_chapter_check"
    src_path = cache_dir / "main.cpp"

    if bin_path.is_file() and src_path.is_file() and src_path.read_text(encoding="utf-8") == _CPP_HARNESS_SRC:
        return bin_path, ""

    if not shutil.which("g++"):
        return None, "g++ not found on host"

    src_path.write_text(_CPP_HARNESS_SRC, encoding="utf-8")
    test_dir = firmware_root / "test" / "chapter_html_slim_parser"
    sources = [
        str(src_path),
        str(test_dir / "ParserLinkStubs.cpp"),
        str(firmware_root / "lib/Epub/Epub/Page.cpp"),
        str(firmware_root / "lib/Epub/Epub/blocks/TextBlock.cpp"),
        str(firmware_root / "lib/Epub/Epub/CjkBreaks.cpp"),
        str(firmware_root / "lib/MiniBidi/BidiUtils.cpp"),
        str(firmware_root / "lib/MiniBidi/minibidi.c"),
        str(firmware_root / "lib/Epub/Epub/parsers/AnchorTextOffset.cpp"),
        str(firmware_root / "lib/Epub/Epub/parsers/ChapterHtmlSlimParser.cpp"),
        str(firmware_root / "lib/Epub/Epub/css/CssParser.cpp"),
        str(firmware_root / "lib/Epub/Epub/ParsedText.cpp"),
        str(firmware_root / "lib/Epub/Epub/WordStore.cpp"),
        str(firmware_root / "lib/Epub/Epub/converters/ImageDimsProbe.cpp"),
        str(firmware_root / "lib/Epub/Epub/converters/ImageToFramebufferDecoder.cpp"),
        str(firmware_root / "lib/Utf8/Utf8.cpp"),
        str(firmware_root / "lib/Epub/Epub/hyphenation/HyphenationCommon.cpp"),
    ]
    includes = [
        test_dir / "stubs",
        firmware_root,
        firmware_root / "src",
        firmware_root / "lib",
        firmware_root / "lib/Fnv1a",
        firmware_root / "lib/Epub",
        firmware_root / "lib/Epub/Epub",
        firmware_root / "lib/Epub/Epub/parsers",
        firmware_root / "lib/Epub/Epub/css",
        firmware_root / "lib/AsciiText",
        firmware_root / "lib/EpdFont",
        firmware_root / "lib/Utf8",
        firmware_root / "lib/Memory",
        firmware_root / "lib/Serialization",
        firmware_root / "lib/MiniBidi",
        firmware_root / "lib/FsHelpers",
        firmware_root / "lib/XmlParserUtils",
    ]
    # Compile C and C++ translation units in parallel and cache .o files
    from concurrent.futures import ThreadPoolExecutor

    inc_flags: list[str] = []
    for inc in includes:
        inc_flags.extend(["-I", str(inc)])

    obj_paths: list[Path] = []
    compile_jobs: list[tuple[str, Path, list[str]]] = []
    for src in sources:
        src_p = Path(src)
        obj_p = cache_dir / f"{src_p.stem}.o"
        obj_paths.append(obj_p)
        if obj_p.is_file() and obj_p.stat().st_mtime >= src_p.stat().st_mtime:
            continue
        if src.endswith(".c"):
            cmd = ["gcc", "-O0", "-c", src, "-o", str(obj_p), *inc_flags]
        else:
            cmd = ["g++", "-std=c++20", "-O0", "-c", src, "-o", str(obj_p), *inc_flags]
        compile_jobs.append((src_p.name, obj_p, cmd))

    if compile_jobs:
        with ThreadPoolExecutor(max_workers=max(1, os.cpu_count() or 2)) as pool:
            futs = [(name, pool.submit(subprocess.run, cmd, capture_output=True, text=True)) for name, _, cmd in compile_jobs]
            for name, fut in futs:
                proc = fut.result()
                if proc.returncode != 0:
                    return None, f"compile failed ({name}): {proc.stderr[-800:]}"

    link_cmd = ["g++", "-std=c++20", *(str(p) for p in obj_paths), "-o", str(bin_path), "-lexpat"]
    proc = subprocess.run(link_cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        return None, f"C++ harness link failed: {proc.stderr[-1000:]}"
    return bin_path, ""


def run_crosspoint_cpp_check(
    zf: zipfile.ZipFile,
    chapter_paths: list[str],
    css_paths: list[str],
    report: AuditReport,
) -> None:
    fw_root = _find_firmware_root()
    if fw_root is None:
        report.warn("cpp_parser", "Could not locate firmware/ directory for CrossPoint C++ parser check")
        return

    bin_path, err = build_crosspoint_cpp_harness(fw_root)
    if bin_path is None:
        report.warn("cpp_parser", f"Skipped CrossPoint C++ parser check: {err}")
        return

    with tempfile.TemporaryDirectory(prefix="x4c_cpp_audit_") as tmpdir:
        tmp = Path(tmpdir)
        css_arg = "-"
        if css_paths:
            merged_css = "\n".join(zf.read(p).decode("utf-8", errors="replace") for p in css_paths if p in zf.namelist())
            css_file = tmp / "merged.css"
            css_file.write_text(merged_css, encoding="utf-8")
            css_arg = str(css_file)

        extracted: list[tuple[str, Path]] = []
        for idx, cp in enumerate(chapter_paths):
            out = tmp / f"ch_{idx:04d}.xhtml"
            out.write_bytes(zf.read(cp))
            extracted.append((cp, out))

        # Run in batches of 64 to keep command line bounded
        total_pages = 0
        failed_chapters = 0
        max_pages_ch = ("", 0)
        for start in range(0, len(extracted), 64):
            batch = extracted[start : start + 64]
            cmd = [str(bin_path), css_arg, *[str(p) for _, p in batch]]
            proc = subprocess.run(cmd, capture_output=True, text=True)
            by_file = {str(p): orig for orig, p in batch}
            for line in proc.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) < 4:
                    continue
                status, fpath, pages_s, anchors_s = parts[:4]
                orig = by_file.get(fpath, fpath)
                pages = int(pages_s.split("=")[1]) if "=" in pages_s else 0
                total_pages += pages
                if pages > max_pages_ch[1]:
                    max_pages_ch = (orig, pages)
                if status != "OK":
                    failed_chapters += 1
                    report.fail(
                        "cpp_parser",
                        f"CrossPoint C++ ChapterHtmlSlimParser failed to parse chapter ({pages_s}, {anchors_s})",
                        location=orig,
                    )
            if proc.returncode not in (0, 1):
                report.fail("cpp_parser", f"CrossPoint C++ harness crashed (exit {proc.returncode})", detail=proc.stderr[:400])

        report.metrics["cpp_parser"] = {
            "chapters_tested": len(extracted),
            "failed_chapters": failed_chapters,
            "estimated_total_pages_448x760": total_pages,
            "longest_chapter": max_pages_ch[0],
            "longest_chapter_pages": max_pages_ch[1],
        }
        if failed_chapters == 0:
            report.info(
                "cpp_parser",
                f"CrossPoint C++ ChapterHtmlSlimParser parsed all {len(extracted)} chapters cleanly "
                f"(~{total_pages} X4C pages total, max {max_pages_ch[1]}p in {max_pages_ch[0]})",
            )


# ---------------------------------------------------------------------------
# Corpus Completeness Audit
# ---------------------------------------------------------------------------


def _normalize_title_match(s: str) -> str:
    return re.sub(r"[\s\u00a0\W_]+", " ", s.lower()).strip()


def _extract_corpus_expectations(corpus_data: Any) -> dict[str, list[dict[str, str]]]:
    """Flexible adapter supporting nested courses->topics/modules->lessons->steps or flat lists."""
    courses: list[dict[str, str]] = []
    topics: list[dict[str, str]] = []
    steps: list[dict[str, str]] = []

    if isinstance(corpus_data, dict):
        raw_courses = corpus_data.get("courses", [])
        if isinstance(raw_courses, list):
            for c in raw_courses:
                if not isinstance(c, dict):
                    continue
                ctitle = str(c.get("title") or c.get("name") or "")
                cid = str(c.get("id") or c.get("course_id") or "")
                if ctitle:
                    courses.append({"id": cid, "title": ctitle})
                raw_topics = c.get("topics") or c.get("modules") or c.get("sections") or []
                for t in raw_topics:
                    if not isinstance(t, dict):
                        continue
                    ttitle = str(t.get("title") or t.get("name") or "")
                    tid = str(t.get("id") or t.get("topic_id") or "")
                    if ttitle:
                        topics.append({"id": tid, "title": ttitle, "course": ctitle})
                    raw_lessons = t.get("lessons") or []
                    if raw_lessons:
                        for les in raw_lessons:
                            if not isinstance(les, dict):
                                continue
                            ltitle = str(les.get("title") or les.get("name") or "")
                            raw_steps = les.get("steps") or les.get("theory_steps") or []
                            for st in raw_steps:
                                if not isinstance(st, dict):
                                    continue
                                stitle = str(st.get("title") or st.get("name") or ltitle)
                                sid = str(st.get("id") or st.get("step_id") or st.get("url") or "")
                                steps.append({"id": sid, "title": stitle, "lesson": ltitle, "topic": ttitle, "course": ctitle})
                    else:
                        raw_steps = t.get("steps") or t.get("theory_steps") or []
                        for st in raw_steps:
                            if not isinstance(st, dict):
                                continue
                            stitle = str(st.get("title") or st.get("name") or "")
                            sid = str(st.get("id") or st.get("step_id") or st.get("url") or "")
                            steps.append({"id": sid, "title": stitle, "lesson": "", "topic": ttitle, "course": ctitle})
        # Also support flat `steps` key if present and nested didn't populate
        if not steps and isinstance(corpus_data.get("steps"), list):
            for st in corpus_data["steps"]:
                if not isinstance(st, dict):
                    continue
                stitle = str(st.get("title") or st.get("step_title") or st.get("name") or "")
                ttitle = str(st.get("topic") or st.get("topic_title") or st.get("module") or "")
                ctitle = str(st.get("course") or st.get("course_title") or "")
                sid = str(st.get("id") or st.get("step_id") or st.get("url") or "")
                steps.append({"id": sid, "title": stitle, "lesson": str(st.get("lesson") or ""), "topic": ttitle, "course": ctitle})
                if ctitle and not any(c["title"] == ctitle for c in courses):
                    courses.append({"id": "", "title": ctitle})
                if ttitle and not any(t["title"] == ttitle for t in topics):
                    topics.append({"id": "", "title": ttitle, "course": ctitle})

    return {"courses": courses, "topics": topics, "steps": steps}


def audit_corpus_completeness(
    corpus_path: Path,
    chapters: dict[str, ChapterAnalysis],
    ncx_entries: list[dict[str, Any]],
    nav_entries: list[dict[str, Any]],
    report: AuditReport,
) -> None:
    if not corpus_path.is_file():
        report.fail("corpus", f"Corpus file not found: {corpus_path}")
        return
    try:
        corpus_data = json.loads(corpus_path.read_text(encoding="utf-8"))
    except Exception as exc:
        report.fail("corpus", f"Failed to parse corpus JSON {corpus_path}: {exc}")
        return

    exp = _extract_corpus_expectations(corpus_data)
    all_toc_norm = [_normalize_title_match(e["label"]) for e in ncx_entries + nav_entries]
    all_headings_norm = [
        _normalize_title_match(h)
        for ch in chapters.values()
        for _, h in ch.headings
    ]
    all_text_norm = "\n".join(_normalize_title_match(ch.visible_text_full) for ch in chapters.values())
    searchable_titles = all_toc_norm + all_headings_norm

    def _title_present(title: str) -> bool:
        nt = _normalize_title_match(title)
        if not nt:
            return True
        if any(nt in s or s in nt for s in searchable_titles if s):
            return True
        return nt in all_text_norm

    missing_courses = [c["title"] for c in exp["courses"] if not _title_present(c["title"])]
    missing_topics = [t["title"] for t in exp["topics"] if not _title_present(t["title"])]
    missing_steps = [
        f"{s.get('topic', '')} / {s.get('title', '')} ({s.get('id', '')})"
        for s in exp["steps"]
        if not _title_present(s["title"])
    ]

    report.metrics["corpus"] = {
        "expected_courses": len(exp["courses"]),
        "expected_topics": len(exp["topics"]),
        "expected_steps": len(exp["steps"]),
        "missing_courses": len(missing_courses),
        "missing_topics": len(missing_topics),
        "missing_steps": len(missing_steps),
    }

    for mc in missing_courses:
        report.fail("corpus", f"Course from corpus missing in EPUB: {mc!r}")
    for mt in missing_topics:
        report.fail("corpus", f"Topic from corpus missing in EPUB: {mt!r}")
    for ms in missing_steps[:25]:
        report.fail("corpus", f"Theory step from corpus missing in EPUB: {ms}")
    if len(missing_steps) > 25:
        report.fail("corpus", f"... and {len(missing_steps) - 25} more missing theory steps")

    if not missing_courses and not missing_topics and not missing_steps:
        report.info(
            "corpus",
            f"100% corpus coverage verified: {len(exp['courses'])} courses, "
            f"{len(exp['topics'])} topics, {len(exp['steps'])} theory steps present",
        )


# ---------------------------------------------------------------------------
# Main EPUB Audit Engine
# ---------------------------------------------------------------------------


def audit_epub(
    epub_path: Path,
    corpus_path: Path | None = None,
    max_code_cols: int = DEFAULT_MAX_CODE_COLS,
    cpp_check: bool = False,
) -> AuditReport:
    report = AuditReport(epub_path=str(epub_path))

    if not epub_path.is_file():
        report.fail("container", f"EPUB file does not exist: {epub_path}")
        return report

    epub_size = epub_path.stat().st_size
    report.metrics["epub_size_bytes"] = epub_size

    try:
        zf = zipfile.ZipFile(epub_path, "r")
    except zipfile.BadZipFile as exc:
        report.fail("container", f"Invalid ZIP archive: {exc}")
        return report

    with zf:
        infos = zf.infolist()
        if not infos:
            report.fail("container", "ZIP archive is empty")
            return report

        # 1. mimetype check (entry #0, ZIP_STORED, exact bytes)
        first = infos[0]
        if first.filename != "mimetype":
            report.fail("container", f"Entry #0 must be 'mimetype', found {first.filename!r}")
        if first.compress_type != zipfile.ZIP_STORED:
            report.fail("container", f"'mimetype' must be uncompressed (ZIP_STORED=0), found {first.compress_type}")
        if first.extra:
            report.warn("container", f"'mimetype' has non-empty ZIP extra field ({len(first.extra)} bytes)")
        if "mimetype" in zf.namelist():
            mt_bytes = zf.read("mimetype")
            if mt_bytes != b"application/epub+zip":
                report.fail("container", f"'mimetype' bytes must be exact b'application/epub+zip', got {mt_bytes!r}")
        else:
            report.fail("container", "Missing 'mimetype' entry")

        # Duplicate ZIP entries
        name_counts = Counter(i.filename for i in infos)
        for fname, cnt in name_counts.items():
            if cnt > 1:
                report.fail("container", f"Duplicate ZIP entry {fname!r} appears {cnt} times")

        zip_names = set(zf.namelist())
        report.metrics["zip_entries"] = len(infos)

        # 2. META-INF/container.xml
        if "META-INF/container.xml" not in zip_names:
            report.fail("container", "Missing META-INF/container.xml")
            return report

        opf_path, container_err = parse_container_xml(zf.read("META-INF/container.xml"))
        if container_err:
            report.fail("xml", f"Expat error in META-INF/container.xml: {container_err}", location="META-INF/container.xml")
            return report
        if not opf_path:
            report.fail("container", "META-INF/container.xml missing <rootfile media-type='application/oebps-package+xml'>")
            return report
        opf_path = posixpath.normpath(opf_path).lstrip("/")
        if opf_path not in zip_names:
            report.fail("container", f"OPF rootfile {opf_path!r} referenced in container.xml not found in ZIP")
            return report

        # 3. Parse OPF strictly with Expat
        opf, opf_err = parse_opf(zf.read(opf_path), opf_path)
        if opf_err:
            report.fail("xml", f"Expat error in {opf_path}: {opf_err}", location=opf_path)
            return report

        for meta_key in ("title", "creator", "language", "identifier"):
            if not opf[meta_key]:
                report.fail("opf", f"OPF metadata missing required dc:{meta_key}", location=opf_path)
        for dup in opf["manifest_dupes"]:
            report.fail("opf", f"Duplicate manifest item id={dup!r}", location=opf_path)

        manifest = opf["manifest"]
        manifest_paths: dict[str, dict[str, Any]] = {}
        for item_id, item in manifest.items():
            rpath = item["resolved"]
            if rpath not in zip_names:
                report.fail("opf", f"Manifest item id={item_id!r} href={item['href']!r} ({rpath}) missing from ZIP", location=opf_path)
            manifest_paths[rpath] = item

        if not opf["spine"]:
            report.fail("opf", "OPF <spine> has zero <itemref> entries", location=opf_path)
        spine_paths: list[str] = []
        for idref in opf["spine"]:
            if idref not in manifest:
                report.fail("opf", f"Spine <itemref idref={idref!r}> not found in <manifest>", location=opf_path)
            else:
                item = manifest[idref]
                if "xhtml" not in item["media_type"].lower() and "html" not in item["media_type"].lower():
                    report.warn("opf", f"Spine item {idref!r} has non-XHTML media-type {item['media_type']!r}", location=opf_path)
                spine_paths.append(item["resolved"])

        if not opf["cover_href"]:
            report.warn("opf", "No cover image declared via <meta name='cover'> or properties='cover-image'", location=opf_path)
        elif opf["cover_href"] not in zip_names:
            report.fail("opf", f"Declared cover image {opf['cover_href']!r} missing from ZIP", location=opf_path)

        report.metrics["metadata"] = {
            "title": opf["title"],
            "creator": opf["creator"],
            "language": opf["language"],
            "spine_count": len(spine_paths),
            "manifest_count": len(manifest),
        }

        # 4. Parse & validate toc.ncx (CrossPoint TocNcxParser)
        ncx_entries: list[dict[str, Any]] = []
        if not opf["ncx_path"]:
            report.fail("toc", "Missing NCX table of contents (application/x-dtbncx+xml) in manifest", location=opf_path)
        elif opf["ncx_path"] in zip_names:
            ncx_res, ncx_err = parse_toc_ncx(zf.read(opf["ncx_path"]), opf["ncx_path"])
            if ncx_err:
                report.fail("xml", f"Expat error in {opf['ncx_path']}: {ncx_err}", location=opf["ncx_path"])
            for oe in ncx_res["order_errors"]:
                report.fail("toc", oe, location=opf["ncx_path"])
            ncx_entries = ncx_res["entries"]
            if not ncx_entries:
                report.fail("toc", "toc.ncx contains zero valid <navPoint> entries", location=opf["ncx_path"])
            report.metrics["toc_ncx"] = {"entries": len(ncx_entries), "max_depth": ncx_res["max_depth"]}

        # 5. Parse & validate nav.xhtml (CrossPoint TocNavParser)
        nav_entries: list[dict[str, Any]] = []
        if not opf["nav_path"]:
            report.fail("toc", "Missing EPUB3 navigation document (properties='nav') in manifest", location=opf_path)
        elif opf["nav_path"] in zip_names:
            nav_res, nav_err = parse_toc_nav(zf.read(opf["nav_path"]), opf["nav_path"])
            if nav_err:
                report.fail("xml", f"Expat error in {opf['nav_path']}: {nav_err}", location=opf["nav_path"])
            if not nav_res["found_nav_toc"]:
                report.fail("toc", "nav.xhtml missing <nav epub:type='toc'> element", location=opf["nav_path"])
            if nav_res["span_only_lis"] > 0:
                report.warn(
                    "toc",
                    f"nav.xhtml has {nav_res['span_only_lis']} <li> items without <a> (CrossPoint TocNavParser skips non-link headings)",
                    location=opf["nav_path"],
                )
            nav_entries = nav_res["entries"]
            if not nav_entries:
                report.fail("toc", "nav.xhtml <nav epub:type='toc'> contains zero <a> entries", location=opf["nav_path"])
            report.metrics["toc_nav"] = {"entries": len(nav_entries), "max_depth": nav_res["max_depth"]}

        # 6. CSS & @font-face Audit
        all_css_paths = sorted(
            set(opf["css_paths"])
            | {n for n in zip_names if n.lower().endswith(".css")}
        )
        font_faces: list[ParsedFontFace] = []
        total_css_rules = 0
        declared_families: dict[str, dict[str, str]] = defaultdict(dict)  # family_norm -> {role: zip_path}
        css_mono_families: set[str] = set()
        css_body_families: set[str] = set()

        for css_p in all_css_paths:
            css_text = zf.read(css_p).decode("utf-8", errors="replace")
            parsed_css = parse_css_for_crosspoint(css_text, css_p)
            total_css_rules += parsed_css["rule_count"]
            for ff in parsed_css["font_faces"]:
                font_faces.append(ff)
                if not ff.family_raw:
                    report.fail("css", "@font-face missing font-family declaration", location=css_p)
                    continue
                if ff.skipped_format or not ff.resolved_path:
                    report.fail(
                        "css",
                        f"@font-face {ff.family_raw!r} has no CrossPoint-supported TTF/OTF url() (woff/woff2/svg/data are skipped!)",
                        location=css_p,
                        detail=ff.src_raw,
                    )
                    continue
                if len(ff.resolved_path) > MAX_CSS_FONT_FACE_HREF:
                    report.fail("css", f"@font-face src path exceeds CrossPoint {MAX_CSS_FONT_FACE_HREF}-byte cap", location=css_p)
                if ff.resolved_path not in zip_names:
                    report.fail("css", f"@font-face src {ff.resolved_path!r} not found in ZIP", location=css_p)
                elif ff.resolved_path not in manifest_paths:
                    report.warn("css", f"@font-face src {ff.resolved_path!r} exists in ZIP but is not listed in OPF manifest", location=css_p)
                role = (
                    "bold_italic"
                    if (ff.bold and ff.italic)
                    else "bold"
                    if ff.bold
                    else "italic"
                    if ff.italic
                    else "regular"
                )
                declared_families[ff.family_norm][role] = ff.resolved_path

            for sel, first_fam, raw_val in parsed_css["font_family_usages"]:
                low_sel = sel.lower()
                low_fam = first_fam.lower()
                if any(tok in low_sel for tok in ("pre", "code", "kbd", "samp", "tt", "mono")):
                    if low_fam and low_fam not in GENERIC_FONT_FAMILIES:
                        css_mono_families.add(low_fam)
                    elif low_fam in GENERIC_FONT_FAMILIES and declared_families:
                        report.fail(
                            "css",
                            f"Selector {sel!r} puts generic {first_fam!r} first in font-family ({raw_val!r}); "
                            f"CrossPoint CssParser::firstFontFamily() ignores generic keywords!",
                            location=css_p,
                        )
                elif any(tok in low_sel for tok in ("body", "html", "p", "div", "h1", "h2")):
                    if low_fam and low_fam not in GENERIC_FONT_FAMILIES:
                        css_body_families.add(low_fam)

            for sel, bg_val in parsed_css["bg_color_usages"]:
                lum = _parse_hex_luminance(bg_val)
                if lum is not None and 240 <= lum < 255:
                    report.warn(
                        "css",
                        f"Selector {sel!r} uses background {bg_val!r} (luminance={lum} >= 240): "
                        f"CrossPoint CssParser ONLY shades 128 <= lum < 240 (use #e8e8e8!)",
                        location=css_p,
                    )

        if total_css_rules > MAX_CSS_RULES:
            report.fail("css", f"Total CSS rules ({total_css_rules}) exceeds CrossPoint MAX_RULES ({MAX_CSS_RULES})")
        if len(font_faces) > MAX_CSS_FONT_FACES:
            report.fail("css", f"@font-face count ({len(font_faces)}) exceeds CrossPoint MAX_FONT_FACES ({MAX_CSS_FONT_FACES})")
        for fam, roles in declared_families.items():
            if "regular" not in roles:
                report.warn("css", f"@font-face family {fam!r} has no Regular face (BookFontSystem requires regular)")

        # Check all referenced families in CSS exist in @font-face
        for fam in css_body_families | css_mono_families:
            if fam not in declared_families:
                report.fail("css", f"CSS references font-family {fam!r} which has no matching @font-face rule")

        # 7. Font Budget & Codepoint Coverage Extraction
        font_files = sorted(
            n for n in zip_names if posixpath.splitext(n)[1].lower() in (".ttf", ".otf", ".ttc")
        )
        if not font_files:
            report.fail("fonts", "No embedded TTF/OTF fonts found in EPUB (required for Cyrillic + Greek + Math on X4C!)")

        font_cmaps: dict[str, set[int]] = {}
        font_sizes: dict[str, int] = {}
        total_font_bytes = 0
        for fp in font_files:
            fdata = zf.read(fp)
            fsize = len(fdata)
            font_sizes[fp] = fsize
            total_font_bytes += fsize
            ok_hdr, hdr_info = validate_font_header(fdata)
            if not ok_hdr:
                report.fail("fonts", f"Invalid font binary: {hdr_info}", location=fp)
                continue
            if fsize >= MAX_FONT_BYTES:
                report.fail(
                    "fonts",
                    f"Embedded font is {fsize:,} bytes (>= CrossPoint 4 MB MAX_FONT_BYTES limit; will be skipped!)",
                    location=fp,
                )
            try:
                cps = extract_font_codepoints(fdata)
                if not cps:
                    report.fail("fonts", "Embedded font cmap contains 0 Unicode codepoints", location=fp)
                font_cmaps[fp] = cps
            except Exception as exc:
                report.fail("fonts", f"Failed to parse font cmap: {exc}", location=fp)

        if total_font_bytes > PSRAM_FONT_FAIL_BYTES:
            report.fail(
                "fonts",
                f"Total embedded fonts ({total_font_bytes / (1024 * 1024):.2f} MB) exceeds safe X4C 8 MB PSRAM budget",
            )
        elif total_font_bytes > PSRAM_FONT_WARN_BYTES:
            report.warn(
                "fonts",
                f"Total embedded fonts ({total_font_bytes / (1024 * 1024):.2f} MB) is above recommended 2.5 MB PSRAM target",
            )

        report.metrics["fonts"] = {
            "count": len(font_files),
            "total_bytes": total_font_bytes,
            "total_mb": round(total_font_bytes / (1024 * 1024), 3),
            "files": {fp: {"bytes": font_sizes[fp], "glyphs": len(font_cmaps.get(fp, set()))} for fp in font_files},
            "cmap_backend": "fontTools" if HAS_FONTTOOLS else "pure_python_sfnt",
        }

        # Identify prose vs monospace font paths for context-aware glyph verification
        all_embedded_cps: set[int] = set().union(*font_cmaps.values()) if font_cmaps else set()
        mono_font_paths: set[str] = set()
        body_font_paths: dict[str, set[str]] = defaultdict(set)  # role -> font paths

        for fam, roles in declared_families.items():
            is_mono = fam in css_mono_families or any(k in fam for k in ("mono", "code", "courier", "consolas"))
            for role, path in roles.items():
                if is_mono:
                    mono_font_paths.add(path)
                else:
                    body_font_paths[role].add(path)

        # Fallback heuristic if @font-face didn't categorize cleanly
        if not mono_font_paths:
            for fp in font_files:
                if any(k in fp.lower() for k in ("mono", "code")):
                    mono_font_paths.add(fp)
        if not body_font_paths["regular"]:
            for fp in font_files:
                if fp not in mono_font_paths:
                    body_font_paths["regular"].add(fp)

        mono_cps = set().union(*(font_cmaps.get(p, set()) for p in mono_font_paths)) if mono_font_paths else all_embedded_cps
        body_regular_cps = (
            set().union(*(font_cmaps.get(p, set()) for p in body_font_paths["regular"]))
            if body_font_paths["regular"]
            else all_embedded_cps
        )
        role_cps: dict[str, set[int]] = {
            "regular": body_regular_cps,
            "bold": (
                set().union(*(font_cmaps.get(p, set()) for p in body_font_paths["bold"]))
                if body_font_paths["bold"]
                else body_regular_cps
            ),
            "italic": (
                set().union(*(font_cmaps.get(p, set()) for p in body_font_paths["italic"]))
                if body_font_paths["italic"]
                else body_regular_cps
            ),
            "bold_italic": (
                set().union(*(font_cmaps.get(p, set()) for p in body_font_paths["bold_italic"]))
                if body_font_paths["bold_italic"]
                else (
                    set().union(*(font_cmaps.get(p, set()) for p in body_font_paths["bold"]))
                    if body_font_paths["bold"]
                    else body_regular_cps
                )
            ),
            "mono": mono_cps,
        }

        # 8. Analyze EVERY XHTML document in the EPUB
        xhtml_paths = sorted(
            {
                p
                for p, item in manifest_paths.items()
                if "xhtml" in item["media_type"].lower() or "html" in item["media_type"].lower()
            }
            | {n for n in zip_names if n.lower().endswith((".xhtml", ".html", ".htm"))}
        )

        chapters: dict[str, ChapterAnalysis] = {}
        chapters_anchors: dict[str, set[str]] = {}
        total_latex_leaks = 0
        total_purity_leaks = 0
        total_code_blocks = 0
        code_overflows: list[tuple[str, int, int, str]] = []  # (path, lineno, col_len, line)
        raw_tab_blocks = 0
        max_anchors_seen = 0
        max_code_len_seen = 0
        total_visible_chars = 0

        # Global glyph usage across chapters + TOC + OPF
        global_cp_counts: dict[str, Counter[int]] = defaultdict(Counter)
        global_cp_sample: dict[tuple[str, int], tuple[str, int, str]] = {}

        for xp in xhtml_paths:
            if xp not in zip_names:
                continue
            ch = analyze_xhtml_chapter(xp, zf.read(xp))
            chapters[xp] = ch
            chapters_anchors[xp] = set(ch.anchor_ids)
            total_visible_chars += ch.visible_text_len

            if not ch.expat_ok:
                report.fail("xml", f"Expat XML parse error: {ch.expat_error}", location=xp)
                continue
            if not ch.has_html or not ch.has_body:
                report.fail("xml", "XHTML missing <html> or <body> root element", location=xp)

            # Anchor budget
            acnt = len(ch.anchor_ids)
            if acnt > max_anchors_seen:
                max_anchors_seen = acnt
            if acnt > MAX_ANCHORS_PER_CHAPTER:
                report.fail(
                    "structure",
                    f"Chapter has {acnt} id anchors (exceeds CrossPoint MAX_ANCHORS_PER_CHAPTER={MAX_ANCHORS_PER_CHAPTER})",
                    location=xp,
                )
            for dup_id in ch.duplicate_ids[:10]:
                report.fail("structure", f"Duplicate id={dup_id!r} inside same chapter", location=xp)

            if ch.max_depth > MAX_CSS_ANCESTORS:
                report.warn(
                    "structure",
                    f"DOM nesting depth {ch.max_depth} exceeds CrossPoint MAX_CSS_ANCESTORS={MAX_CSS_ANCESTORS}",
                    location=xp,
                )
            if ch.max_table_cols > MAX_GRID_TABLE_COLUMNS:
                report.warn(
                    "structure",
                    f"HTML <table> has {ch.max_table_cols} columns (> CrossPoint grid limit {MAX_GRID_TABLE_COLUMNS}; will stack)",
                    location=xp,
                )
            for ln in ch.nested_supsub_lines[:5]:
                report.warn(
                    "structure",
                    "Nested <sup>/<sub> detected (CrossPoint sup/sub are mutually exclusive and do not stack)",
                    location=f"{xp}:{ln}",
                )
            for ln in ch.pre_br_lines[:5]:
                report.fail(
                    "structure",
                    "<br/> inside <pre> (causes double blank lines alongside newlines in CrossPoint!)",
                    location=f"{xp}:{ln}",
                )
            for cp, ln, snip in ch.unprotected_accents_glyphs[:10]:
                report.warn(
                    "accents_fonts",
                    f"Glyph U+{cp:04X} {chr(cp)!r} in plain body outside .math/.sym (will fall back to built-in NotoSans in default Accents mode)",
                    location=f"{xp}:{ln}",
                    detail=snip,
                )
            for ln, raw_cls in ch.cf_dom_residue[:10]:
                report.warn(
                    "purity",
                    f"Uncleaned Codeforces DOM class residue: class={raw_cls!r}",
                    location=f"{xp}:{ln}",
                )

            # Stylesheet link checks
            for css_href, ln in ch.css_hrefs:
                resolved, _ = resolve_epub_path(xp, css_href)
                if resolved not in zip_names:
                    report.fail("links", f"Broken stylesheet href={css_href!r} -> {resolved!r}", location=f"{xp}:{ln}")

            # Image src checks
            for src, alt, ln in ch.img_srcs:
                if not src:
                    report.fail("links", "<img> tag has empty src attribute", location=f"{xp}:{ln}")
                    continue
                if is_external_href(src) or src.lower().startswith("data:"):
                    report.fail("links", f"<img> uses external/data URI src={src[:60]!r} (must be local offline asset!)", location=f"{xp}:{ln}")
                    continue
                resolved, _ = resolve_epub_path(xp, src)
                if resolved not in zip_names:
                    report.fail("links", f"Broken <img src={src!r}> -> {resolved!r} missing from ZIP", location=f"{xp}:{ln}")
                elif resolved not in manifest_paths:
                    report.fail("links", f"<img src={src!r}> ({resolved}) exists in ZIP but missing from OPF manifest", location=f"{xp}:{ln}")

            # LaTeX leaks
            for rule_name, ln, snippet in ch.latex_leaks:
                total_latex_leaks += 1
                if total_latex_leaks <= 40:
                    report.fail("latex", f"Raw unrendered LaTeX leak ({rule_name}): {snippet}", location=f"{xp}:{ln}")

            # Purity leaks
            for rule_name, ln, snippet in ch.purity_leaks:
                total_purity_leaks += 1
                if total_purity_leaks <= 30:
                    report.fail("purity", f"Practice/chrome leak ({rule_name}): {snippet}", location=f"{xp}:{ln}")

            # Code block width & raw tabs
            for start_ln, pre_text in ch.pre_blocks:
                total_code_blocks += 1
                if "\t" in pre_text:
                    raw_tab_blocks += 1
                    report.warn("code_width", "Raw TAB character in <pre> block (should be expanded to spaces)", location=f"{xp}:{start_ln}")
                for offset, raw_line in enumerate(pre_text.splitlines()):
                    expanded = raw_line.expandtabs(4).rstrip()
                    line_len = len(expanded)
                    if line_len > max_code_len_seen:
                        max_code_len_seen = line_len
                    if line_len > max_code_cols:
                        code_overflows.append((xp, start_ln + offset, line_len, expanded))

            # Merge glyph stats
            for ctx, counter in ch.codepoints_by_context.items():
                global_cp_counts[ctx].update(counter)
                for cp in counter:
                    if (ctx, cp) not in global_cp_sample:
                        ln, snip = ch.codepoint_sample[(ctx, cp)]
                        global_cp_sample[(ctx, cp)] = (xp, ln, snip)

        if total_latex_leaks > 40:
            report.fail("latex", f"... and {total_latex_leaks - 40} more raw LaTeX leaks")
        if total_purity_leaks > 30:
            report.fail("purity", f"... and {total_purity_leaks - 30} more content purity leaks")

        for xp, ln, col_len, line_txt in code_overflows[:30]:
            report.fail(
                "code_width",
                f"<pre> line width {col_len} chars exceeds X4C budget ({max_code_cols}): {line_txt!r}",
                location=f"{xp}:{ln}",
            )
        if len(code_overflows) > 30:
            report.fail("code_width", f"... and {len(code_overflows) - 30} more <pre> lines exceeding {max_code_cols} chars")

        # 9. Cross-chapter internal link & TOC target checks (now that all anchor IDs are collected)
        broken_links = 0
        for xp, ch in chapters.items():
            for href, ln in ch.a_hrefs:
                if is_external_href(href):
                    continue
                target_path, frag = resolve_epub_path(xp, href)
                if target_path not in zip_names:
                    broken_links += 1
                    if broken_links <= 30:
                        report.fail("links", f"Broken internal link href={href!r} -> {target_path!r} not in ZIP", location=f"{xp}:{ln}")
                elif frag and target_path in chapters_anchors and frag not in chapters_anchors[target_path]:
                    broken_links += 1
                    if broken_links <= 30:
                        report.fail(
                            "links",
                            f"Broken internal fragment href={href!r} -> #{frag} not found in {target_path}",
                            location=f"{xp}:{ln}",
                        )
        if broken_links > 30:
            report.fail("links", f"... and {broken_links - 30} more broken internal links")

        # Check NCX & Nav targets + collect their Unicode glyphs
        for source_name, entries in (("toc.ncx", ncx_entries), ("nav.xhtml", nav_entries)):
            for e in entries:
                for ch_c in e["label"]:
                    cp = ord(ch_c)
                    if cp >= 0x20 and cp not in IGNORABLE_CODEPOINTS:
                        global_cp_counts["regular"][cp] += 1
                        if ("regular", cp) not in global_cp_sample:
                            global_cp_sample[("regular", cp)] = (source_name, e["line"], e["label"][:80])
                rpath = e["resolved"]
                frag = e["fragment"]
                if not rpath or rpath not in zip_names:
                    report.fail("toc", f"{source_name} entry {e['label']!r} points to missing file {rpath!r}", location=f"{source_name}:{e['line']}")
                elif frag and rpath in chapters_anchors and frag not in chapters_anchors[rpath]:
                    report.fail(
                        "toc",
                        f"{source_name} entry {e['label']!r} points to missing anchor #{frag} in {rpath}",
                        location=f"{source_name}:{e['line']}",
                    )

        # Also check OPF title/creator codepoints
        for field_name in ("title", "creator"):
            val = opf[field_name]
            for ch_c in val:
                cp = ord(ch_c)
                if cp >= 0x20 and cp not in IGNORABLE_CODEPOINTS:
                    global_cp_counts["regular"][cp] += 1
                    if ("regular", cp) not in global_cp_sample:
                        global_cp_sample[("regular", cp)] = (opf_path, 0, val[:80])

        # 10. Zero Missing Glyphs Check (100% coverage per style role AND overall!)
        missing_glyph_records: list[dict[str, Any]] = []
        unique_cps_used: set[int] = set()
        for ctx, counter in global_cp_counts.items():
            target_cmap = role_cps.get(ctx, body_regular_cps)
            for cp, cnt in sorted(counter.items()):
                unique_cps_used.add(cp)
                if cp not in target_cmap:
                    ch_repr = chr(cp)
                    uname = unicodedata.name(ch_repr, "UNKNOWN")
                    in_any = cp in all_embedded_cps
                    loc_file, loc_ln, snip = global_cp_sample.get((ctx, cp), ("", 0, ""))
                    rec = {
                        "codepoint": f"U+{cp:04X}",
                        "char": ch_repr,
                        "name": uname,
                        "context": ctx,
                        "count": cnt,
                        "in_other_embedded_font": in_any,
                        "sample_location": f"{loc_file}:{loc_ln}",
                        "sample_text": snip,
                    }
                    missing_glyph_records.append(rec)
                    extra = " (present in another embedded font, missing from this style/family!)" if in_any else " (MISSING FROM ALL EMBEDDED FONTS!)"
                    report.fail(
                        "glyphs",
                        f"Missing glyph U+{cp:04X} {ch_repr!r} ({uname}) in {ctx} font, used {cnt}x{extra}",
                        location=f"{loc_file}:{loc_ln}",
                        detail=snip,
                    )

        report.metrics["glyphs"] = {
            "unique_codepoints_used": len(unique_cps_used),
            "missing_glyph_issues": len(missing_glyph_records),
            "missing_details": missing_glyph_records[:50],
        }

        # 11. Image Budget & CrossPoint Compatibility Audit
        image_exts = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}
        image_paths = sorted(
            {
                p
                for p, item in manifest_paths.items()
                if item["media_type"].lower().startswith("image/")
            }
            | {n for n in zip_names if posixpath.splitext(n)[1].lower() in image_exts}
        )
        cover_path = opf["cover_href"]
        total_image_bytes = 0
        max_content_img_w = 0
        png_count = 0
        jpeg_count = 0

        for ip in image_paths:
            if ip not in zip_names:
                continue
            idata = zf.read(ip)
            total_image_bytes += len(idata)
            is_cover = (ip == cover_path) or ("cover" in posixpath.basename(ip).lower() and not cover_path)
            insp = inspect_image_bytes(idata, ip)

            if insp.error:
                report.fail("images", f"Corrupt or unsupported image ({insp.fmt}): {insp.error}", location=ip)
                continue

            if insp.fmt == "PNG":
                png_count += 1
            elif insp.fmt == "JPEG":
                jpeg_count += 1
            elif insp.fmt == "GIF":
                report.warn("images", "Embedded GIF image (PNG grayscale recommended for crisp X4C E-Ink)", location=ip)
            else:
                report.fail("images", f"Unsupported image format {insp.fmt} for CrossPoint", location=ip)
                continue

            if is_cover:
                if insp.width > X4C_SCREEN_WIDTH or insp.height > X4C_SCREEN_HEIGHT:
                    report.fail(
                        "images",
                        f"Cover image {insp.width}x{insp.height} exceeds X4C 480x800 screen",
                        location=ip,
                    )
                elif (insp.width, insp.height) != (X4C_SCREEN_WIDTH, X4C_SCREEN_HEIGHT):
                    report.warn(
                        "images",
                        f"Cover image is {insp.width}x{insp.height} (expected exact 480x800 for X4C)",
                        location=ip,
                    )
            else:
                if insp.width > max_content_img_w:
                    max_content_img_w = insp.width
                if insp.width > MAX_CONTENT_IMAGE_WIDTH:
                    report.fail(
                        "images",
                        f"Content image width {insp.width}px exceeds X4C budget ({MAX_CONTENT_IMAGE_WIDTH}px); size={insp.width}x{insp.height}",
                        location=ip,
                    )
                if insp.height > 760:
                    report.warn(
                        "images",
                        f"Content image height {insp.height}px exceeds 760px X4C portrait viewport (will be scaled down)",
                        location=ip,
                    )

            if insp.fmt == "PNG":
                if insp.interlace != 0:
                    report.fail("images", f"PNG is interlaced (interlace={insp.interlace}); PNGdec requires non-interlaced PNG", location=ip)
                if not is_crosspoint_supported_png_depth(insp.color_type, insp.bit_depth):
                    report.fail(
                        "images",
                        f"PNG color_type={insp.color_type} bit_depth={insp.bit_depth} unsupported by CrossPoint PngToFramebufferConverter",
                        location=ip,
                    )
                req_buf = required_png_internal_buffer_bytes(insp.width, insp.color_type, insp.bit_depth)
                if req_buf > PNG_MAX_BUFFERED_PIXELS:
                    report.fail(
                        "images",
                        f"PNG scanline buffer {req_buf}B exceeds CrossPoint PNG_MAX_BUFFERED_PIXELS={PNG_MAX_BUFFERED_PIXELS}B",
                        location=ip,
                    )
                if insp.transparent_black_pixels > 0:
                    report.fail(
                        "images",
                        f"Transparent-black alpha bug: {insp.transparent_black_pixels} dark transparent pixels "
                        f"(color_type={insp.color_type}, tRNS={insp.has_trns}) — composite onto #FFFFFF!",
                        location=ip,
                    )
                elif insp.has_alpha and insp.transparent_pixels > 0:
                    report.fail(
                        "images",
                        f"PNG contains {insp.transparent_pixels} transparent pixels (color_type={insp.color_type}); "
                        f"flatten onto opaque #FFFFFF for fast/clean X4C E-Ink rendering",
                        location=ip,
                    )
                elif insp.has_alpha:
                    report.warn(
                        "images",
                        f"PNG has unnecessary alpha channel (color_type={insp.color_type}); opaque Grayscale 'L' enables fast X4C batching",
                        location=ip,
                    )

            if insp.is_uniform and insp.width >= 16 and insp.height >= 16:
                report.fail(
                    "images",
                    f"Image appears blank/solid (uniform luminance={insp.uniform_value}, {insp.width}x{insp.height})",
                    location=ip,
                )

        report.metrics["images"] = {
            "total_count": len(image_paths),
            "png_count": png_count,
            "jpeg_count": jpeg_count,
            "total_bytes": total_image_bytes,
            "total_mb": round(total_image_bytes / (1024 * 1024), 3),
            "max_content_width_px": max_content_img_w,
        }
        report.metrics["chapters"] = {
            "xhtml_count": len(chapters),
            "total_visible_chars": total_visible_chars,
            "max_anchors_in_chapter": max_anchors_seen,
            "code_blocks": total_code_blocks,
            "max_code_line_cols": max_code_len_seen,
            "code_line_overflows": len(code_overflows),
            "raw_tab_code_blocks": raw_tab_blocks,
            "latex_leaks": total_latex_leaks,
            "purity_leaks": total_purity_leaks,
        }

        # 12. Corpus completeness check
        if corpus_path is not None:
            audit_corpus_completeness(corpus_path, chapters, ncx_entries, nav_entries, report)

        # 13. Optional CrossPoint C++ ChapterHtmlSlimParser check
        if cpp_check:
            run_crosspoint_cpp_check(zf, spine_paths, all_css_paths, report)

    return report


# ---------------------------------------------------------------------------
# 480x800 4-Level Grayscale Visual Renderer (Exact Embedded TTF Fonts!)
# ---------------------------------------------------------------------------


def _find_chromium_binary() -> str | None:
    for cand in ("/usr/lib/chromium/chromium", shutil.which("chromium"), shutil.which("google-chrome")):
        if cand and Path(cand).is_file():
            return str(cand)
    return None


def _quantize_4level_grayscale(png_path: Path) -> None:
    """Quantize an RGB/Grayscale screenshot to authentic X4C 4-level E-Ink grayscale (0, 85, 170, 255)."""
    if HAS_PIL and _PIL_Image is not None:
        with _PIL_Image.open(png_path) as im:
            g = im.convert("L")
            # Map 0..255 -> nearest of {0, 85, 170, 255}
            lut = [min((0, 85, 170, 255), key=lambda lvl: abs(v - lvl)) for v in range(256)]
            q = g.point(lut)
            q.save(png_path, format="PNG", optimize=True)
        return

    magick = shutil.which("magick") or shutil.which("convert")
    if magick:
        tmp = png_path.with_suffix(".q4.png")
        cmd = [
            magick,
            str(png_path),
            "-colorspace",
            "Gray",
            "-dither",
            "None",
            "-posterize",
            "4",
            "PNG8:" + str(tmp),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode == 0 and tmp.is_file():
            tmp.replace(png_path)


def _check_screenshot_pixels(png_path: Path) -> dict[str, Any]:
    """Quick automated QA on rendered 480x800 E-Ink screenshot (dims, ink ratio, right-edge clipping)."""
    data = png_path.read_bytes()
    insp = _inspect_png_pure(data)
    stats: dict[str, Any] = {
        "width": insp.width,
        "height": insp.height,
        "error": insp.error,
        "non_white_pct": 0.0,
        "right_edge_ink_rows": 0,
    }
    if insp.error:
        return stats

    if HAS_PIL and _PIL_Image is not None:
        with _PIL_Image.open(png_path) as im:
            g = im.convert("L")
            w, h = g.size
            px = list(g.getdata())
            non_white = sum(1 for v in px if v < 245)
            stats["non_white_pct"] = round(100.0 * non_white / max(1, w * h), 2)
            # Check rightmost 3 pixel columns for unexpected clipping (ignore full-bleed cover)
            right_hits = 0
            for y in range(h):
                if any(px[y * w + x] < 180 for x in range(max(0, w - 3), w)):
                    right_hits += 1
            stats["right_edge_ink_rows"] = right_hits
        return stats

    # Fallback via ImageMagick identify/magick mean luminance
    magick = shutil.which("magick")
    if magick:
        proc = subprocess.run(
            [magick, str(png_path), "-format", "%[fx:100*(1-mean)]", "info:"],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            try:
                stats["non_white_pct"] = round(float(proc.stdout.strip()), 2)
            except ValueError:
                pass
    return stats


def _inject_x4c_viewport_wrapper(xhtml_text: str, is_cover: bool = False, scroll_selector: str | None = None) -> str:
    """Wrap an EPUB XHTML chapter for faithful 480x800 X4C rendering without altering embedded @font-face."""
    if is_cover:
        style_block = (
            "<style id='x4c-preview-frame'>"
            "html, body { margin: 0 !important; padding: 0 !important; width: 480px !important; "
            "height: 800px !important; overflow: hidden !important; background: #ffffff !important; }"
            "img, svg { max-width: 480px !important; max-height: 800px !important; display: block; margin: 0 auto; }"
            "</style>"
        )
    else:
        # CrossPoint default X4C viewport (x4c_epub_spec.md §1):
        # 480x800 physical screen, bezel+margin insets -> 456x759 content viewport,
        # default reader font 14pt @ 150 DPI = 29.17 px ppem (html font-size: 29px matches pixel-exact scale!)
        style_block = (
            "<style id='x4c-preview-frame'>"
            "html { width: 480px !important; font-size: 29px !important; background: #ffffff !important; }"
            "body { width: 480px !important; min-height: 800px !important; margin: 0 !important; "
            "padding: 14px 12px 27px 12px !important; box-sizing: border-box !important; "
            "background: #ffffff !important; color: #000000 !important; "
            "line-height: 1.32; overflow-wrap: break-word; }"
            "img { max-width: 456px !important; height: auto !important; }"
            "pre { max-width: 456px !important; box-sizing: border-box !important; overflow: visible !important; }"
            "table { max-width: 456px !important; border-collapse: collapse; }"
            "</style>"
        )

    scroll_script = ""
    if scroll_selector:
        scroll_script = (
            "<script>"
            "window.addEventListener('load', function() {"
            f"  var el = document.querySelector({json.dumps(scroll_selector)});"
            "  if (el) { el.scrollIntoView({block: 'start'}); window.scrollBy(0, -16); }"
            "});"
            "</script>"
        )

    # Convert to HTML5 so headless Chromium executes layout cleanly while keeping relative CSS/fonts/images
    out = re.sub(r"<\?xml[^?]*\?>", "", xhtml_text, count=1)
    if "</head>" in out:
        out = out.replace("</head>", style_block + scroll_script + "</head>", 1)
    else:
        out = style_block + scroll_script + out
    return out


def render_epub_samples(
    epub_path: Path,
    out_dir: Path,
    explicit_chapters: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Render key 480x800 4-level grayscale E-Ink sample screenshots using the EPUB's exact embedded fonts."""
    chromium = _find_chromium_binary()
    if not chromium:
        raise RuntimeError("Chromium binary not found; cannot render 480x800 HTML previews")

    out_dir.mkdir(parents=True, exist_ok=True)
    rendered: list[dict[str, Any]] = []

    with zipfile.ZipFile(epub_path, "r") as zf:
        opf_path, _ = parse_container_xml(zf.read("META-INF/container.xml"))
        if not opf_path:
            raise RuntimeError("Invalid EPUB container.xml")
        opf_path = posixpath.normpath(opf_path).lstrip("/")
        opf, _ = parse_opf(zf.read(opf_path), opf_path)
        manifest = opf["manifest"]
        spine_paths = [manifest[idref]["resolved"] for idref in opf["spine"] if idref in manifest]

        # Inspect chapters to pick the richest representative samples automatically
        analyses: dict[str, ChapterAnalysis] = {}
        for p in spine_paths:
            if p in zf.namelist():
                analyses[p] = analyze_xhtml_chapter(p, zf.read(p))

        targets: list[tuple[str, str, bool, str | None]] = []  # (slug, zip_path, is_cover, scroll_selector)
        if explicit_chapters:
            for idx, cp in enumerate(explicit_chapters):
                targets.append((f"sample_{idx:02d}_{Path(cp).stem}", cp, "cover" in cp.lower(), None))
        else:
            used_paths: set[str] = set()

            def _pick(slug: str, predicate, scroll_sel: str | None = None, is_cover: bool = False, allow_reuse: bool = False) -> None:
                cands = [p for p in spine_paths if p in analyses and predicate(p, analyses[p])]
                if not allow_reuse:
                    fresh = [p for p in cands if p not in used_paths]
                    if fresh:
                        cands = fresh
                if cands:
                    chosen = cands[0]
                    used_paths.add(chosen)
                    targets.append((slug, chosen, is_cover, scroll_sel))

            # 1. Cover
            _pick("01_cover", lambda p, a: "cover" in p.lower(), is_cover=True)
            # 2. TOC (nav.xhtml or toc chapter in spine)
            toc_spine = [p for p in spine_paths if any(k in p.lower() for k in ("toc", "nav", "contents"))]
            if toc_spine:
                targets.append(("02_toc", toc_spine[0], False, None))
                used_paths.add(toc_spine[0])
            elif opf["nav_path"] and opf["nav_path"] in zf.namelist():
                targets.append(("02_toc", opf["nav_path"], False, None))
                used_paths.add(opf["nav_path"])

            # 3. Russian Theory + Inline Math (prefer richest chapter with Cyrillic + sup/sub/math)
            math_cands = sorted(
                [p for p in spine_paths if p in analyses and analyses[p].has_cyrillic and analyses[p].has_inline_math and analyses[p].visible_text_len > 600],
                key=lambda p: analyses[p].visible_text_len,
                reverse=True,
            )
            if math_cands:
                targets.append(("03_russian_theory_inline_math", math_cands[0], False, None))
                used_paths.add(math_cands[0])

            # 4. Complex Display Formula PNG
            _pick("04_display_formula_png", lambda p, a: a.has_formula_img, scroll_sel="img", allow_reuse=True)
            # 5. C++ Code Block
            _pick("05_cpp_code_block", lambda p, a: len(a.pre_blocks) > 0, scroll_sel="pre", allow_reuse=True)
            # 6. Proof / Spoiler Callout
            _pick("06_proof_callout", lambda p, a: a.has_callout, scroll_sel=".callout, .spoiler, blockquote", allow_reuse=True)
            # 7. Diagram or Table
            _pick("07_diagram_or_table", lambda p, a: a.has_diagram_img or a.has_table, scroll_sel="table, figure, img", allow_reuse=True)

        with tempfile.TemporaryDirectory(prefix="x4c_render_") as tmpdir:
            tmp = Path(tmpdir)
            epub_dir = tmp / "epub"
            fake_home = tmp / "home"
            fake_home.mkdir(parents=True, exist_ok=True)
            zf.extractall(epub_dir)

            env = os.environ.copy()
            env["HOME"] = str(fake_home)
            env["XDG_CONFIG_HOME"] = str(fake_home / ".config")
            env["XDG_CACHE_HOME"] = str(fake_home / ".cache")
            env["DBUS_SESSION_BUS_ADDRESS"] = ""

            for slug, zip_p, is_cover, scroll_sel in targets:
                src_file = epub_dir / zip_p
                if not src_file.is_file():
                    continue
                # If cover is just an image rather than XHTML, synthesize cover HTML
                raw_xhtml = src_file.read_text(encoding="utf-8", errors="replace")
                wrapped = _inject_x4c_viewport_wrapper(raw_xhtml, is_cover=is_cover, scroll_selector=scroll_sel)
                preview_html = src_file.with_name(f"__x4c_preview_{slug}.html")
                preview_html.write_text(wrapped, encoding="utf-8")

                out_png = out_dir / f"{slug}.png"
                cmd = [
                    chromium,
                    "--headless",
                    "--no-sandbox",
                    "--disable-gpu",
                    "--disable-dev-shm-usage",
                    "--disable-crash-reporter",
                    "--hide-scrollbars",
                    "--virtual-time-budget=3000",
                    f"--window-size={X4C_SCREEN_WIDTH},{X4C_SCREEN_HEIGHT}",
                    "--force-device-scale-factor=1",
                    f"--screenshot={out_png}",
                    preview_html.as_uri(),
                ]
                proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=45)
                if proc.returncode != 0 or not out_png.is_file():
                    rendered.append(
                        {
                            "slug": slug,
                            "source_chapter": zip_p,
                            "output_png": str(out_png),
                            "ok": False,
                            "error": proc.stderr[-400:],
                        }
                    )
                    continue

                _quantize_4level_grayscale(out_png)
                px_stats = _check_screenshot_pixels(out_png)
                rendered.append(
                    {
                        "slug": slug,
                        "source_chapter": zip_p,
                        "output_png": str(out_png),
                        "ok": True,
                        "pixels": px_stats,
                    }
                )

    return rendered


# ---------------------------------------------------------------------------
# CLI Reporting & Entrypoint
# ---------------------------------------------------------------------------


def format_report_text(report: AuditReport) -> str:
    lines: list[str] = []
    status = "PASS" if report.passed else "FAIL"
    lines.append("=" * 76)
    lines.append(f"X4C EPUB VERIFICATION REPORT: {status}")
    lines.append(f"EPUB: {report.epub_path}")
    lines.append(f"FAILs: {len(report.fails)} | WARNs: {len(report.warns)}")
    lines.append("=" * 76)

    meta = report.metrics.get("metadata", {})
    if meta:
        lines.append(
            f"Book: {meta.get('title')!r} | Author: {meta.get('creator')!r} | "
            f"Lang: {meta.get('language')!r} | Spine: {meta.get('spine_count')} | "
            f"Size: {report.metrics.get('epub_size_bytes', 0) / (1024 * 1024):.2f} MB"
        )
    ch = report.metrics.get("chapters", {})
    if ch:
        lines.append(
            f"Chapters: {ch.get('xhtml_count')} | Visible chars: {ch.get('total_visible_chars'):,} | "
            f"Max anchors: {ch.get('max_anchors_in_chapter')}/{MAX_ANCHORS_PER_CHAPTER} | "
            f"Code blocks: {ch.get('code_blocks')} (max line {ch.get('max_code_line_cols')} cols)"
        )
    fnt = report.metrics.get("fonts", {})
    if fnt:
        lines.append(
            f"Fonts: {fnt.get('count')} files, {fnt.get('total_mb')} MB total "
            f"(cmap backend: {fnt.get('cmap_backend')})"
        )
    gl = report.metrics.get("glyphs", {})
    if gl:
        lines.append(
            f"Glyphs: {gl.get('unique_codepoints_used')} unique Unicode codepoints checked, "
            f"{gl.get('missing_glyph_issues')} missing"
        )
    im = report.metrics.get("images", {})
    if im:
        lines.append(
            f"Images: {im.get('total_count')} ({im.get('png_count')} PNG, {im.get('jpeg_count')} JPEG), "
            f"{im.get('total_mb')} MB, max content width: {im.get('max_content_width_px')}px"
        )
    if "corpus" in report.metrics:
        co = report.metrics["corpus"]
        lines.append(
            f"Corpus: {co['expected_courses']} courses ({co['missing_courses']} missing), "
            f"{co['expected_topics']} topics ({co['missing_topics']} missing), "
            f"{co['expected_steps']} steps ({co['missing_steps']} missing)"
        )
    if "cpp_parser" in report.metrics:
        cp = report.metrics["cpp_parser"]
        lines.append(
            f"CrossPoint C++ Parser: {cp['chapters_tested']} chapters tested, "
            f"{cp['failed_chapters']} failed, ~{cp['estimated_total_pages_448x760']} X4C pages"
        )

    if report.fails:
        lines.append("\n--- FAILURES ---")
        for f in report.fails:
            loc = f" [{f.location}]" if f.location else ""
            lines.append(f"  [FAIL][{f.category}]{loc} {f.message}")
            if f.detail:
                lines.append(f"        detail: {f.detail}")

    if report.warns:
        lines.append("\n--- WARNINGS ---")
        for w in report.warns:
            loc = f" [{w.location}]" if w.location else ""
            lines.append(f"  [WARN][{w.category}]{loc} {w.message}")

    infos = [f for f in report.findings if f.severity == "INFO"]
    if infos:
        lines.append("\n--- NOTES ---")
        for i in infos:
            lines.append(f"  [INFO][{i.category}] {i.message}")

    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify Codeforces EDU EPUB for Xteink X4C / CrossPoint 2.1.0")
    ap.add_argument("epub", type=Path, help="Path to .epub archive to audit")
    ap.add_argument("--corpus", type=Path, default=None, help="Optional corpus.json path for 100%% completeness audit")
    ap.add_argument("--max-code-cols", type=int, default=DEFAULT_MAX_CODE_COLS, help="Max safe <pre> line width in chars")
    ap.add_argument("--cpp-check", action="store_true", help="Run CrossPoint host C++ ChapterHtmlSlimParser on all spine chapters")
    ap.add_argument("--render-dir", type=Path, default=None, help="Directory to save 480x800 4-level grayscale sample renders")
    ap.add_argument("--chapters", nargs="*", default=None, help="Specific ZIP paths inside EPUB to render with --render-dir")
    ap.add_argument("--json", type=Path, default=None, help="Write full machine-readable JSON audit report here")
    args = ap.parse_args(argv)

    report = audit_epub(
        epub_path=args.epub,
        corpus_path=args.corpus,
        max_code_cols=args.max_code_cols,
        cpp_check=args.cpp_check,
    )

    if args.render_dir is not None:
        try:
            renders = render_epub_samples(args.epub, args.render_dir, explicit_chapters=args.chapters)
            report.metrics["visual_renders"] = renders
            for r in renders:
                if not r["ok"]:
                    report.fail("visual", f"Failed to render 480x800 preview for {r['slug']}", location=r["source_chapter"], detail=r.get("error", ""))
                else:
                    px = r["pixels"]
                    if (px["width"], px["height"]) != (X4C_SCREEN_WIDTH, X4C_SCREEN_HEIGHT):
                        report.fail("visual", f"Rendered preview {r['slug']} has size {px['width']}x{px['height']}, expected 480x800")
                    if px["non_white_pct"] < 0.2:
                        report.fail("visual", f"Rendered preview {r['slug']} looks blank ({px['non_white_pct']}% ink)", location=r["source_chapter"])
        except Exception as exc:
            report.fail("visual", f"Visual render pipeline error: {exc}")

    print(format_report_text(report))

    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")

    return 0 if report.passed else 1


if __name__ == "__main__":
    sys.exit(main())
