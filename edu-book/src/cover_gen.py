#!/usr/bin/env python3
"""Crisp 480x800 4-level grayscale E-Ink cover generator for Xteink X4 Classic.

Designed for CrossPoint 2.1.0 on Xteink X4C (480x800 portrait, 4-level grayscale
E-Ink, opaque mode="L" PNG with no alpha channel, quantized strictly to
{0, 85, 170, 255} so PngToBmpConverter and CoverToBmpConverter produce zero
dither noise on flat areas and remain legible down to 136x226 Lyra thumbnails).

Uses the bundled EduSerif and EduMono TrueType fonts from edu-book/assets/fonts/
for full Russian + English + Greek + mathematical typography with zero external
font dependencies.
"""

from __future__ import annotations

import argparse
import hashlib
import math
import shutil
import struct
import subprocess
from pathlib import Path
from typing import Any, Iterable

try:
    from PIL import Image, ImageDraw, ImageFont

    HAS_PIL = True
except ImportError:  # pragma: no cover - exercised when Pillow is absent
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]
    HAS_PIL = False

COVER_WIDTH = 480
COVER_HEIGHT = 800

# Xteink X4C 4-level grayscale palette (exact values)
BLACK = 0
DARK_GRAY = 85
LIGHT_GRAY = 170
WHITE = 255

DEFAULT_FONTS_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"


def _resolve_fonts_dir(fonts_dir: str | Path | None = None) -> Path:
    if fonts_dir is not None:
        return Path(fonts_dir)
    return DEFAULT_FONTS_DIR


def _load_font(fonts_dir: Path, filename: str, size: int) -> Any:
    font_path = fonts_dir / filename
    if not font_path.is_file():
        raise FileNotFoundError(f"Required cover font not found: {font_path}")
    if HAS_PIL:
        return ImageFont.truetype(str(font_path), size=size)
    return _MagickFont(font_path, size)


class _TtfMetrics:
    """Minimal stdlib TrueType metrics reader (cmap + head + hhea + hmtx)."""

    def __init__(self, path: Path) -> None:
        data = path.read_bytes()
        num_tables = struct.unpack_from(">H", data, 4)[0]
        tables: dict[str, tuple[int, int]] = {}
        for i in range(num_tables):
            off = 12 + i * 16
            tag = data[off : off + 4].decode("ascii", "ignore")
            t_off, t_len = struct.unpack_from(">II", data, off + 8)
            tables[tag] = (t_off, t_len)

        head_off = tables["head"][0]
        self.upem: int = struct.unpack_from(">H", data, head_off + 18)[0]

        hhea_off = tables["hhea"][0]
        self.ascent, self.descent = struct.unpack_from(">hh", data, hhea_off + 4)
        num_hmetrics: int = struct.unpack_from(">H", data, hhea_off + 34)[0]

        hmtx_off = tables["hmtx"][0]
        self.advances: list[int] = [
            struct.unpack_from(">H", data, hmtx_off + i * 4)[0]
            for i in range(num_hmetrics)
        ]

        self.cmap: dict[int, int] = {}
        cmap_off = tables["cmap"][0]
        num_sub = struct.unpack_from(">H", data, cmap_off + 2)[0]
        chosen: tuple[int, int] | None = None
        for i in range(num_sub):
            pid, eid, sub_off = struct.unpack_from(">HHI", data, cmap_off + 4 + i * 8)
            abs_off = cmap_off + sub_off
            fmt = struct.unpack_from(">H", data, abs_off)[0]
            if fmt == 12 and (pid, eid) in ((3, 10), (0, 4)):
                chosen = (12, abs_off)
                break
            if fmt == 4 and (pid, eid) in ((3, 1), (0, 3)):
                chosen = (4, abs_off)

        if chosen is None:
            return
        fmt, off = chosen
        if fmt == 12:
            n_groups = struct.unpack_from(">I", data, off + 12)[0]
            for i in range(n_groups):
                s, e, gid = struct.unpack_from(">III", data, off + 16 + i * 12)
                for cp in range(s, e + 1):
                    self.cmap[cp] = gid + (cp - s)
        elif fmt == 4:
            seg_x2 = struct.unpack_from(">H", data, off + 6)[0]
            seg_cnt = seg_x2 // 2
            end_codes = struct.unpack_from(f">{seg_cnt}H", data, off + 14)
            start_codes = struct.unpack_from(f">{seg_cnt}H", data, off + 16 + seg_x2)
            id_deltas = struct.unpack_from(f">{seg_cnt}h", data, off + 16 + 2 * seg_x2)
            id_ro_base = off + 16 + 3 * seg_x2
            id_ros = struct.unpack_from(f">{seg_cnt}H", data, id_ro_base)
            for idx in range(seg_cnt):
                s = start_codes[idx]
                e = end_codes[idx]
                delta = id_deltas[idx]
                ro = id_ros[idx]
                if s == 0xFFFF:
                    break
                for cp in range(s, e + 1):
                    if ro == 0:
                        gid = (cp + delta) & 0xFFFF
                    else:
                        g_off = id_ro_base + idx * 2 + ro + (cp - s) * 2
                        gid = struct.unpack_from(">H", data, g_off)[0]
                        if gid:
                            gid = (gid + delta) & 0xFFFF
                    self.cmap[cp] = gid

    def textlength(self, text: str, size: int) -> float:
        if not self.advances or not self.upem:
            return len(text) * size * 0.6
        total = 0
        last_adv = self.advances[-1]
        for ch in text:
            gid = self.cmap.get(ord(ch), 0)
            total += self.advances[gid] if gid < len(self.advances) else last_adv
        return total * size / self.upem


