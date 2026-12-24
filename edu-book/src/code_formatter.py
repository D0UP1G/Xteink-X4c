"""Code block formatter for Xteink X4 Classic (480x800 portrait E-Ink, CrossPoint 2.1.0).

Formats C++, Python, and pseudocode blocks cleanly for a narrow portrait display:
- Replaces tabs with 2 spaces to preserve precious horizontal columns.
- Normalizes line endings and trims trailing whitespace.
- Smart-wraps lines exceeding ``max_cols`` (default 42, aligned with
  ``edu-book/docs/x4c_epub_spec.md`` §4.3 for 480px portrait at ``0.58rem``)
  at syntactically safe breakpoints (spaces, commas, semicolons, operators,
  brackets) without splitting multi-character operators (<=, >=, ==, !=, &&,
  ||, <<, >>, ->, ::).
- Emits subtle continuation indentation with a ``↳ `` marker and valid,
  CrossPoint-safe XHTML ``<pre class="code-block">...</pre>``.
"""

from __future__ import annotations

import html
import re

DEFAULT_MAX_COLS = 42
DEFAULT_TAB_WIDTH = 2
DEFAULT_CONTINUATION_MARKER = "↳ "
_MIN_CONTINUATION_CONTENT = 16

# Multi-character operators we should never slice in half when wrapping
_MULTI_CHAR_OPS = frozenset(
    {
        "<=",
        ">=",
        "==",
        "!=",
        "&&",
        "||",
        "<<",
        ">>",
        "->",
        "::",
        "+=",
        "-=",
        "*=",
        "/=",
        "%=",
        "&=",
        "|=",
        "^=",
        "++",
        "--",
        "**",
        "//",
        ":=",
        "=>",
    }
)

# Characters after which breaking is syntactically clean (tier 2, after whitespace)
_SOFT_BREAK_AFTER = frozenset(",;([{}])+-*/%&|=<>?:.")

_PRE_BLOCK_RE = re.compile(
    r"<pre\b(?P<pre_attrs>[^>]*)>(?P<inner>.*?)</pre>",
    re.DOTALL | re.IGNORECASE,
)
_INNER_CODE_WRAPPER_RE = re.compile(
    r"^\s*<code\b(?P<code_attrs>[^>]*)>(?P<code_inner>.*)</code>\s*$",
    re.DOTALL | re.IGNORECASE,
)
_LANG_CLASS_RE = re.compile(
    r'class=["\'][^"\']*\b(?:lang(?:uage)?-|brush:\s*)([a-zA-Z0-9_+#-]+)',
    re.IGNORECASE,
)
_HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")


def normalize_code_text(code: str, *, tab_width: int = DEFAULT_TAB_WIDTH) -> str:
    """Normalize line endings, expand tabs to narrow spaces, and clean blank lines."""
    if not code:
        return ""
    text = code.replace("\r\n", "\n").replace("\r", "\n")
    indent_spaces = " " * max(1, tab_width)
    lines = [line.replace("\t", indent_spaces).rstrip() for line in text.split("\n")]

    # Trim leading and trailing completely blank lines
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()

    # Collapse 3+ consecutive blank lines to at most 2
    cleaned: list[str] = []
    blank_run = 0
    for line in lines:
        if line == "":
            blank_run += 1
            if blank_run <= 2:
                cleaned.append("")
        else:
            blank_run = 0
            cleaned.append(line)
    return "\n".join(cleaned)


def _is_inside_multi_op(text: str, split_pos: int) -> bool:
    """Return True if splitting at ``split_pos`` slices a 2-char operator."""
    if split_pos <= 0 or split_pos >= len(text):
        return False
    return text[split_pos - 1 : split_pos + 1] in _MULTI_CHAR_OPS


