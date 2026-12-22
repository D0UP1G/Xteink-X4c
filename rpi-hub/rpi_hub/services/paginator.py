"""Paragraph- and word-aware UTF-8 text pagination for e-ink screens."""

from __future__ import annotations

import re

_NEWLINES_RE = re.compile(r"\r\n|\r")
_MULTI_BLANK_RE = re.compile(r"\n{3,}")


def normalize_text(text: str) -> str:
    """Normalize line endings and collapse excessive blank lines while preserving paragraphs."""
    if not text:
        return ""
    cleaned = _NEWLINES_RE.sub("\n", text)
    # Strip trailing spaces on each line
    cleaned = "\n".join(line.rstrip() for line in cleaned.split("\n"))
    cleaned = _MULTI_BLANK_RE.sub("\n\n", cleaned)
    return cleaned.strip()


def truncate_single_line(text: str, max_chars: int = 100) -> str:
    """Collapse whitespace to a single line and truncate cleanly by Unicode codepoints."""
    collapsed = " ".join((text or "").split())
    if len(collapsed) <= max_chars:
        return collapsed
    if max_chars <= 1:
        return collapsed[:max_chars]
    return collapsed[: max_chars - 1].rstrip() + "…"


def _split_long_block(block: str, max_chars: int) -> list[str]:
    """Split a single paragraph longer than max_chars at sentence/word boundaries."""
    parts: list[str] = []
    remaining = block.strip()
    while len(remaining) > max_chars:
        window = remaining[:max_chars]
        # Prefer sentence boundary in the back half of the window
        split_at = -1
        half = max_chars // 2
        for sep in (". ", "! ", "? ", "; ", "\n", " "):
            idx = window.rfind(sep)
            if idx >= half:
                split_at = idx + len(sep)
                break
        if split_at == -1:
            # Look for any whitespace earlier in the window
            ws_idx = max(window.rfind(" "), window.rfind("\n"))
            if ws_idx > 0:
                split_at = ws_idx + 1
            else:
                split_at = max_chars
        chunk = remaining[:split_at].strip()
        if chunk:
            parts.append(chunk)
        remaining = remaining[split_at:].strip()
    if remaining:
        parts.append(remaining)
    return parts


def paginate_text(text: str, page_chars: int = 1800) -> list[str]:
    """Split text into pages of approximately `page_chars` Unicode codepoints.

    Always returns at least one element (possibly `""` for empty text).
    Never splits inside a multi-byte UTF-8 sequence (operates on Python str codepoints).
    """
    page_chars = max(100, int(page_chars))
    cleaned = normalize_text(text)
    if not cleaned:
        return [""]

    paragraphs = [p.strip() for p in cleaned.split("\n\n") if p.strip()]
    pages: list[str] = []
    current_parts: list[str] = []
    current_len = 0

    for para in paragraphs:
        sub_blocks = [para] if len(para) <= page_chars else _split_long_block(para, page_chars)
        for block in sub_blocks:
            sep_len = 2 if current_parts else 0
            if current_parts and current_len + sep_len + len(block) > page_chars:
                pages.append("\n\n".join(current_parts))
                current_parts = [block]
                current_len = len(block)
            else:
                current_parts.append(block)
                current_len += sep_len + len(block)

    if current_parts:
        pages.append("\n\n".join(current_parts))

    return pages or [""]