_TTF_METRICS_CACHE: dict[Path, _TtfMetrics] = {}


def _get_ttf_metrics(path: Path) -> _TtfMetrics:
    resolved = path.resolve()
    metrics = _TTF_METRICS_CACHE.get(resolved)
    if metrics is None:
        metrics = _TtfMetrics(resolved)
        _TTF_METRICS_CACHE[resolved] = metrics
    return metrics


class _MagickFont:
    """Lightweight font descriptor matching ImageFont.FreeTypeFont.size for ImageMagick."""

    def __init__(self, path: Path, size: int) -> None:
        self.path = path.resolve()
        self.size = size
        self.metrics = _get_ttf_metrics(self.path)
        self.ascent_px = math.ceil(self.metrics.ascent * size / self.metrics.upem)


def _gray_hex(level: int | None) -> str:
    if level is None:
        return "none"
    v = max(0, min(255, int(level)))
    return f"#{v:02x}{v:02x}{v:02x}"


def _escape_im_annotate(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "%%")
    if escaped.startswith("@"):
        escaped = "\\" + escaped
    return escaped


class _MagickCanvas:
    """Pillow ImageDraw-compatible drawing surface backed by ImageMagick 7 (`magick`)."""

    def __init__(self, width: int, height: int, bg: int = WHITE) -> None:
        self.width = width
        self.height = height
        self.bg = bg
        self._ops: list[tuple[str, Any]] = []
        self._pending_draw_key: tuple[str, str, int, bool] | None = None
        self._pending_draw_cmds: list[str] = []

    def _flush_draw(self) -> None:
        if self._pending_draw_key is not None and self._pending_draw_cmds:
            self._ops.append(("draw", (self._pending_draw_key, " ".join(self._pending_draw_cmds))))
        self._pending_draw_key = None
        self._pending_draw_cmds = []

    def _add_draw(self, fill: str, stroke: str, stroke_width: int, antialias: bool, cmd: str) -> None:
        key = (fill, stroke, stroke_width, antialias)
        if key == self._pending_draw_key:
            self._pending_draw_cmds.append(cmd)
        else:
            self._flush_draw()
            self._pending_draw_key = key
            self._pending_draw_cmds = [cmd]

    def textlength(self, text: str, font: _MagickFont) -> float:
        return font.metrics.textlength(text, font.size)

    def rectangle(
        self,
        xy: list[int] | tuple[int, int, int, int],
        fill: int | None = None,
        outline: int | None = None,
        width: int = 1,
    ) -> None:
        x0, y0, x1, y1 = (int(round(v)) for v in xy)
        if fill is not None:
            self._add_draw(_gray_hex(fill), "none", 0, False, f"rectangle {x0},{y0} {x1},{y1}")
        if outline is not None and width > 0:
            oc = _gray_hex(outline)
            w = max(1, int(width))
            # Exact inward border matching Pillow ImageDraw.rectangle semantics
            self._add_draw(oc, "none", 0, False, f"rectangle {x0},{y0} {x1},{y0 + w - 1}")
            self._add_draw(oc, "none", 0, False, f"rectangle {x0},{y1 - w + 1} {x1},{y1}")
            self._add_draw(oc, "none", 0, False, f"rectangle {x0},{y0} {x0 + w - 1},{y1}")
            self._add_draw(oc, "none", 0, False, f"rectangle {x1 - w + 1},{y0} {x1},{y1}")

    def line(
        self,
        xy: list[tuple[int, int]],
        fill: int | None = None,
        width: int = 1,
    ) -> None:
        if fill is None or len(xy) < 2:
            return
        (x0, y0), (x1, y1) = xy[0], xy[1]
        is_axis = x0 == x1 or y0 == y1
        self._add_draw("none", _gray_hex(fill), max(1, int(width)), not is_axis, f"line {x0},{y0} {x1},{y1}")

    def ellipse(
        self,
        xy: list[int] | tuple[int, int, int, int],
        fill: int | None = None,
        outline: int | None = None,
        width: int = 1,
    ) -> None:
        x0, y0, x1, y1 = (float(v) for v in xy)
        cx = (x0 + x1) / 2.0
        cy = (y0 + y1) / 2.0
        sw = max(1, int(width)) if outline is not None else 0
        inset = (sw / 2.0) if outline is not None else 0.0
        rx = max(0.5, (x1 - x0) / 2.0 - inset)
        ry = max(0.5, (y1 - y0) / 2.0 - inset)
        self._add_draw(
            _gray_hex(fill),
            _gray_hex(outline),
            sw,
            True,
            f"ellipse {cx:.2f},{cy:.2f} {rx:.2f},{ry:.2f} 0,360",
        )

    def polygon(
        self,
        xy: list[tuple[int, int]],
        fill: int | None = None,
        outline: int | None = None,
    ) -> None:
        pts = " ".join(f"{x},{y}" for x, y in xy)
        sw = 1 if outline is not None else 0
        self._add_draw(_gray_hex(fill), _gray_hex(outline), sw, True, f"polygon {pts}")

    def text(
        self,
        xy: tuple[float, float],
        text: str,
        font: _MagickFont,
        fill: int = BLACK,
    ) -> None:
        if not text:
            return
        self._flush_draw()
        x, y = xy
        baseline = y + font.ascent_px
        self._ops.append(
            ("text", (int(round(x)), int(round(baseline)), font.path, font.size, _gray_hex(fill), text))
        )

    def save(self, output_path: Path) -> None:
        self._flush_draw()
        magick_bin = shutil.which("magick")
        if not magick_bin:
            raise RuntimeError(
                "Cover generation requires either Pillow (`PIL`) or ImageMagick 7 (`magick`) on PATH."
            )
        cmd: list[str] = [
            magick_bin,
            "-size",
            f"{self.width}x{self.height}",
            f"xc:{_gray_hex(self.bg)}",
            "-density",
            "72",
        ]
        for kind, payload in self._ops:
            if kind == "draw":
                (fill, stroke, sw, aa), draw_str = payload
                cmd.append("-antialias" if aa else "+antialias")
                cmd.extend(["-fill", fill, "-stroke", stroke])
                if stroke != "none":
                    cmd.extend(["-strokewidth", str(sw)])
                cmd.extend(["-draw", draw_str])
            elif kind == "text":
                x, baseline, font_path, size, fill, txt = payload
                cmd.extend(
                    [
                        "-antialias",
                        "-stroke",
                        "none",
                        "-fill",
                        fill,
                        "-font",
                        str(font_path),
                        "-pointsize",
                        str(size),
                        "-annotate",
                        f"+{x}+{baseline}",
                        _escape_im_annotate(txt),
                    ]
                )
        cmd.extend(
            [
                "-alpha",
                "off",
                "-colorspace",
                "Gray",
                "-dither",
                "None",
                "-posterize",
                "4",
                "-depth",
                "8",
                "-define",
                "png:color-type=0",
                "-interlace",
                "none",
                str(output_path),
            ]
        )
        subprocess.run(cmd, check=True)