def _find_best_breakpoint(text: str, limit: int, min_pos: int) -> int:
    """Find the best split index in ``(min_pos, limit]`` for ``text``."""
    if len(text) <= limit:
        return len(text)

    lower = max(1, min_pos)

    # Priority 1: Space immediately after a comma, semicolon, or closing/operator token
    for pos in range(limit, lower - 1, -1):
        if pos < len(text) and text[pos] == " ":
            prev = text[pos - 1]
            if prev in ",;)=<>+-*/&|?:":
                return pos
        elif pos > 0 and text[pos - 1] == " ":
            if pos >= 2 and text[pos - 2] in ",;)=<>+-*/&|?:":
                return pos

    # Priority 2: Any space within the upper ~65% of the line
    space_floor = max(lower, limit // 3)
    for pos in range(limit, space_floor - 1, -1):
        if pos < len(text) and text[pos] == " ":
            return pos
        if pos > 0 and text[pos - 1] == " ":
            return pos

    # Priority 3: Clean punctuation / operator boundary (comma, semicolon, open bracket, operator)
    punct_floor = max(lower, limit // 2)
    for pos in range(limit, punct_floor - 1, -1):
        if _is_inside_multi_op(text, pos):
            continue
        prev = text[pos - 1]
        if prev in ",;([{":
            return pos
    for pos in range(limit, punct_floor - 1, -1):
        if _is_inside_multi_op(text, pos):
            continue
        prev = text[pos - 1]
        if prev in _SOFT_BREAK_AFTER:
            return pos

    # Priority 4: Any earlier space at all (still past lower)
    for pos in range(space_floor - 1, lower - 1, -1):
        if text[pos] == " ":
            return pos

    # Priority 5: Hard break, stepping back 1 char if we'd split a 2-char operator
    if limit > lower and _is_inside_multi_op(text, limit):
        return limit - 1
    return limit


def wrap_code_line(
    line: str,
    max_cols: int = DEFAULT_MAX_COLS,
    *,
    continuation_marker: str = DEFAULT_CONTINUATION_MARKER,
) -> list[str]:
    """Smart-wrap a single already-normalized code line to fit within ``max_cols``."""
    if max_cols < 8:
        raise ValueError(f"max_cols must be >= 8, got {max_cols}")

    if len(line) <= max_cols:
        return [line]

    leading_spaces = len(line) - len(line.lstrip(" "))
    marker = continuation_marker
    # Keep continuation indent readable without starving available columns
    max_cont_indent = max(0, max_cols - len(marker) - _MIN_CONTINUATION_CONTENT)
    cont_indent_len = min(leading_spaces + 2, max_cont_indent)
    cont_prefix = (" " * cont_indent_len) + marker
    cont_budget = max(4, max_cols - len(cont_prefix))

    out: list[str] = []

    # First segment: keep original leading indentation intact if it leaves enough room
    first_min = min(leading_spaces + 4, max_cols - 4)
    if leading_spaces >= max_cols - 8:
        first_min = 1
    split = _find_best_breakpoint(line, max_cols, first_min)
    head = line[:split].rstrip()
    if not head:
        # Pathological line with >max_cols leading spaces
        split = max_cols
        head = line[:split]
    out.append(head)
    remainder = line[split:].lstrip(" ")

    while remainder:
        if len(remainder) <= cont_budget:
            out.append(cont_prefix + remainder)
            break
        seg_split = _find_best_breakpoint(remainder, cont_budget, 1)
        seg = remainder[:seg_split].rstrip()
        if not seg:
            seg_split = cont_budget
            seg = remainder[:seg_split]
        out.append(cont_prefix + seg)
        remainder = remainder[seg_split:].lstrip(" ")

    return out


def wrap_code(
    code: str,
    max_cols: int = DEFAULT_MAX_COLS,
    *,
    tab_width: int = DEFAULT_TAB_WIDTH,
    continuation_marker: str = DEFAULT_CONTINUATION_MARKER,
) -> str:
    """Normalize and smart-wrap an entire multi-line code snippet."""
    normalized = normalize_code_text(code, tab_width=tab_width)
    if not normalized:
        return ""
    wrapped_lines: list[str] = []
    for raw_line in normalized.split("\n"):
        if raw_line == "":
            wrapped_lines.append("")
        else:
            wrapped_lines.extend(
                wrap_code_line(raw_line, max_cols=max_cols, continuation_marker=continuation_marker)
            )
    return "\n".join(wrapped_lines)


def format_code_block(
    code: str,
    *,
    language: str | None = None,
    max_cols: int = DEFAULT_MAX_COLS,
    tab_width: int = DEFAULT_TAB_WIDTH,
    continuation_marker: str = DEFAULT_CONTINUATION_MARKER,
    css_class: str = "code-block",
) -> str:
    """Format a code snippet into a clean, CrossPoint-safe XHTML ``<pre>`` block."""
    wrapped = wrap_code(
        code,
        max_cols=max_cols,
        tab_width=tab_width,
        continuation_marker=continuation_marker,
    )
    escaped = html.escape(wrapped, quote=False)
    classes = [css_class] if css_class else []
    if language:
        clean_lang = re.sub(r"[^a-zA-Z0-9_-]", "", language.lower().replace("c++", "cpp"))
        if clean_lang:
            classes.append(f"lang-{clean_lang}")
    class_attr = f' class="{" ".join(classes)}"' if classes else ""
    return f"<pre{class_attr}>{escaped}</pre>"


def _extract_language(attrs: str) -> str | None:
    m = _LANG_CLASS_RE.search(attrs or "")
    return m.group(1) if m else None


def format_code_blocks_in_xhtml(
    xhtml: str,
    *,
    max_cols: int = DEFAULT_MAX_COLS,
    tab_width: int = DEFAULT_TAB_WIDTH,
    continuation_marker: str = DEFAULT_CONTINUATION_MARKER,
    css_class: str = "code-block",
) -> str:
    """Format every ``<pre>...</pre>`` (including ``<pre><code>...</code></pre>``) in an XHTML fragment."""
    if not xhtml or "<pre" not in xhtml.lower():
        return xhtml

    def _replace_pre(match: re.Match[str]) -> str:
        pre_attrs = match.group("pre_attrs") or ""
        inner = match.group("inner") or ""
        lang = _extract_language(pre_attrs)

        code_match = _INNER_CODE_WRAPPER_RE.match(inner)
        if code_match:
            code_attrs = code_match.group("code_attrs") or ""
            lang = lang or _extract_language(code_attrs)
            raw_inner = code_match.group("code_inner")
        else:
            raw_inner = inner

        # Strip syntax-highlighting <span> tags if present, preserving exact text & newlines
        raw_inner = re.sub(r"<br\s*/?>", "\n", raw_inner, flags=re.IGNORECASE)
        plain = html.unescape(_HTML_TAG_STRIP_RE.sub("", raw_inner))
        return format_code_block(
            plain,
            language=lang,
            max_cols=max_cols,
            tab_width=tab_width,
            continuation_marker=continuation_marker,
            css_class=css_class,
        )

    return _PRE_BLOCK_RE.sub(_replace_pre, xhtml)
