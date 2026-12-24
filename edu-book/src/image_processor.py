"""E-Ink image processing pipeline for Xteink X4 Classic (CrossPoint 2.1.0).

Converts downloaded Codeforces EDU diagrams (PNG, JPG, GIF, WebP, SVG) and
vector-rendered display formulas into deterministic, CrossPoint-optimal
8-bit opaque 4-level grayscale PNGs (color type 0, bit depth 8, levels
{0, 85, 170, 255}, no alpha channel, no interlacing).

Uses system ``magick`` (ImageMagick 7) and ``rsvg-convert`` so it works
identically from any Python interpreter or virtual environment with zero
mandatory third-party Python dependencies.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

DEFAULT_MAX_WIDTH_PX = 440
DEFAULT_MAX_HEIGHT_PX = 680
DEFAULT_PADDING_PX = 8
DEFAULT_GRAY_LEVELS = 4

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_SVG_MAGIC_MARKERS = (b"<svg", b"<?xml")

# PNG color types per ISO/IEC 15948
PNG_COLOR_GRAYSCALE = 0
PNG_COLOR_TRUECOLOR = 2
PNG_COLOR_INDEXED = 3
PNG_COLOR_GRAYSCALE_ALPHA = 4
PNG_COLOR_TRUECOLOR_ALPHA = 6


@dataclass(frozen=True)
class PngInfo:
    """Metadata extracted directly from a PNG file's binary header chunks."""

    width: int
    height: int
    bit_depth: int
    color_type: int
    interlace: int
    has_trns: bool

    @property
    def has_alpha(self) -> bool:
        return self.color_type in (PNG_COLOR_GRAYSCALE_ALPHA, PNG_COLOR_TRUECOLOR_ALPHA) or self.has_trns

    @property
    def is_crosspoint_optimal(self) -> bool:
        """True if PNG takes CrossPoint's fastest zero-conversion 8-bit grayscale path."""
        return (
            self.color_type == PNG_COLOR_GRAYSCALE
            and self.bit_depth == 8
            and self.interlace == 0
            and not self.has_trns
        )


@dataclass(frozen=True)
class ProcessedImage:
    """Result of processing a source image for X4C E-Ink output."""

    path: Path
    width: int
    height: int
    sha256: str
    source_format: str
    was_cached: bool


class ImageProcessingError(RuntimeError):
    """Raised when an image cannot be decoded or converted."""


def read_png_info(path: Path | str) -> PngInfo:
    """Read PNG IHDR dimensions, color type, bit depth, and tRNS presence."""
    data = Path(path).read_bytes()
    if len(data) < 33 or data[:8] != _PNG_SIGNATURE:
        raise ImageProcessingError(f"Not a valid PNG file: {path}")

    ihdr_len = struct.unpack(">I", data[8:12])[0]
    ihdr_type = data[12:16]
    if ihdr_type != b"IHDR" or ihdr_len < 13:
        raise ImageProcessingError(f"Missing or malformed PNG IHDR chunk: {path}")

    width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(
        ">IIBBBBB", data[16:29]
    )

    has_trns = False
    offset = 8
    total = len(data)
    while offset + 12 <= total:
        chunk_len = struct.unpack(">I", data[offset : offset + 4])[0]
        chunk_type = data[offset + 4 : offset + 8]
        if chunk_type == b"tRNS":
            has_trns = True
            break
        if chunk_type in (b"IDAT", b"IEND"):
            break
        offset += 12 + chunk_len

    return PngInfo(
        width=width,
        height=height,
        bit_depth=bit_depth,
        color_type=color_type,
        interlace=interlace,
        has_trns=has_trns,
    )


def _find_magick() -> str:
    magick = shutil.which("magick") or shutil.which("convert")
    if not magick:
        raise ImageProcessingError("ImageMagick ('magick' or 'convert') is not installed in PATH")
    return magick


def _find_rsvg() -> str | None:
    return shutil.which("rsvg-convert")


def _detect_format(data: bytes, source_ext: str | None = None) -> str:
    ext = (source_ext or "").lower().lstrip(".")
    if data.startswith(_PNG_SIGNATURE):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"BM"):
        return "bmp"
    head = data[:512].lstrip().lower()
    if ext == "svg" or any(head.startswith(m) for m in _SVG_MAGIC_MARKERS) and b"<svg" in data[:4096].lower():
        return "svg"
    if ext in ("png", "jpg", "jpeg", "gif", "webp", "bmp", "tif", "tiff", "svg"):
        return "jpg" if ext == "jpeg" else ext
    return "unknown"