def _new_surface() -> tuple[Any, Any]:
    """Return (image_or_canvas, draw_handle) using Pillow if available, else ImageMagick."""
    if HAS_PIL:
        img = Image.new("L", (COVER_WIDTH, COVER_HEIGHT), WHITE)
        return img, ImageDraw.Draw(img)
    canvas = _MagickCanvas(COVER_WIDTH, COVER_HEIGHT, WHITE)
    return canvas, canvas


def _save_surface(surface: Any, out: Path) -> None:
    if HAS_PIL:
        final_img = _quantize_4level(surface)
        final_img.save(out, format="PNG", optimize=True)
    else:
        surface.save(out)


def _quantize_4level(img: Image.Image) -> Image.Image:
    """Quantize an 8-bit grayscale image strictly to {0, 85, 170, 255}."""
    gray = img.convert("L")
    lut = [
        BLACK if v < 64 else (DARK_GRAY if v < 128 else (LIGHT_GRAY if v < 192 else WHITE))
        for v in range(256)
    ]
    return gray.point(lut, mode="L")


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    max_width: int,
    max_lines: int = 4,
) -> list[str]:
    """Word-wrap text to fit strictly within max_width pixels."""
    text = " ".join(text.strip().split())
    if not text:
        return []
    words = text.split(" ")
    if max_lines <= 1:
        if draw.textlength(text, font=font) <= max_width:
            return [text]
        trimmed = text
        while trimmed and draw.textlength(trimmed + "…", font=font) > max_width:
            trimmed = trimmed[:-1].rstrip()
        return [trimmed + "…"] if trimmed else []

    lines: list[str] = []
    current = ""
    idx = 0
    while idx < len(words):
        word = words[idx]
        candidate = word if not current else f"{current} {word}"
        if draw.textlength(candidate, font=font) <= max_width:
            current = candidate
            idx += 1
            continue

        if current:
            lines.append(current)
            current = ""
        else:
            # Single word wider than max_width: hyphen-split cleanly
            chunk = ""
            for ch in word:
                if draw.textlength(chunk + ch + "-", font=font) <= max_width:
                    chunk += ch
                else:
                    if chunk:
                        lines.append(chunk + "-")
                    chunk = ch
            current = chunk
            idx += 1

        if len(lines) == max_lines - 1:
            tail = " ".join(([current] if current else []) + words[idx:])
            if draw.textlength(tail, font=font) <= max_width:
                lines.append(tail)
            else:
                while tail and draw.textlength(tail + "…", font=font) > max_width:
                    tail = tail[:-1].rstrip()
                lines.append(tail + "…")
            return lines[:max_lines]

    if current:
        lines.append(current)
    return lines[:max_lines]


def _fit_title(
    draw: ImageDraw.ImageDraw,
    text: str,
    fonts_dir: Path,
    font_file: str,
    max_width: int,
    max_lines: int = 4,
    sizes: Iterable[int] = (52, 46, 42, 38, 34, 30),
) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    """Choose the largest crisp font size that wraps cleanly without ellipsis or mid-word breaks."""
    size_list = list(sizes)
    best_font = _load_font(fonts_dir, font_file, size_list[-1])
    best_lines = _wrap_text(draw, text, best_font, max_width, max_lines=max_lines)
    # First pass: prefer zero ellipsis AND zero mid-word hyphen splits
    for sz in size_list:
        font = _load_font(fonts_dir, font_file, sz)
        lines = _wrap_text(draw, text, font, max_width, max_lines=max_lines + 1)
        if (
            len(lines) <= max_lines
            and all(not ln.endswith("…") and not ln.endswith("-") for ln in lines)
        ):
            return font, lines
    # Second pass: accept hyphen split if a single word is longer than even the smallest size
    for sz in size_list:
        font = _load_font(fonts_dir, font_file, sz)
        lines = _wrap_text(draw, text, font, max_width, max_lines=max_lines + 1)
        if len(lines) <= max_lines and all(not ln.endswith("…") for ln in lines):
            return font, lines
    return best_font, best_lines