def _rasterize_svg_to_png(svg_path: Path, png_path: Path, *, max_render_width: int) -> None:
    rsvg = _find_rsvg()
    if rsvg:
        # Render SVG at crisp natural size (or capped at 2x target width if huge) on pure white.
        cmd = [
            rsvg,
            "--background-color=#FFFFFF",
            "--format=png",
            "--output",
            str(png_path),
            str(svg_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode == 0 and png_path.exists() and png_path.stat().st_size > 0:
            # If the SVG rendered excessively wide, re-render bounded to 2x target width for crisp downscaling.
            try:
                info = read_png_info(png_path)
                if info.width > max_render_width:
                    cmd_bounded = [
                        rsvg,
                        "--background-color=#FFFFFF",
                        "--format=png",
                        "--width",
                        str(max_render_width),
                        "--keep-aspect-ratio",
                        "--output",
                        str(png_path),
                        str(svg_path),
                    ]
                    res2 = subprocess.run(cmd_bounded, capture_output=True, text=True, check=False)
                    if res2.returncode == 0 and png_path.exists() and png_path.stat().st_size > 0:
                        return
                return
            except ImageProcessingError:
                pass

    # Fallback: ImageMagick SVG rendering
    magick = _find_magick()
    cmd = [
        magick,
        "-density",
        "192",
        "-background",
        "white",
        str(svg_path),
        "-alpha",
        "remove",
        "-alpha",
        "off",
        str(png_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if res.returncode != 0 or not png_path.exists():
        raise ImageProcessingError(f"Failed to rasterize SVG: {res.stderr.strip()}")


def _run_magick_eink_pipeline(
    src_path: Path,
    dst_path: Path,
    *,
    source_format: str,
    max_width_px: int,
    max_height_px: int,
    padding_px: int,
    gray_levels: int,
    enhance_diagram: bool,
    trim_margins: bool,
) -> None:
    magick = _find_magick()
    inner_max_w = max(1, max_width_px - 2 * padding_px)
    inner_max_h = max(1, max_height_px - 2 * padding_px)

    # For animated GIF / multi-page formats, select the first frame only.
    input_spec = f"{src_path}[0]" if source_format in ("gif", "tif", "tiff", "webp") else str(src_path)

    def _build_cmd(do_trim: bool) -> list[str]:
        cmd = [
            magick,
            input_spec,
            # Composite transparency onto pure white #FFFFFF
            "-background",
            "white",
            "-alpha",
            "remove",
            "-alpha",
            "off",
            # Convert to linear-perceptual grayscale
            "-colorspace",
            "Gray",
        ]
        if do_trim:
            # Anchor outer corner pixels to pure white before trimming so dark frames are never trimmed.
            cmd.extend(
                [
                    "-bordercolor",
                    "white",
                    "-border",
                    "1",
                    "-fuzz",
                    "3%",
                    "-trim",
                    "+repage",
                ]
            )
        # Shrink-only resize preserving aspect ratio (never upscales small icons/formulas)
        cmd.extend(
            [
                "-filter",
                "Lanczos",
                "-resize",
                f"{inner_max_w}x{inner_max_h}>",
            ]
        )
        if enhance_diagram:
            # Boost contrast and lightly sharpen diagram lines/labels for non-frontlit E-Ink
            cmd.extend(
                [
                    "-level",
                    "4%,96%",
                    "-unsharp",
                    "0x0.75+0.85+0.02",
                ]
            )
        else:
            # Vector-rendered math: preserve pure white, darken thin anti-aliased strokes slightly
            cmd.extend(
                [
                    "-level",
                    "2%,98%",
                ]
            )
        if padding_px > 0:
            cmd.extend(["-bordercolor", "white", "-border", str(padding_px)])
        # Quantize cleanly to exact 4-level E-Ink grayscale ({0, 85, 170, 255})
        cmd.extend(
            [
                "-posterize",
                str(gray_levels),
                "-strip",
                "-interlace",
                "None",
                "-define",
                "png:color-type=0",
                "-define",
                "png:bit-depth=8",
                "-define",
                "png:compression-level=9",
                f"PNG:{dst_path}",
            ]
        )
        return cmd

    res = subprocess.run(_build_cmd(trim_margins), capture_output=True, text=True, check=False)
    if res.returncode != 0 or not dst_path.exists() or dst_path.stat().st_size == 0:
        if trim_margins:
            # Retry without trim (e.g. completely blank / solid-white image where -trim warns/collapses)
            res = subprocess.run(_build_cmd(False), capture_output=True, text=True, check=False)
        if res.returncode != 0 or not dst_path.exists() or dst_path.stat().st_size == 0:
            raise ImageProcessingError(
                f"ImageMagick conversion failed for {src_path}: {res.stderr.strip()}"
            )

    # Guard against solid-white image collapsing to a tiny 1x1 + border artifact after trim
    if trim_margins:
        info = read_png_info(dst_path)
        min_trimmed_dim = 1 + 2 * padding_px
        if info.width <= min_trimmed_dim and info.height <= min_trimmed_dim:
            res2 = subprocess.run(_build_cmd(False), capture_output=True, text=True, check=False)
            if res2.returncode != 0 or not dst_path.exists():
                raise ImageProcessingError(
                    f"ImageMagick fallback conversion failed for {src_path}: {res2.stderr.strip()}"
                )


def process_image(
    src: Path | str | bytes,
    output_dir: Path | str,
    *,
    max_width_px: int = DEFAULT_MAX_WIDTH_PX,
    max_height_px: int = DEFAULT_MAX_HEIGHT_PX,
    padding_px: int = DEFAULT_PADDING_PX,
    gray_levels: int = DEFAULT_GRAY_LEVELS,
    enhance_diagram: bool = True,
    trim_margins: bool = True,
    source_ext: str | None = None,
    filename_prefix: str = "img_",
) -> ProcessedImage:
    """Convert an image file or raw bytes into a CrossPoint-ready 4-level grayscale PNG.

    Deduplicates output deterministically by SHA-256 content + parameter hash.
    """
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if isinstance(src, (bytes, bytearray)):
        raw_bytes = bytes(src)
        ext_hint = source_ext
    else:
        src_path = Path(src)
        if not src_path.is_file():
            raise ImageProcessingError(f"Source image does not exist: {src_path}")
        raw_bytes = src_path.read_bytes()
        ext_hint = source_ext or src_path.suffix

    if not raw_bytes:
        raise ImageProcessingError("Empty image data")

    source_format = _detect_format(raw_bytes, ext_hint)
    hasher = hashlib.sha256()
    hasher.update(raw_bytes)
    hasher.update(
        f"|v1|w={max_width_px}|h={max_height_px}|p={padding_px}|l={gray_levels}|e={int(enhance_diagram)}|t={int(trim_margins)}".encode()
    )
    digest = hasher.hexdigest()
    target_path = out_dir / f"{filename_prefix}{digest[:16]}.png"

    if target_path.is_file() and target_path.stat().st_size > 0:
        try:
            info = read_png_info(target_path)
            return ProcessedImage(
                path=target_path,
                width=info.width,
                height=info.height,
                sha256=digest,
                source_format=source_format,
                was_cached=True,
            )
        except ImageProcessingError:
            pass

    with tempfile.TemporaryDirectory(prefix="x4c_img_") as tmp_str:
        tmp_dir = Path(tmp_str)
        ext = source_format if source_format != "unknown" else (ext_hint or "bin").lstrip(".")
        raw_tmp = tmp_dir / f"input.{ext}"
        raw_tmp.write_bytes(raw_bytes)

        work_src = raw_tmp
        work_fmt = source_format
        if source_format == "svg":
            raster_tmp = tmp_dir / "svg_raster.png"
            _rasterize_svg_to_png(raw_tmp, raster_tmp, max_render_width=max_width_px * 2)
            work_src = raster_tmp
            work_fmt = "png"

        # Write to a temp file inside out_dir so os.replace is atomic on the same filesystem.
        fd, stage_name = tempfile.mkstemp(prefix=".tmp_", suffix=".png", dir=str(out_dir))
        os.close(fd)
        stage_path = Path(stage_name)
        try:
            _run_magick_eink_pipeline(
                work_src,
                stage_path,
                source_format=work_fmt,
                max_width_px=max_width_px,
                max_height_px=max_height_px,
                padding_px=padding_px,
                gray_levels=gray_levels,
                enhance_diagram=enhance_diagram,
                trim_margins=trim_margins,
            )
            info = read_png_info(stage_path)
            os.replace(stage_path, target_path)
        except Exception:
            if stage_path.exists():
                stage_path.unlink(missing_ok=True)
            raise

    return ProcessedImage(
        path=target_path,
        width=info.width,
        height=info.height,
        sha256=digest,
        source_format=source_format,
        was_cached=False,
    )


def process_image_to_eink_png(
    src: Path | str | bytes,
    output_dir: Path | str,
    *,
    max_width_px: int = DEFAULT_MAX_WIDTH_PX,
    max_height_px: int = DEFAULT_MAX_HEIGHT_PX,
    padding_px: int = DEFAULT_PADDING_PX,
    source_ext: str | None = None,
    filename_prefix: str = "img_",
) -> Path:
    """Convenience wrapper returning just the processed PNG ``Path``."""
    return process_image(
        src,
        output_dir,
        max_width_px=max_width_px,
        max_height_px=max_height_px,
        padding_px=padding_px,
        source_ext=source_ext,
        filename_prefix=filename_prefix,
    ).path


def finalize_math_svg_to_png(
    svg_content: str,
    target_path: Path,
    *,
    max_width_px: int = 430,
    max_height_px: int = 640,
    padding_px: int = 6,
    render_scale: float = 2.0,
) -> PngInfo:
    """Rasterize a formula SVG and convert it to a crisp 4-level grayscale E-Ink PNG."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    rsvg = _find_rsvg()
    with tempfile.TemporaryDirectory(prefix="x4c_math_") as tmp_str:
        tmp_dir = Path(tmp_str)
        svg_path = tmp_dir / "formula.svg"
        raw_png = tmp_dir / "formula_raw.png"
        svg_path.write_text(svg_content, encoding="utf-8")

        if rsvg:
            cmd = [
                rsvg,
                "--background-color=#FFFFFF",
                "--zoom",
                f"{render_scale:.2f}",
                "--format=png",
                "--output",
                str(raw_png),
                str(svg_path),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if res.returncode != 0 or not raw_png.exists() or raw_png.stat().st_size == 0:
                raise ImageProcessingError(f"rsvg-convert failed: {res.stderr.strip()}")
        else:
            _rasterize_svg_to_png(svg_path, raw_png, max_render_width=int(max_width_px * render_scale))

        # Downscale cleanly back by 1/render_scale (or shrink to max_width_px) for razor-sharp
        # supersampled anti-aliasing, then quantize to 4-level E-Ink grayscale.
        raw_info = read_png_info(raw_png)
        natural_w = max(1, int(round(raw_info.width / render_scale)))
        inner_max_w = max(1, max_width_px - 2 * padding_px)
        inner_max_h = max(1, max_height_px - 2 * padding_px)
        target_inner_w = min(natural_w, inner_max_w)

        fd, stage_name = tempfile.mkstemp(prefix=".tmp_math_", suffix=".png", dir=str(target_path.parent))
        os.close(fd)
        stage_path = Path(stage_name)
        try:
            magick = _find_magick()
            cmd = [
                magick,
                str(raw_png),
                "-background",
                "white",
                "-alpha",
                "remove",
                "-alpha",
                "off",
                "-colorspace",
                "Gray",
                "-bordercolor",
                "white",
                "-border",
                "1",
                "-fuzz",
                "2%",
                "-trim",
                "+repage",
                "-filter",
                "Lanczos",
                "-resize",
                f"{target_inner_w}x{inner_max_h}>",
                # Slight gamma/level boost keeps thin fraction bars and italics crisp black on E-Ink
                "-gamma",
                "0.85",
                "-level",
                "4%,97%",
                "-bordercolor",
                "white",
                "-border",
                str(padding_px),
                "-posterize",
                "4",
                "-strip",
                "-interlace",
                "None",
                "-define",
                "png:color-type=0",
                "-define",
                "png:bit-depth=8",
                "-define",
                "png:compression-level=9",
                f"PNG:{stage_path}",
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if res.returncode != 0 or not stage_path.exists() or stage_path.stat().st_size == 0:
                raise ImageProcessingError(f"Math PNG post-processing failed: {res.stderr.strip()}")
            info = read_png_info(stage_path)
            os.replace(stage_path, target_path)
            return info
        except Exception:
            if stage_path.exists():
                stage_path.unlink(missing_ok=True)
            raise


def get_unique_gray_levels(path: Path | str) -> list[int]:
    """Return sorted unique 8-bit gray pixel values present in a PNG (diagnostic helper)."""
    magick = _find_magick()
    res = subprocess.run(
        [magick, str(path), "-format", "%c", "histogram:info:"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise ImageProcessingError(f"Failed to inspect PNG histogram: {res.stderr.strip()}")
    levels: set[int] = set()
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        # Lines look like: "256: (85,85,85) #555555 gray(85)" or "(0)"
        idx = line.find("gray(")
        if idx != -1:
            end = line.find(")", idx)
            if end != -1:
                try:
                    levels.add(int(line[idx + 5 : end]))
                    continue
                except ValueError:
                    pass
        # Fallback: parse first component inside (...)
        lpar = line.find("(")
        rpar = line.find(")", lpar + 1)
        if lpar != -1 and rpar != -1:
            first = line[lpar + 1 : rpar].split(",")[0].strip()
            try:
                levels.add(int(float(first)))
            except ValueError:
                pass
    return sorted(levels)