def _draw_dotted_grid(
    draw: ImageDraw.ImageDraw,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    step: int = 24,
) -> None:
    """Draw a subtle Swiss technical coordinate dot-grid in LIGHT_GRAY."""
    for y in range(y0 + step // 2, y1, step):
        for x in range(x0 + step // 2, x1, step):
            draw.rectangle([x, y, x + 1, y + 1], fill=LIGHT_GRAY)


def _draw_segment_tree_motif(
    draw: ImageDraw.ImageDraw,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    mono_font: ImageFont.FreeTypeFont,
) -> None:
    """Draw a crisp binary Segment Tree graphic inside [x0, y0, x1, y1]."""
    _draw_dotted_grid(draw, x0, y0, x1, y1, step=22)

    width = x1 - x0
    height = y1 - y0
    levels = 4  # 1, 2, 4, 8 nodes
    level_ys = [
        y0 + int(height * frac)
        for frac in (0.15, 0.35, 0.56, 0.76)
    ]

    nodes: list[list[tuple[int, int]]] = []
    margin_x = 26
    usable_w = width - 2 * margin_x
    for lvl in range(levels):
        cnt = 1 << lvl
        row: list[tuple[int, int]] = []
        for idx in range(cnt):
            cx = x0 + margin_x + int((idx + 0.5) * usable_w / cnt)
            row.append((cx, level_ys[lvl]))
        nodes.append(row)

    # Highlighted query path (e.g. interval [1, 6))
    active_nodes = {(0, 0), (1, 0), (1, 1), (2, 1), (2, 2), (3, 1), (3, 6)}
    active_edges = {
        ((0, 0), (1, 0)),
        ((0, 0), (1, 1)),
        ((1, 0), (2, 1)),
        ((1, 1), (2, 2)),
        ((2, 0), (3, 1)),
        ((2, 3), (3, 6)),
        ((1, 0), (2, 0)),
        ((1, 1), (2, 3)),
    }

    # Draw edges first
    for lvl in range(levels - 1):
        for idx, (px, py) in enumerate(nodes[lvl]):
            for child_idx in (2 * idx, 2 * idx + 1):
                cx, cy = nodes[lvl + 1][child_idx]
                is_active = ((lvl, idx), (lvl + 1, child_idx)) in active_edges
                draw.line(
                    [(px, py), (cx, cy)],
                    fill=BLACK if is_active else DARK_GRAY,
                    width=3 if is_active else 2,
                )

    # Draw nodes
    radii = (16, 14, 12, 9)
    for lvl, row in enumerate(nodes):
        r = radii[lvl]
        for idx, (cx, cy) in enumerate(row):
            bbox = [cx - r, cy - r, cx + r, cy + r]
            is_active = (lvl, idx) in active_nodes
            if is_active:
                draw.ellipse(bbox, fill=BLACK, outline=BLACK, width=2)
                if r >= 12:
                    inner = [cx - 4, cy - 4, cx + 4, cy + 4]
                    draw.ellipse(inner, fill=WHITE)
            else:
                draw.ellipse(bbox, fill=WHITE, outline=BLACK, width=2)

    # Bottom technical formula bar inside graphic box (clamped inside frame)
    label = "[0, n) · O(log n) · ∑ aᵢ"
    lw = draw.textlength(label, font=mono_font)
    tx = x0 + int((width - lw) / 2)
    ty = y1 - 24
    rx0 = max(x0 + 2, tx - 8)
    rx1 = min(x1 - 2, tx + int(lw) + 8)
    draw.rectangle([rx0, ty - 2, rx1, min(y1 - 2, ty + 20)], fill=WHITE)
    draw.text((tx, ty), label, font=mono_font, fill=BLACK)


def _draw_topic_motif(
    draw: ImageDraw.ImageDraw,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    topic_slug: str,
    mono_font: ImageFont.FreeTypeFont,
) -> None:
    """Draw a crisp Swiss geometric algorithm motif tailored to a topic volume."""
    _draw_dotted_grid(draw, x0, y0, x1, y1, step=22)
    slug = topic_slug.lower()
    w = x1 - x0
    h = y1 - y0
    cy = y0 + h // 2

    if "segment" in slug or "tree" in slug:
        _draw_segment_tree_motif(draw, x0, y0, x1, y1, mono_font)
        return

    if "binary" in slug or "search" in slug:
        # Sorted array cells + binary halving bracket
        n = 8
        pad = 24
        cell_w = (w - 2 * pad) // n
        cell_h = 40
        ay = cy - 18
        for i in range(n):
            cx0 = x0 + pad + i * cell_w
            fill = BLACK if i == 4 else (LIGHT_GRAY if 2 <= i <= 5 else WHITE)
            draw.rectangle([cx0, ay, cx0 + cell_w, ay + cell_h], fill=fill, outline=BLACK, width=2)
        # Midpoint pointer triangle
        mx = x0 + pad + 4 * cell_w + cell_w // 2
        draw.polygon([(mx, ay - 8), (mx - 9, ay - 22), (mx + 9, ay - 22)], fill=BLACK)
        # Bracket under [l, r]
        lx = x0 + pad + 2 * cell_w
        rx = x0 + pad + 6 * cell_w
        draw.line([(lx, ay + cell_h + 14), (rx, ay + cell_h + 14)], fill=BLACK, width=3)
        draw.line([(lx, ay + cell_h + 8), (lx, ay + cell_h + 20)], fill=BLACK, width=3)
        draw.line([(rx, ay + cell_h + 8), (rx, ay + cell_h + 20)], fill=BLACK, width=3)
        caption = "m = ⌊(l + r) / 2⌋  ·  O(log n)"
    elif "dsu" in slug or "disjoint" in slug or "union" in slug or "graph" in slug:
        # Two crisp disjoint component graphs with root halos
        pts = [
            (x0 + int(w * 0.27), y0 + int(h * 0.30)),
            (x0 + int(w * 0.16), y0 + int(h * 0.62)),
            (x0 + int(w * 0.37), y0 + int(h * 0.64)),
            (x0 + int(w * 0.70), y0 + int(h * 0.30)),
            (x0 + int(w * 0.58), y0 + int(h * 0.62)),
            (x0 + int(w * 0.72), y0 + int(h * 0.68)),
            (x0 + int(w * 0.85), y0 + int(h * 0.56)),
        ]
        edges = [(0, 1), (0, 2), (3, 4), (3, 5), (3, 6)]
        for u, v in edges:
            draw.line([pts[u], pts[v]], fill=BLACK, width=3)
        draw.line([pts[0], pts[3]], fill=DARK_GRAY, width=2)
        for i, (px, py) in enumerate(pts):
            r = 15 if i in (0, 3) else 10
            fill = BLACK if i in (0, 3) else WHITE
            draw.ellipse([px - r, py - r, px + r, py + r], fill=fill, outline=BLACK, width=2)
            if i in (0, 3):
                draw.ellipse([px - 4, py - 4, px + 4, py + 4], fill=WHITE)
        caption = "find(v) · union(u,v) · O(α(n))"
    elif "two" in slug or "pointer" in slug:
        # Array with two sliding pointers l and r
        n = 9
        pad = 20
        cell_w = (w - 2 * pad) // n
        cell_h = 36
        ay = cy - 16
        for i in range(n):
            cx0 = x0 + pad + i * cell_w
            fill = LIGHT_GRAY if 2 <= i <= 6 else WHITE
            draw.rectangle([cx0, ay, cx0 + cell_w, ay + cell_h], fill=fill, outline=BLACK, width=2)
        for idx in (2, 6):
            px = x0 + pad + idx * cell_w + cell_w // 2
            draw.polygon([(px, ay - 6), (px - 8, ay - 20), (px + 8, ay - 20)], fill=BLACK)
        caption = "l →  [l .. r]  → r  ·  O(n)"
    elif "suffix" in slug or "z-func" in slug or "z_func" in slug or "string" in slug or "prefix" in slug:
        # Overlapping prefix/suffix interval bars
        pad = 28
        bw = w - 2 * pad
        bars = [
            (0.0, 1.0, WHITE, 2),
            (0.0, 0.38, BLACK, 2),
            (0.46, 0.84, BLACK, 2),
            (0.18, 0.56, LIGHT_GRAY, 2),
        ]
        by = y0 + 26
        for s_frac, e_frac, fill, bw_line in bars:
            bx0 = x0 + pad + int(bw * s_frac)
            bx1 = x0 + pad + int(bw * e_frac)
            draw.rectangle([bx0, by, bx1, by + 22], fill=fill, outline=BLACK, width=bw_line)
            by += 32
        caption = "s[0..k) = s[i..i+k)  ·  O(n)"
    else:
        # Deterministic geometric bar/node pattern seeded from topic_slug
        digest = hashlib.sha256(slug.encode("utf-8")).digest()
        n = 10
        pad = 28
        bar_w = (w - 2 * pad) // n
        base_y = y1 - 42
        max_bar_h = h - 78
        for i in range(n):
            bh = 24 + int((digest[i] / 255.0) * (max_bar_h - 24))
            bx0 = x0 + pad + i * bar_w + 4
            bx1 = x0 + pad + (i + 1) * bar_w - 4
            fill = BLACK if i in (3, 7) else (LIGHT_GRAY if i % 2 == 0 else WHITE)
            draw.rectangle([bx0, base_y - bh, bx1, base_y], fill=fill, outline=BLACK, width=2)
        draw.line([(x0 + pad, base_y), (x1 - pad, base_y)], fill=BLACK, width=3)
        caption = "ALGORITHMS & DATA STRUCTURES"

    lw = draw.textlength(caption, font=mono_font)
    tx = x0 + int((w - lw) / 2)
    ty = y1 - 24
    rx0 = max(x0 + 2, tx - 8)
    rx1 = min(x1 - 2, tx + int(lw) + 8)
    draw.rectangle([rx0, ty - 2, rx1, min(y1 - 2, ty + 20)], fill=WHITE)
    draw.text((tx, ty), caption, font=mono_font, fill=BLACK)


def _draw_swiss_frame(draw: ImageDraw.ImageDraw) -> None:
    """Draw the crisp high-contrast Swiss outer frame on a 480x800 white canvas."""
    # Outer hairline frame (20px safe bezel margin)
    draw.rectangle([20, 20, COVER_WIDTH - 21, COVER_HEIGHT - 21], outline=BLACK, width=2)
    # Inner architectural accent frame
    draw.rectangle([28, 28, COVER_WIDTH - 29, COVER_HEIGHT - 29], outline=BLACK, width=1)


def generate_master_cover(
    output_path: str | Path,
    *,
    title: str = "CODEFORCES EDU",
    subtitle: str = "Полный курс теории алгоритмов и структур данных",
    edition_note: str = "ITMO Academy · Курс от сообщества",
    stats_line: str | None = None,
    fonts_dir: str | Path | None = None,
) -> Path:
    """Generate the 480x800 4-level grayscale E-Ink cover for the master compendium."""
    fdir = _resolve_fonts_dir(fonts_dir)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    surface, draw = _new_surface()
    _draw_swiss_frame(draw)

    margin_x = 46
    content_w = COVER_WIDTH - 2 * margin_x

    # Top solid black masthead banner
    draw.rectangle([28, 28, COVER_WIDTH - 29, 86], fill=BLACK)
    f_masthead = _load_font(fdir, "EduMono-Bold.ttf", 19)
    masthead_text = "CODEFORCES EDU  ·  OFFLINE THEORY"
    mw = draw.textlength(masthead_text, font=f_masthead)
    draw.text(((COVER_WIDTH - mw) / 2, 46), masthead_text, font=f_masthead, fill=WHITE)

    # Edition kicker
    f_kicker = _load_font(fdir, "EduMono-Regular.ttf", 18)
    draw.text((margin_x, 108), "СПРАВОЧНИК · ПОЛНОЕ ИЗДАНИЕ", font=f_kicker, fill=DARK_GRAY)
    draw.line([(margin_x, 136), (COVER_WIDTH - margin_x, 136)], fill=BLACK, width=3)

    # Large bold display title (Swiss typography — legible even at 136x226 thumbnail)
    f_title, title_lines = _fit_title(
        draw,
        title,
        fdir,
        "EduSerif-Bold.ttf",
        max_width=content_w,
        max_lines=3,
        sizes=(54, 48, 44, 40, 36),
    )
    y = 152
    title_step = int(f_title.size * 1.16)
    for ln in title_lines:
        draw.text((margin_x, y), ln, font=f_title, fill=BLACK)
        y += title_step

    # Thick accent bar beneath title
    y += 14
    draw.rectangle([margin_x, y, margin_x + 96, y + 6], fill=BLACK)
    y += 24

    # Subtitle in crisp serif
    f_sub, sub_lines = _fit_title(
        draw,
        subtitle,
        fdir,
        "EduSerif-Regular.ttf",
        max_width=content_w,
        max_lines=3,
        sizes=(26, 24, 22),
    )
    for ln in sub_lines:
        draw.text((margin_x, y), ln, font=f_sub, fill=BLACK)
        y += int(f_sub.size * 1.28)

    # Algorithmic visual motif box (Segment Tree)
    box_top = max(y + 18, 396)
    box_bottom = 648
    draw.rectangle([margin_x, box_top, COVER_WIDTH - margin_x, box_bottom], fill=WHITE, outline=BLACK, width=2)
    f_motif = _load_font(fdir, "EduMono-Bold.ttf", 17)
    _draw_segment_tree_motif(draw, margin_x + 4, box_top + 4, COVER_WIDTH - margin_x - 4, box_bottom - 4, f_motif)

    # Footer metadata block
    draw.line([(margin_x, 668), (COVER_WIDTH - margin_x, 668)], fill=BLACK, width=2)

    f_ed = _load_font(fdir, "EduSerif-Italic.ttf", 21)
    ed_lines = _wrap_text(draw, edition_note, f_ed, content_w, max_lines=2)
    fy = 682
    for ln in ed_lines:
        draw.text((margin_x, fy), ln, font=f_ed, fill=BLACK)
        fy += 28

    footer_meta = stats_line if stats_line else "XTEINK X4C · 480×800 E-INK EDITION"
    f_foot, foot_lines = _fit_title(
        draw,
        footer_meta,
        fdir,
        "EduMono-Regular.ttf",
        max_width=content_w,
        max_lines=1,
        sizes=(18, 17, 16, 15),
    )
    if foot_lines:
        draw.text((margin_x, 738), foot_lines[0], font=f_foot, fill=DARK_GRAY)

    _save_surface(surface, out)
    return out


def generate_topic_cover(
    output_path: str | Path,
    *,
    topic_title: str,
    course_title: str = "ITMO Academy: пилотный курс",
    volume_number: int | None = None,
    lesson_count: int | None = None,
    step_count: int | None = None,
    topic_slug: str = "",
    fonts_dir: str | Path | None = None,
) -> Path:
    """Generate a 480x800 4-level grayscale E-Ink cover for an individual topic pocket book."""
    fdir = _resolve_fonts_dir(fonts_dir)
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    surface, draw = _new_surface()
    _draw_swiss_frame(draw)

    margin_x = 46
    content_w = COVER_WIDTH - 2 * margin_x

    # Top bar: black badge on left + series label on right
    draw.line([(28, 86), (COVER_WIDTH - 29, 86)], fill=BLACK, width=2)
    f_badge = _load_font(fdir, "EduMono-Bold.ttf", 20)
    vol_label = f"ТОМ {volume_number:02d}" if volume_number is not None else "ТЕМА"
    draw.rectangle([28, 28, 168, 86], fill=BLACK)
    bw = draw.textlength(vol_label, font=f_badge)
    draw.text((28 + (140 - bw) / 2, 46), vol_label, font=f_badge, fill=WHITE)

    f_series = _load_font(fdir, "EduMono-Bold.ttf", 19)
    draw.text((184, 47), "CODEFORCES EDU", font=f_series, fill=BLACK)

    # Course kicker
    f_course = _load_font(fdir, "EduSerif-Italic.ttf", 22)
    course_lines = _wrap_text(draw, course_title, f_course, content_w, max_lines=2)
    y = 108
    for ln in course_lines:
        draw.text((margin_x, y), ln, font=f_course, fill=DARK_GRAY)
        y += 28

    draw.line([(margin_x, y + 8), (COVER_WIDTH - margin_x, y + 8)], fill=BLACK, width=3)
    y += 26

    # Large topic title
    f_title, title_lines = _fit_title(
        draw,
        topic_title,
        fdir,
        "EduSerif-Bold.ttf",
        max_width=content_w,
        max_lines=4,
        sizes=(48, 44, 40, 36, 32),
    )
    for ln in title_lines:
        draw.text((margin_x, y), ln, font=f_title, fill=BLACK)
        y += int(f_title.size * 1.18)

    y += 14
    draw.rectangle([margin_x, y, margin_x + 84, y + 6], fill=BLACK)

    # Geometric topic motif box
    box_top = max(y + 24, 412)
    box_bottom = 656
    draw.rectangle([margin_x, box_top, COVER_WIDTH - margin_x, box_bottom], fill=WHITE, outline=BLACK, width=2)
    f_motif = _load_font(fdir, "EduMono-Bold.ttf", 17)
    _draw_topic_motif(
        draw,
        margin_x + 4,
        box_top + 4,
        COVER_WIDTH - margin_x - 4,
        box_bottom - 4,
        topic_slug or topic_title,
        f_motif,
    )

    # Footer statistics line
    draw.line([(margin_x, 678), (COVER_WIDTH - margin_x, 678)], fill=BLACK, width=2)
    parts: list[str] = []
    if lesson_count is not None:
        parts.append(f"Уроков: {lesson_count}")
    if step_count is not None:
        parts.append(f"Шагов теории: {step_count}")
    stats_text = "  ·  ".join(parts) if parts else "Конспект теории · Offline"
    f_stats = _load_font(fdir, "EduSerif-Regular.ttf", 22)
    draw.text((margin_x, 692), stats_text, font=f_stats, fill=BLACK)

    f_foot = _load_font(fdir, "EduMono-Regular.ttf", 18)
    draw.text((margin_x, 736), "XTEINK X4C  ·  480×800 E-INK", font=f_foot, fill=DARK_GRAY)

    _save_surface(surface, out)
    return out


def generate_cover(
    output_path: str | Path,
    *,
    mode: str = "master",
    **kwargs: object,
) -> Path:
    """Unified cover generator dispatcher for mode='master' or mode='topic'."""
    if mode == "master":
        return generate_master_cover(output_path, **kwargs)  # type: ignore[arg-type]
    if mode == "topic":
        return generate_topic_cover(output_path, **kwargs)  # type: ignore[arg-type]
    raise ValueError(f"Unsupported cover mode: {mode!r} (expected 'master' or 'topic')")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate 480x800 E-Ink covers for Codeforces EDU EPUBs.")
    parser.add_argument("--mode", choices=("master", "topic"), default="master")
    parser.add_argument("--output", required=True, help="Destination PNG path")
    parser.add_argument("--title", default="CODEFORCES EDU", help="Book or topic title")
    parser.add_argument("--subtitle", default="Полный курс теории алгоритмов и структур данных")
    parser.add_argument("--course", default="ITMO Academy: пилотный курс", help="Course title (topic mode)")
    parser.add_argument("--edition", default="ITMO Academy · Курс от сообщества", help="Edition line (master mode)")
    parser.add_argument("--stats", default=None, help="Optional footer stats string (master mode)")
    parser.add_argument("--volume", type=int, default=None, help="Volume number (topic mode)")
    parser.add_argument("--lessons", type=int, default=None, help="Lesson count (topic mode)")
    parser.add_argument("--steps", type=int, default=None, help="Theory step count (topic mode)")
    parser.add_argument("--slug", default="", help="Topic slug for geometric motif (topic mode)")
    parser.add_argument("--fonts-dir", default=None, help="Override path to EduSerif/EduMono TTF directory")
    args = parser.parse_args(argv)

    if args.mode == "master":
        path = generate_master_cover(
            args.output,
            title=args.title,
            subtitle=args.subtitle,
            edition_note=args.edition,
            stats_line=args.stats,
            fonts_dir=args.fonts_dir,
        )
    else:
        path = generate_topic_cover(
            args.output,
            topic_title=args.title,
            course_title=args.course,
            volume_number=args.volume,
            lesson_count=args.lessons,
            step_count=args.steps,
            topic_slug=args.slug,
            fonts_dir=args.fonts_dir,
        )
    print(f"Generated {path} ({COVER_WIDTH}x{COVER_HEIGHT}, 4-level grayscale PNG)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
