"""Math rendering pipeline for Codeforces EDU Theory Book on Xteink X4 Classic.

Supports all Codeforces EDU and standard LaTeX math inputs:
- Codeforces inline ``$$$...$$$`` and display ``$$$$$$...$$$$$$``
- Standard display ``$$...$$`` and ``\\[...\\]``
- Standard inline ``\\(...\\)``
- Codeforces HTML ``.tex-span`` / ``.tex-formula`` / ``.math-tex`` / ``.katex``

Produces:
- **Inline math**: Rich, valid CrossPoint XHTML with italic variables (``<i>x</i>``),
  native ``<sup>`` / ``<sub>`` tags (never lossy Unicode sup/sub fallback), and crisp
  Unicode math/Greek/operator symbols guaranteed safe for E-Ink fonts.
- **Complex display math** (environments like ``aligned``, ``cases``, matrices, tall
  fractions, ``\\binom``, big operators with stacked bounds, multi-line formulas):
  Crisp 4-level grayscale E-Ink PNGs (<= 430px wide, pure #FFFFFF background, high-
  contrast black ink, deterministic content-hashed filename, clean Unicode alt text)
  rendered via a 2D TeX box-model SVG typesetter + ``rsvg-convert`` + ``magick``.
- **Simple display math**: Clean centered XHTML ``<div class="math-display">...</div>``
  with no unnecessary PNG bloat.
"""

from __future__ import annotations

import hashlib
import html
import re
import struct
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Iterable

try:
    from .image_processor import finalize_math_svg_to_png
except ImportError:  # pragma: no cover - direct script / sys.path import
    from image_processor import finalize_math_svg_to_png

DEFAULT_MAX_WIDTH_PX = 430
DEFAULT_IMG_SRC_PREFIX = "images/"
_RENDER_VERSION = "svg2d-v5"

# Blackboard bold Unicode mappings (all 100% verified in EduSerif per x4c_epub_spec.md §2.2)
_BLACKBOARD_MAP: dict[str, str] = {
    "N": "ℕ",
    "Z": "ℤ",
    "Q": "ℚ",
    "R": "ℝ",
    "C": "ℂ",
    "P": "ℙ",
}

# Unicode superscript/subscript maps used ONLY inside already-nested <sup>/<sub>
# (CrossPoint's <sup>/<sub> are mutually exclusive and do not stack: x4c_epub_spec.md §4.2)
_NESTED_SUP_MAP: dict[str, str] = {
    "0": "⁰",
    "1": "¹",
    "2": "²",
    "3": "³",
    "4": "⁴",
    "5": "⁵",
    "6": "⁶",
    "7": "⁷",
    "8": "⁸",
    "9": "⁹",
    "+": "⁺",
    "-": "⁻",
    "−": "⁻",
    "=": "⁼",
    "(": "⁽",
    ")": "⁾",
    "n": "ⁿ",
    "i": "ⁱ",
}
_NESTED_SUB_MAP: dict[str, str] = {
    "0": "₀",
    "1": "₁",
    "2": "₂",
    "3": "₃",
    "4": "₄",
    "5": "₅",
    "6": "₆",
    "7": "₇",
    "8": "₈",
    "9": "₉",
    "+": "₊",
    "-": "₋",
    "−": "₋",
    "=": "₌",
    "(": "₍",
    ")": "₎",
    "a": "ₐ",
    "e": "ₑ",
    "h": "ₕ",
    "i": "ᵢ",
    "j": "ⱼ",
    "k": "ₖ",
    "l": "ₗ",
    "m": "ₘ",
    "n": "ₙ",
    "o": "ₒ",
    "p": "ₚ",
    "r": "ᵣ",
    "s": "ₛ",
    "t": "ₜ",
    "u": "ᵤ",
    "v": "ᵥ",
    "x": "ₓ",
}

# Stray Unicode symbols in prose outside math that built-in NotoSans lacks
# (Greek 0370-03FF, Floor/Ceil 2308-230B, Angle/Double brackets 27E6-27EB,
#  Blackboard bold ℕℤℚℝℂℙ, Slanted inequalities ⩽⩾, Long arrows 27F5-27FF)
_PROSE_SYM_RE = re.compile(
    r"([\u0370-\u03ff\u2308-\u230b\u27e6-\u27eb\u27f5-\u27ff\u2a7d-\u2a80ℕℤℚℝℂℙℓ№]+)"
)

# ---------------------------------------------------------------------------
# Symbol & Command Tables
# ---------------------------------------------------------------------------

# Lowercase Greek letters (italicized in standard math typography)
_GREEK_LOWER: dict[str, str] = {
    "alpha": "α",
    "beta": "β",
    "gamma": "γ",
    "delta": "δ",
    "epsilon": "ε",
    "varepsilon": "ε",
    "zeta": "ζ",
    "eta": "η",
    "theta": "θ",
    "vartheta": "θ",
    "iota": "ι",
    "kappa": "κ",
    "lambda": "λ",
    "mu": "μ",
    "nu": "ν",
    "xi": "ξ",
    "pi": "π",
    "varpi": "π",
    "rho": "ρ",
    "varrho": "ρ",
    "sigma": "σ",
    "varsigma": "ς",
    "tau": "τ",
    "upsilon": "υ",
    "phi": "φ",
    "varphi": "φ",
    "chi": "χ",
    "psi": "ψ",
    "omega": "ω",
}

# Uppercase Greek letters (upright in standard math typography)
_GREEK_UPPER: dict[str, str] = {
    "Gamma": "Γ",
    "Delta": "Δ",
    "Theta": "Θ",
    "Lambda": "Λ",
    "Xi": "Ξ",
    "Pi": "Π",
    "Sigma": "Σ",
    "Upsilon": "Υ",
    "Phi": "Φ",
    "Psi": "Ψ",
    "Omega": "Ω",
}

# Relational symbols (padded with spaces in top-level math)
_REL_SYMBOLS: dict[str, str] = {
    "le": "≤",
    "leq": "≤",
    "leqslant": "≤",
    "ge": "≥",
    "geq": "≥",
    "geqslant": "≥",
    "ne": "≠",
    "neq": "≠",
    "lt": "<",
    "gt": ">",
    "approx": "≈",
    "equiv": "≡",
    "sim": "∼",
    "simeq": "≃",
    "cong": "≅",
    "propto": "∝",
    "ll": "≪",
    "gg": "≫",
    "mid": "∣",
    "nmid": "∤",
    "parallel": "∥",
    "perp": "⊥",
    "in": "∈",
    "notin": "∉",
    "ni": "∋",
    "owns": "∋",
    "subset": "⊂",
    "subseteq": "⊆",
    "supset": "⊃",
    "supseteq": "⊇",
    "subsetneq": "⊂",
    "supsetneq": "⊃",
    "to": "→",
    "rightarrow": "→",
    "longrightarrow": "→",
    "gets": "←",
    "leftarrow": "←",
    "longleftarrow": "←",
    "leftrightarrow": "↔",
    "longleftrightarrow": "↔",
    "iff": "⇔",
    "implies": "⇒",
    "impliedby": "⇐",
    "Rightarrow": "⇒",
    "Longrightarrow": "⇒",
    "Leftarrow": "⇐",
    "Longleftarrow": "⇐",
    "Leftrightarrow": "⇔",
    "Longleftrightarrow": "⇔",
    "mapsto": "↦",
    "longmapsto": "↦",
    "uparrow": "↑",
    "downarrow": "↓",
    "updownarrow": "↕",
    "Uparrow": "⇑",
    "Downarrow": "⇓",
    "nearrow": "↗",
    "searrow": "↘",
    "swarrow": "↙",
    "nwarrow": "↖",
    "prec": "≺",
    "preceq": "≼",
    "succ": "≻",
    "succeq": "≽",
    "vdash": "⊢",
    "models": "⊨",
    "colon": ":",
}

# Binary operators (padded with spaces at top level, compact in scripts)
_BIN_SYMBOLS: dict[str, str] = {
    "times": "×",
    "cdot": "·",
    "centerdot": "·",
    "div": "÷",
    "pm": "±",
    "mp": "∓",
    "oplus": "⊕",
    "ominus": "⊖",
    "otimes": "⊗",
    "odot": "⊙",
    "circ": "∘",
    "bullet": "•",
    "star": "⋆",
    "ast": "∗",
    "setminus": "∖",
    "smallsetminus": "∖",
    "cup": "∪",
    "cap": "∩",
    "sqcup": "⊔",
    "sqcap": "⊓",
    "land": "∧",
    "wedge": "∧",
    "lor": "∨",
    "vee": "∨",
    "triangle": "△",
    "oplus": "⊕",
}

# Big operators (stack limits above/below in display mode)
_BIG_OPS: dict[str, str] = {
    "sum": "∑",
    "prod": "∏",
    "coprod": "∐",
    "bigcup": "⋃",
    "bigcap": "⋂",
    "bigvee": "⋁",
    "bigwedge": "⋀",
    "bigoplus": "⊕",
    "bigotimes": "⊗",
    "bigsqcup": "⊔",
    "int": "∫",
    "iint": "∬",
    "iiint": "∭",
    "oint": "∮",
}

# Ordinary math symbols (no extra surrounding binary spacing)
_ORD_SYMBOLS: dict[str, str] = {
    "infty": "∞",
    "partial": "∂",
    "nabla": "∇",
    "emptyset": "∅",
    "varnothing": "∅",
    "forall": "∀",
    "exists": "∃",
    "nexists": "∄",
    "lnot": "¬",
    "neg": "¬",
    "dots": "…",
    "ldots": "…",
    "cdots": "…",
    "dotsb": "…",
    "dotsc": "…",
    "dotsi": "…",
    "dotsm": "…",
    "dotso": "…",
    "vdots": "⋮",
    "ddots": "⋱",
    "prime": "′",
    "angle": "∠",
    "top": "⊤",
    "bot": "⊥",
    "ell": "l",
    "imath": "i",
    "jmath": "j",
    "hbar": "h",
    "dagger": "†",
    "ddagger": "‡",
    "checkmark": "✓",
    "square": "□",
    "blacksquare": "■",
    "qed": "□",
    "degree": "°",
    "therefore": "∴",
    "because": "∵",
    "vert": "|",
    "Vert": "‖",
    "backslash": "\\",
    "slash": "/",
    "lbrace": "{",
    "rbrace": "}",
    "lbrack": "[",
    "rbrack": "]",
}

# Opening and closing delimiters
_OPEN_DELIMS: dict[str, str] = {
    "lfloor": "⌊",
    "lceil": "⌈",
    "langle": "⟨",
    "lbrace": "{",
    "lbrack": "[",
}
_CLOSE_DELIMS: dict[str, str] = {
    "rfloor": "⌋",
    "rceil": "⌉",
    "rangle": "⟩",
    "rbrace": "}",
    "rbrack": "]",
}

# Named upright math functions
_MATH_FUNCTIONS: dict[str, tuple[str, bool]] = {
    # command -> (display_text, stacks_limits_in_display)
    "log": ("log", False),
    "ln": ("ln", False),
    "lg": ("lg", False),
    "exp": ("exp", False),
    "sin": ("sin", False),
    "cos": ("cos", False),
    "tan": ("tan", False),
    "cot": ("cot", False),
    "sec": ("sec", False),
    "csc": ("csc", False),
    "arcsin": ("arcsin", False),
    "arccos": ("arccos", False),
    "arctan": ("arctan", False),
    "sinh": ("sinh", False),
    "cosh": ("cosh", False),
    "tanh": ("tanh", False),
    "min": ("min", True),
    "max": ("max", True),
    "argmin": ("argmin", True),
    "argmax": ("argmax", True),
    "sup": ("sup", True),
    "inf": ("inf", True),
    "lim": ("lim", True),
    "limsup": ("lim sup", True),
    "liminf": ("lim inf", True),
    "gcd": ("gcd", True),
    "lcm": ("lcm", False),
    "deg": ("deg", False),
    "dim": ("dim", False),
    "det": ("det", True),
    "ker": ("ker", False),
    "hom": ("hom", False),
    "Pr": ("Pr", True),
    "arg": ("arg", False),
    "sgn": ("sgn", False),
    "xor": ("xor", False),
    "and": ("and", False),
    "or": ("or", False),
    "Re": ("Re", False),
    "Im": ("Im", False),
}

# \not + next command/char combinations
_NOT_COMBINATIONS: dict[str, str] = {
    "in": "∉",
    "=": "≠",
    "equiv": "≢",
    "subset": "⊄",
    "subseteq": "⊈",
    "supset": "⊅",
    "supseteq": "⊉",
    "le": "≰",
    "leq": "≰",
    "ge": "≱",
    "geq": "≱",
    "sim": "≁",
    "approx": "≉",
    "mid": "∤",
}

# Spacing commands
_SPACE_CMDS: dict[str, str] = {
    ",": "thin",
    ":": "med",
    ";": "med",
    "!": "neg",
    " ": "normal",
    "thinspace": "thin",
    "enspace": "en",
    "quad": "quad",
    "qquad": "qquad",
    "space": "normal",
    "medspace": "med",
    "thickspace": "med",
    "negthinspace": "neg",
}

# Sizing/layout commands that take no brace argument and can be ignored
_NOOP_CMDS = frozenset(
    {
        "displaystyle",
        "textstyle",
        "scriptstyle",
        "scriptscriptstyle",
        "limits",
        "nolimits",
        "big",
        "Big",
        "bigg",
        "Bigg",
        "bigl",
        "bigr",
        "Bigl",
        "Bigr",
        "biggl",
        "biggr",
        "Biggl",
        "Biggr",
        "bigm",
        "Bigm",
        "biggm",
        "Biggm",
        "mathord",
        "mathbin",
        "mathrel",
        "mathopen",
        "mathclose",
        "mathpunct",
        "mathinner",
        "nonumber",
        "notag",
        "allowbreak",
        "linebreak",
        "nolinebreak",
        "centering",
        "hfill",
        "vfill",
        "strut",
        "mathstrut",
        "relax",
        "protect",
        "tiny",
        "scriptsize",
        "footnotesize",
        "small",
        "normalsize",
        "large",
        "Large",
        "LARGE",
        "huge",
        "Huge",
    }
)

# Commands that consume 1 brace argument to discard cleanly (never leak {arg})
_DISCARD_ONE_ARG_CMDS = frozenset(
    {
        "color",
        "label",
        "hspace",
        "vspace",
        "kern",
        "mkern",
        "mskip",
        "hskip",
        "phantom",
        "hphantom",
        "vphantom",
        "smash",
        "tag",
        "eqref",
        "ref",
        "raisebox",
    }
)

# Text/font wrapper commands -> style
_STYLE_CMDS: dict[str, str] = {
    "text": "text",
    "textrm": "text",
    "mbox": "text",
    "hbox": "text",
    "textup": "text",
    "textnormal": "text",
    "mathrm": "rm",
    "mathsf": "rm",
    "mathbf": "bf",
    "textbf": "bf",
    "boldsymbol": "bf",
    "bm": "bf",
    "pmb": "bf",
    "mathit": "it",
    "textit": "it",
    "emph": "it",
    "mathtt": "tt",
    "texttt": "tt",
    "mathbb": "bb",
    "mathcal": "cal",
    "mathscr": "cal",
    "mathfrak": "rm",
    "operatorname": "opname",
}

_ACCENT_CMDS = frozenset(
    {
        "overline",
        "underline",
        "bar",
        "hat",
        "widehat",
        "tilde",
        "widetilde",
        "vec",
        "dot",
        "ddot",
        "overbrace",
        "underbrace",
        "overrightarrow",
        "overleftarrow",
    }
)

_MATRIX_ENVS: dict[str, tuple[str, str]] = {
    "matrix": ("", ""),
    "smallmatrix": ("", ""),
    "pmatrix": ("(", ")"),
    "bmatrix": ("[", "]"),
    "Bmatrix": ("{", "}"),
    "vmatrix": ("|", "|"),
    "Vmatrix": ("‖", "‖"),
    "array": ("", ""),
}

_ALIGN_ENVS = frozenset(
    {"aligned", "align", "align*", "split", "eqnarray", "eqnarray*", "alignedat", "flalign", "flalign*"}
)
_GATHER_ENVS = frozenset({"gather", "gather*", "gathered", "multline", "multline*"})
_CASES_ENVS = frozenset({"cases", "dcases", "rcases", "cases*"})
_ALL_COMPLEX_ENVS = frozenset(_MATRIX_ENVS) | _ALIGN_ENVS | _GATHER_ENVS | _CASES_ENVS

# Upright multi-letter identifiers that shouldn't be split into single italic chars
_UPRIGHT_WORDS = frozenset(
    {
        "log",
        "ln",
        "lg",
        "exp",
        "sin",
        "cos",
        "tan",
        "cot",
        "min",
        "max",
        "gcd",
        "lcm",
        "mod",
        "xor",
        "and",
        "or",
        "not",
        "inf",
        "sup",
        "lim",
        "det",
        "deg",
        "dim",
        "arg",
        "true",
        "false",
        "null",
        "nil",
    }
)


# ---------------------------------------------------------------------------
# AST Node Definitions
# ---------------------------------------------------------------------------


@dataclass
class MathNode:
    pass


@dataclass
class GroupNode(MathNode):
    children: list[MathNode] = field(default_factory=list)


@dataclass
class TextNode(MathNode):
    text: str
    style: str = "math"  # math, rm, bf, it, tt, bb, cal, text, opname, num, punct, open, close, bin, rel


@dataclass
class SymbolNode(MathNode):
    cmd: str
    char: str
    category: str  # greek_lower, greek_upper, rel, bin, bigop, ord, open, close
    limits: bool = False


@dataclass
class SpaceNode(MathNode):
    kind: str  # thin, med, normal, en, quad, qquad, neg


@dataclass
class ScriptNode(MathNode):
    base: MathNode
    sub: MathNode | None = None
    sup: MathNode | None = None
    limits: bool = False


@dataclass
class FracNode(MathNode):
    num: MathNode
    den: MathNode
    style: str = "frac"  # frac, dfrac, tfrac


@dataclass
class BinomNode(MathNode):
    top: MathNode
    bottom: MathNode


@dataclass
class SqrtNode(MathNode):
    radicand: MathNode
    degree: MathNode | None = None


@dataclass
class AccentNode(MathNode):
    kind: str  # overline, underline, bar, hat, widehat, tilde, widetilde, vec, dot, ddot, overbrace, underbrace
    base: MathNode


@dataclass
class DelimNode(MathNode):
    left: str
    right: str
    body: MathNode


@dataclass
class EnvNode(MathNode):
    env: str
    rows: list[list[MathNode]]


@dataclass
class StackNode(MathNode):
    main: MathNode
    top: MathNode | None = None
    bottom: MathNode | None = None


@dataclass
class ModNode(MathNode):
    kind: str  # bmod, pmod, pod, mod
    arg: MathNode | None = None


# ---------------------------------------------------------------------------
# Recursive-Descent LaTeX Parser
# ---------------------------------------------------------------------------

_STRIP_OUTER_DELIMS: list[tuple[str, str]] = [
    ("$$$$$$", "$$$$$$"),
    ("$$$", "$$$"),
    ("$$", "$$"),
    ("\\[", "\\]"),
    ("\\(", "\\)"),
]


def _strip_outer_delimiters(raw: str) -> str:
    s = raw.strip()
    for left, right in _STRIP_OUTER_DELIMS:
        if s.startswith(left) and s.endswith(right) and len(s) >= len(left) + len(right):
            return s[len(left) : len(s) - len(right)].strip()
    return s


def _strip_latex_comments(text: str) -> str:
    """Remove unescaped % comments up to end of line."""
    if "%" not in text:
        return text
    lines: list[str] = []
    for line in text.split("\n"):
        i = 0
        n = len(line)
        cut = n
        while i < n:
            if line[i] == "\\":
                i += 2
                continue
            if line[i] == "%":
                cut = i
                break
            i += 1
        lines.append(line[:cut])
    return "\n".join(lines)


class _LatexParser:
    def __init__(self, src: str) -> None:
        self.src = src
        self.n = len(src)
        self.pos = 0

    def _skip_ws(self) -> None:
        while self.pos < self.n and self.src[self.pos] in " \t\r\n":
            self.pos += 1

    def _peek(self, offset: int = 0) -> str:
        idx = self.pos + offset
        return self.src[idx] if 0 <= idx < self.n else ""

    def _read_command_name(self) -> str:
        """Read command name right after a backslash."""
        if self.pos >= self.n:
            return ""
        ch = self.src[self.pos]
        if not ch.isalpha():
            self.pos += 1
            return ch
        start = self.pos
        while self.pos < self.n and self.src[self.pos].isalpha():
            self.pos += 1
        cmd = self.src[start : self.pos]
        # Consume trailing star on e.g. \operatorname*
        if cmd == "operatorname" and self.pos < self.n and self.src[self.pos] == "*":
            self.pos += 1
            return "operatorname*"
        return cmd

    def _read_braced_raw(self) -> str:
        """Read raw string inside `{...}` (or a single token if unbraced)."""
        self._skip_ws()
        if self.pos >= self.n:
            return ""
        if self.src[self.pos] != "{":
            if self.src[self.pos] == "\\":
                start = self.pos
                self.pos += 1
                self._read_command_name()
                return self.src[start : self.pos]
            ch = self.src[self.pos]
            self.pos += 1
            return ch
        self.pos += 1  # consume '{'
        start = self.pos
        depth = 1
        while self.pos < self.n and depth > 0:
            ch = self.src[self.pos]
            if ch == "\\" and self.pos + 1 < self.n:
                self.pos += 2
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    res = self.src[start : self.pos]
                    self.pos += 1
                    return res
            self.pos += 1
        return self.src[start : self.pos]

    def _read_optional_bracket_raw(self) -> str | None:
        save = self.pos
        self._skip_ws()
        if self.pos >= self.n or self.src[self.pos] != "[":
            self.pos = save
            return None
        self.pos += 1
        start = self.pos
        depth = 0
        while self.pos < self.n:
            ch = self.src[self.pos]
            if ch == "\\" and self.pos + 1 < self.n:
                self.pos += 2
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth = max(0, depth - 1)
            elif ch == "]" and depth == 0:
                res = self.src[start : self.pos]
                self.pos += 1
                return res
            self.pos += 1
        self.pos = save
        return None

    def _read_delimiter(self) -> str:
        """Read a delimiter token following \\left or \\right."""
        self._skip_ws()
        if self.pos >= self.n:
            return ""
        ch = self.src[self.pos]
        if ch == ".":
            self.pos += 1
            return ""
        if ch in "()[]|/":
            self.pos += 1
            return ch
        if ch == "<":
            self.pos += 1
            return "⟨"
        if ch == ">":
            self.pos += 1
            return "⟩"
        if ch == "\\":
            self.pos += 1
            cmd = self._read_command_name()
            if cmd in ("{", "lbrace"):
                return "{"
            if cmd in ("}", "rbrace"):
                return "}"
            if cmd in ("|", "Vert"):
                return "‖"
            if cmd == "vert":
                return "|"
            if cmd in _OPEN_DELIMS:
                return _OPEN_DELIMS[cmd]
            if cmd in _CLOSE_DELIMS:
                return _CLOSE_DELIMS[cmd]
            if cmd == "backslash":
                return "\\"
            return ""
        return ""

    def _parse_arg(self) -> MathNode:
        """Parse a single LaTeX argument (`{...}` or single atom)."""
        self._skip_ws()
        if self.pos >= self.n:
            return GroupNode([])
        if self.src[self.pos] == "{":
            self.pos += 1
            node = self.parse_sequence(stop_on_rbrace=True)
            if self.pos < self.n and self.src[self.pos] == "}":
                self.pos += 1
            return node
        atom = self._parse_atom(in_arg=True)
        return atom if atom is not None else GroupNode([])

    def _parse_text_arg(self, style: str) -> MathNode:
        """Parse a text-mode argument like \\text{если $i = 0$}, preserving spaces."""
        raw = self._read_braced_raw()
        if not raw:
            return GroupNode([])
        # Unescape simple LaTeX text escapes and handle embedded $...$ math inside \text{...}
        parts: list[MathNode] = []
        i = 0
        m = len(raw)
        buf: list[str] = []

        def flush_buf() -> None:
            if buf:
                parts.append(TextNode("".join(buf), style=style))
                buf.clear()

        while i < m:
            ch = raw[i]
            if ch == "$" and (i == 0 or raw[i - 1] != "\\"):
                # Embedded math inside \text{...}
                end = i + 1
                while end < m:
                    if raw[end] == "$" and raw[end - 1] != "\\":
                        break
                    end += 1
                if end < m and end > i + 1:
                    flush_buf()
                    inner_ast = parse_latex_math(raw[i + 1 : end])
                    parts.append(inner_ast)
                    i = end + 1
                    continue
            if ch == "\\" and i + 1 < m:
                nxt = raw[i + 1]
                if nxt in ("{", "}", "%", "$", "_", "#", "&"):
                    buf.append(nxt)
                    i += 2
                    continue
                if nxt in (",", ";", ":", " "):
                    buf.append(" ")
                    i += 2
                    continue
                if nxt == "!":
                    i += 2
                    continue
                # Command inside \text{...} (e.g. \text{\textbf{...}} or \text{\le})
                j = i + 1
                while j < m and raw[j].isalpha():
                    j += 1
                cmd = raw[i + 1 : j]
                if cmd in _GREEK_LOWER:
                    buf.append(_GREEK_LOWER[cmd])
                    i = j
                    continue
                if cmd in _GREEK_UPPER:
                    buf.append(_GREEK_UPPER[cmd])
                    i = j
                    continue
                if cmd in _REL_SYMBOLS:
                    buf.append(_REL_SYMBOLS[cmd])
                    i = j
                    continue
                if cmd in _BIN_SYMBOLS:
                    buf.append(_BIN_SYMBOLS[cmd])
                    i = j
                    continue
                if cmd in _ORD_SYMBOLS:
                    buf.append(_ORD_SYMBOLS[cmd])
                    i = j
                    continue
                if cmd in ("quad", "qquad"):
                    buf.append("  " if cmd == "qquad" else " ")
                    i = j
                    continue
                # Text formatting command inside \text
                if cmd in ("textbf", "textit", "texttt", "textrm", "text", "emph"):
                    sub_parser = _LatexParser(raw[j:])
                    sub_raw = sub_parser._read_braced_raw()
                    sub_style = {
                        "textbf": "bf",
                        "textit": "it",
                        "emph": "it",
                        "texttt": "tt",
                    }.get(cmd, style)
                    flush_buf()
                    parts.append(TextNode(sub_raw, style=sub_style))
                    i = j + sub_parser.pos
                    continue
                i = j
                continue
            if ch == "~":
                buf.append(" ")
                i += 1
                continue
            if ch in "{}":
                i += 1
                continue
            buf.append(ch)
            i += 1

        flush_buf()
        if len(parts) == 1:
            return parts[0]
        return GroupNode(parts)

    def _parse_env_body(self, env_name: str) -> EnvNode:
        # Consume column specification argument for \begin{array}{lcc}
        if env_name in ("array", "alignedat"):
            self._read_braced_raw()

        rows: list[list[MathNode]] = []
        current_row: list[MathNode] = []

        while self.pos < self.n:
            cell = self.parse_sequence(stop_on_env_end=env_name, stop_on_cell=True, stop_on_row=True)
            current_row.append(cell)

            if self.pos >= self.n:
                break

            if self.src[self.pos] == "&":
                self.pos += 1
                continue

            if self.src.startswith("\\\\", self.pos):
                self.pos += 2
                if self.pos < self.n and self.src[self.pos] == "*":
                    self.pos += 1
                self._read_optional_bracket_raw()  # e.g. \\[6pt]
                rows.append(current_row)
                current_row = []
                continue

            if self._looking_at_end_env(env_name):
                self._consume_end_env()
                break

            # Safety advance in malformed input
            break

        if current_row and not (len(current_row) == 1 and _is_empty_node(current_row[0])):
            rows.append(current_row)
        elif not rows:
            rows.append([GroupNode([])])

        return EnvNode(env=env_name, rows=rows)

    def _looking_at_end_env(self, env_name: str | None = None) -> bool:
        if not self.src.startswith("\\end", self.pos):
            return False
        after = self.pos + 4
        if after < self.n and self.src[after].isalpha():
            return False
        if env_name is None:
            return True
        tmp = _LatexParser(self.src[after:])
        found = tmp._read_braced_raw().strip()
        return found == env_name

    def _consume_end_env(self) -> str:
        if self.src.startswith("\\end", self.pos):
            self.pos += 4
            return self._read_braced_raw().strip()
        return ""

    def _looking_at_right(self) -> bool:
        if not self.src.startswith("\\right", self.pos):
            return False
        after = self.pos + 6
        return after >= self.n or not self.src[after].isalpha()

    def _looking_at_infix(self) -> str | None:
        for kw in ("\\over", "\\choose", "\\atop"):
            if self.src.startswith(kw, self.pos):
                after = self.pos + len(kw)
                if after >= self.n or not self.src[after].isalpha():
                    return kw[1:]
        return None

    def parse_sequence(
        self,
        *,
        stop_on_rbrace: bool = False,
        stop_on_right: bool = False,
        stop_on_env_end: str | None = None,
        stop_on_cell: bool = False,
        stop_on_row: bool = False,
        allow_top_level_rows: bool = False,
    ) -> MathNode:
        nodes: list[MathNode] = []
        infix_op: str | None = None
        infix_left: list[MathNode] | None = None
        top_rows: list[list[MathNode]] | None = None

        while self.pos < self.n:
            self._skip_ws()
            if self.pos >= self.n:
                break

            ch = self.src[self.pos]
            if stop_on_rbrace and ch == "}":
                break
            if stop_on_cell and ch == "&":
                break
            if self.src.startswith("\\\\", self.pos):
                if stop_on_row:
                    break
                if allow_top_level_rows:
                    self.pos += 2
                    if self.pos < self.n and self.src[self.pos] == "*":
                        self.pos += 1
                    self._read_optional_bracket_raw()
                    if top_rows is None:
                        top_rows = []
                    top_rows.append([_simplify_group(nodes)])
                    nodes = []
                    continue
                # Inside inline/nested group, treat \\ as space/line break
                self.pos += 2
                self._read_optional_bracket_raw()
                nodes.append(SpaceNode("quad"))
                continue
            if stop_on_right and self._looking_at_right():
                break
            if stop_on_env_end is not None and self._looking_at_end_env(stop_on_env_end):
                break

            # Infix TeX commands: {a \over b}, {n \choose k}
            if infix_op is None:
                found_infix = self._looking_at_infix()
                if found_infix is not None:
                    self.pos += len(found_infix) + 1
                    infix_op = found_infix
                    infix_left = nodes
                    nodes = []
                    continue

            atom = self._parse_atom_with_scripts()
            if atom is not None:
                nodes.append(atom)

        if infix_op is not None and infix_left is not None:
            left_node = _simplify_group(infix_left)
            right_node = _simplify_group(nodes)
            if infix_op == "over":
                return FracNode(num=left_node, den=right_node, style="frac")
            if infix_op == "choose":
                return BinomNode(top=left_node, bottom=right_node)
            return StackNode(main=left_node, bottom=right_node)

        if top_rows is not None:
            if nodes:
                top_rows.append([_simplify_group(nodes)])
            return EnvNode(env="gather", rows=top_rows)

        return _simplify_group(nodes)

    def _parse_atom_with_scripts(self) -> MathNode | None:
        base = self._parse_atom(in_arg=False)
        if base is None:
            return None

        sub: MathNode | None = None
        sup: MathNode | None = None
        limits = (isinstance(base, SymbolNode) and base.limits) or (
            isinstance(base, TextNode) and base.style == "opname" and base.text in ("min", "max", "lim", "inf", "sup", "gcd", "argmin", "argmax", "lim sup", "lim inf", "Pr", "det")
        )
        explicit_limits: bool | None = None

        while True:
            save = self.pos
            self._skip_ws()
            if self.pos >= self.n:
                self.pos = save
                break
            # Handle \limits and \nolimits right after operator
            if self.src.startswith("\\limits", self.pos) and (
                self.pos + 7 >= self.n or not self.src[self.pos + 7].isalpha()
            ):
                self.pos += 7
                explicit_limits = True
                continue
            if self.src.startswith("\\nolimits", self.pos) and (
                self.pos + 9 >= self.n or not self.src[self.pos + 9].isalpha()
            ):
                self.pos += 9
                explicit_limits = False
                continue

            ch = self.src[self.pos]
            if ch == "'":
                primes = []
                while self.pos < self.n and self.src[self.pos] == "'":
                    primes.append("′")
                    self.pos += 1
                prime_str = "″" if len(primes) == 2 else "".join(primes)
                prime_node = TextNode(prime_str, style="punct")
                if sup is None:
                    sup = prime_node
                else:
                    sup = GroupNode([sup, prime_node])
                continue
            if ch == "_":
                self.pos += 1
                sub_node = self._parse_arg()
                sub = sub_node if sub is None else GroupNode([sub, sub_node])
                continue
            if ch == "^":
                self.pos += 1
                sup_node = self._parse_arg()
                sup = sup_node if sup is None else GroupNode([sup, sup_node])
                continue
            self.pos = save
            break

        if sub is not None or sup is not None:
            final_limits = limits if explicit_limits is None else explicit_limits
            # Special case: \underbrace{...}_{...} and \overbrace{...}^{...}
            if isinstance(base, AccentNode) and base.kind in ("underbrace", "overbrace"):
                final_limits = True
            return ScriptNode(base=base, sub=sub, sup=sup, limits=final_limits)
        return base

    def _parse_atom(self, *, in_arg: bool) -> MathNode | None:
        self._skip_ws()
        if self.pos >= self.n:
            return None

        ch = self.src[self.pos]

        # Stray closing brace outside group
        if ch == "}":
            self.pos += 1
            return None

        # Grouping `{...}`
        if ch == "{":
            self.pos += 1
            inner = self.parse_sequence(stop_on_rbrace=True)
            if self.pos < self.n and self.src[self.pos] == "}":
                self.pos += 1
            return inner

        # Leading script with empty base (e.g. `{}_n C_k` or `^2`)
        if ch in ("_", "^"):
            return TextNode("", style="rm")

        # Non-breaking space `~`
        if ch == "~":
            self.pos += 1
            return SpaceNode("normal")

        # Escaped command `\`
        if ch == "\\":
            self.pos += 1
            cmd = self._read_command_name()
            return self._handle_command(cmd)

        # Standalone prime (e.g. `f'` handled by scripts, but stray `'`)
        if ch == "'":
            self.pos += 1
            return TextNode("′", style="punct")

        # Digits (group contiguous digits, or single digit if reading an unbraced script arg like a_12 -> a_1 2!)
        if ch.isdigit():
            if in_arg:
                self.pos += 1
                return TextNode(ch, style="num")
            start = self.pos
            while self.pos < self.n and self.src[self.pos].isdigit():
                self.pos += 1
            # Consume decimal dot if followed by digits (e.g. 1.5, 0.01)
            if self.pos + 1 < self.n and self.src[self.pos] == "." and self.src[self.pos + 1].isdigit():
                self.pos += 1
                while self.pos < self.n and self.src[self.pos].isdigit():
                    self.pos += 1
            return TextNode(self.src[start : self.pos], style="num")

        # ASCII / Cyrillic / Unicode letters
        if ch.isalpha():
            self.pos += 1
            # Non-ASCII letters (e.g. Cyrillic inside bare math) stay upright text
            if ord(ch) > 127:
                # Check if Greek letter pasted directly as Unicode
                if ch in _GREEK_LOWER.values():
                    return SymbolNode(cmd="", char=ch, category="greek_lower")
                if ch in _GREEK_UPPER.values():
                    return SymbolNode(cmd="", char=ch, category="greek_upper")
                return TextNode(ch, style="text")
            return TextNode(ch, style="math")

        # Standard ASCII operators, relations, delimiters, punctuation
        self.pos += 1
        if ch == "-":
            return TextNode("−", style="bin")
        if ch == "+":
            return TextNode("+", style="bin")
        if ch == "*":
            return TextNode("∗", style="bin")
        if ch in ("=", "<", ">"):
            return TextNode(ch, style="rel")
        if ch in ("(", "["):
            return TextNode(ch, style="open")
        if ch in (")", "]"):
            return TextNode(ch, style="close")
        if ch in (",", ";", ":", "!", "?", "."):
            return TextNode(ch, style="punct")
        if ch == "|":
            return TextNode("|", style="ord")
        if ch == "/":
            return TextNode("/", style="ord")
        if ch == "&":
            return SpaceNode("quad")
        # Pass through any pre-existing Unicode math symbols
        if ch in ("≤", "≥", "≠", "≈", "≡", "∈", "∉", "⊂", "⊆", "⊃", "⊇", "→", "←", "↔", "⇒", "⇐", "⇔"):
            return SymbolNode(cmd="", char=ch, category="rel")
        if ch in ("×", "·", "±", "∓", "÷", "∪", "∩", "⊕", "−"):
            return SymbolNode(cmd="", char=ch, category="bin")
        if ch in ("∑", "∏", "∫", "⋃", "⋂"):
            return SymbolNode(cmd="", char=ch, category="bigop", limits=(ch != "∫"))
        return TextNode(ch, style="ord")

    def _handle_command(self, cmd: str) -> MathNode | None:
        if not cmd:
            return None

        # Escaped literal punctuation
        if cmd in ("{", "}"):
            return TextNode(cmd, style="open" if cmd == "{" else "close")
        if cmd in ("%", "$", "_", "#", "&"):
            return TextNode(cmd, style="rm")
        if cmd == "|":
            return SymbolNode(cmd="|", char="‖", category="ord")

        # Spaces
        if cmd in _SPACE_CMDS:
            return SpaceNode(_SPACE_CMDS[cmd])

        # Ignorable sizing / layout directives
        if cmd in _NOOP_CMDS:
            return None

        # Commands whose single argument should be discarded
        if cmd in _DISCARD_ONE_ARG_CMDS:
            self._read_braced_raw()
            return None

        if cmd == "textcolor":
            self._read_braced_raw()  # color name
            return self._parse_arg()

        if cmd == "rule":
            self._read_optional_bracket_raw()
            self._read_braced_raw()
            self._read_braced_raw()
            return None

        # \not negation lookahead
        if cmd == "not":
            self._skip_ws()
            if self.pos < self.n:
                if self.src[self.pos] == "\\":
                    save = self.pos
                    self.pos += 1
                    nxt_cmd = self._read_command_name()
                    if nxt_cmd in _NOT_COMBINATIONS:
                        return SymbolNode(cmd=f"not{nxt_cmd}", char=_NOT_COMBINATIONS[nxt_cmd], category="rel")
                    self.pos = save
                elif self.src[self.pos] in _NOT_COMBINATIONS:
                    sym = _NOT_COMBINATIONS[self.src[self.pos]]
                    self.pos += 1
                    return SymbolNode(cmd="not", char=sym, category="rel")
            return SymbolNode(cmd="not", char="¬", category="ord")

        # Environments
        if cmd == "begin":
            env_name = self._read_braced_raw().strip()
            return self._parse_env_body(env_name)
        if cmd == "end":
            self._read_braced_raw()
            return None

        # Stretchy delimiters \left ... \right
        if cmd == "left":
            left_d = self._read_delimiter()
            body = self.parse_sequence(stop_on_right=True)
            right_d = ""
            if self._looking_at_right():
                self.pos += 6
                right_d = self._read_delimiter()
            return DelimNode(left=left_d, right=right_d, body=body)
        if cmd == "right":
            d = self._read_delimiter()
            return TextNode(d, style="close") if d else None

        # Fractions
        if cmd in ("frac", "dfrac", "tfrac", "cfrac"):
            num = self._parse_arg()
            den = self._parse_arg()
            return FracNode(num=num, den=den, style=cmd)

        # Binomials
        if cmd in ("binom", "dbinom", "tbinom"):
            top = self._parse_arg()
            bottom = self._parse_arg()
            return BinomNode(top=top, bottom=bottom)

        # Roots
        if cmd == "sqrt":
            deg_raw = self._read_optional_bracket_raw()
            deg = parse_latex_math(deg_raw) if deg_raw is not None else None
            rad = self._parse_arg()
            return SqrtNode(radicand=rad, degree=deg)

        # Modulo operators
        if cmd == "bmod":
            return ModNode(kind="bmod")
        if cmd in ("pmod", "pod"):
            arg = self._parse_arg()
            return ModNode(kind=cmd, arg=arg)
        if cmd == "mod":
            # \mod may be followed by an explicit arg or used standalone like `a \mod b`
            save = self.pos
            self._skip_ws()
            if self.pos < self.n and self.src[self.pos] == "{":
                arg = self._parse_arg()
                return ModNode(kind="mod", arg=arg)
            self.pos = save
            return ModNode(kind="bmod")

        # Stacked annotations
        if cmd in ("overset", "stackrel"):
            top = self._parse_arg()
            main = self._parse_arg()
            return StackNode(main=main, top=top)
        if cmd == "underset":
            bot = self._parse_arg()
            main = self._parse_arg()
            return StackNode(main=main, bottom=bot)
        if cmd == "substack":
            raw = self._read_braced_raw()
            sub_rows = [[parse_latex_math(part)] for part in re.split(r"\\\\", raw) if part.strip()]
            return EnvNode(env="substack", rows=sub_rows or [[GroupNode([])]])

        # Accents / bars
        if cmd in _ACCENT_CMDS:
            arg = self._parse_arg()
            return AccentNode(kind=cmd, base=arg)

        # Text / Font style wrappers
        if cmd == "operatorname*":
            raw = self._read_braced_raw().strip()
            return SymbolNode(cmd=cmd, char=raw, category="bigop_word", limits=True)
        if cmd in _STYLE_CMDS:
            style = _STYLE_CMDS[cmd]
            if style in ("text", "opname"):
                return self._parse_text_arg(style)
            arg = self._parse_arg()
            return _apply_style_to_node(arg, style)

        # Named functions
        if cmd in _MATH_FUNCTIONS:
            fn_text, stacks = _MATH_FUNCTIONS[cmd]
            return TextNode(fn_text, style="opname")

        # Greek & Symbol tables
        if cmd in _GREEK_LOWER:
            return SymbolNode(cmd=cmd, char=_GREEK_LOWER[cmd], category="greek_lower")
        if cmd in _GREEK_UPPER:
            return SymbolNode(cmd=cmd, char=_GREEK_UPPER[cmd], category="greek_upper")
        if cmd in _REL_SYMBOLS:
            return SymbolNode(cmd=cmd, char=_REL_SYMBOLS[cmd], category="rel")
        if cmd in _BIN_SYMBOLS:
            return SymbolNode(cmd=cmd, char=_BIN_SYMBOLS[cmd], category="bin")
        if cmd in _BIG_OPS:
            return SymbolNode(cmd=cmd, char=_BIG_OPS[cmd], category="bigop", limits=cmd not in ("int", "iint", "iiint", "oint"))
        if cmd in _ORD_SYMBOLS:
            return SymbolNode(cmd=cmd, char=_ORD_SYMBOLS[cmd], category="ord")
        if cmd in _OPEN_DELIMS:
            return SymbolNode(cmd=cmd, char=_OPEN_DELIMS[cmd], category="open")
        if cmd in _CLOSE_DELIMS:
            return SymbolNode(cmd=cmd, char=_CLOSE_DELIMS[cmd], category="close")

        # Fallback for unknown commands: never leak a raw backslash!
        return TextNode(cmd, style="rm")


def _is_empty_node(node: MathNode) -> bool:
    if isinstance(node, GroupNode):
        return all(_is_empty_node(c) for c in node.children)
    if isinstance(node, TextNode):
        return node.text == ""
    return False


def _simplify_group(nodes: list[MathNode]) -> MathNode:
    flat: list[MathNode] = []
    for n in nodes:
        if isinstance(n, GroupNode):
            flat.extend(n.children)
        else:
            flat.append(n)
    if len(flat) == 1:
        return flat[0]
    return GroupNode(flat)


def _apply_style_to_node(node: MathNode, style: str) -> MathNode:
    if isinstance(node, TextNode):
        if node.style in ("math", "rm", "it", "bf", "tt", "bb", "cal", "text"):
            return TextNode(node.text, style=style)
        return node
    if isinstance(node, GroupNode):
        return GroupNode([_apply_style_to_node(c, style) for c in node.children])
    if isinstance(node, ScriptNode):
        return ScriptNode(
            base=_apply_style_to_node(node.base, style),
            sub=node.sub,
            sup=node.sup,
            limits=node.limits,
        )
    return node


def parse_latex_math(latex: str, *, allow_top_level_rows: bool = False) -> MathNode:
    """Parse a LaTeX math string into a structured ``MathNode`` AST."""
    cleaned = _strip_latex_comments(_strip_outer_delimiters(html.unescape(latex or "")))
    parser = _LatexParser(cleaned)
    return parser.parse_sequence(allow_top_level_rows=allow_top_level_rows)


# ---------------------------------------------------------------------------
# AST Helpers for Inline Spacing & Parenthesization
# ---------------------------------------------------------------------------


def _flatten_children(node: MathNode) -> list[MathNode]:
    if isinstance(node, GroupNode):
        out: list[MathNode] = []
        for c in node.children:
            out.extend(_flatten_children(c))
        return out
    return [node]


def _is_unary_context(prev: MathNode | None) -> bool:
    """True if a leading '+' or '−' following ``prev`` is unary (e.g. -1, x = -y, (-1))."""
    if prev is None:
        return True
    if isinstance(prev, TextNode):
        if prev.style in ("open", "rel", "bin", "punct"):
            return prev.text not in ("!", "?", "′", "″")
        if prev.style == "opname":
            return True
    if isinstance(prev, SymbolNode):
        return prev.category in ("open", "rel", "bin", "bigop", "bigop_word")
    if isinstance(prev, (SpaceNode, ModNode)):
        return True
    return False


def _is_compound_for_frac(node: MathNode) -> bool:
    """True if ``node`` needs parentheses when flattened into inline `num/den`."""
    children = _flatten_children(node)
    if len(children) <= 1:
        if len(children) == 1 and isinstance(children[0], (FracNode, BinomNode)):
            return True
        return False
    # If already wrapped in matching outer parentheses/brackets/delims, no extra parens
    if len(children) == 1 and isinstance(children[0], DelimNode):
        return False
    if (
        len(children) >= 2
        and isinstance(children[0], TextNode)
        and children[0].text == "("
        and isinstance(children[-1], TextNode)
        and children[-1].text == ")"
    ):
        depth = 0
        wrapped = True
        for idx, c in enumerate(children):
            if isinstance(c, TextNode) and c.text == "(":
                depth += 1
            elif isinstance(c, TextNode) and c.text == ")":
                depth -= 1
                if depth == 0 and idx < len(children) - 1:
                    wrapped = False
                    break
        if wrapped and depth == 0:
            return False

    for c in children:
        if isinstance(c, (FracNode, SpaceNode, ModNode, EnvNode)):
            return True
        if isinstance(c, TextNode) and c.style in ("bin", "rel"):
            return True
        if isinstance(c, TextNode) and c.style == "punct" and c.text in (",", ";", ":"):
            return True
        if isinstance(c, SymbolNode) and c.category in ("bin", "rel", "bigop"):
            return True
    return False


def _is_compound_for_sqrt(node: MathNode) -> bool:
    children = _flatten_children(node)
    if len(children) <= 1:
        if len(children) == 1 and isinstance(children[0], (FracNode, BinomNode, SqrtNode)):
            return True
        return False
    return True


def _merge_adjacent_italic_letters(children: list[MathNode]) -> list[MathNode]:
    """Merge consecutive plain ASCII math letters into cohesive runs (e.g. `dp`, `lcp`)."""
    merged: list[MathNode] = []
    i = 0
    n = len(children)
    while i < n:
        node = children[i]
        if isinstance(node, TextNode) and node.style == "math" and len(node.text) == 1 and node.text.isalpha():
            j = i + 1
            run = [node.text]
            while (
                j < n
                and isinstance(children[j], TextNode)
                and children[j].style == "math"
                and len(children[j].text) == 1
                and children[j].text.isalpha()
            ):
                run.append(children[j].text)
                j += 1
            word = "".join(run)
            if len(word) >= 2 and word in _UPRIGHT_WORDS:
                merged.append(TextNode(word, style="opname"))
            else:
                merged.append(TextNode(word, style="math"))
            i = j
            continue
        merged.append(node)
        i += 1
    return merged


# ---------------------------------------------------------------------------
# Inline CrossPoint XHTML Renderer
# ---------------------------------------------------------------------------

# Combining marks can be missing from subsetted E-Ink fonts; keep inline accents
# 100% safe for embedded fonts while remaining unmistakable mathematically.
def _render_inline_accent(kind: str, base: MathNode, *, compact: bool, in_script: bool = False) -> str:
    inner = _render_xhtml_node(base, compact=compact, in_script=in_script)
    if kind in ("vec", "overrightarrow"):
        # Bold vector notation (standard in textbooks & 100% safe across all fonts)
        return f"<b>{inner}</b>"
    if kind == "underline":
        return f"<u>{inner}</u>"
    if kind in ("overline", "bar"):
        return f"bar({inner})" if len(_flatten_children(base)) > 1 else f"¬{inner}" if kind == "overline" and _is_single_upper(base) else f"bar({inner})"
    if kind in ("hat", "widehat"):
        return f"hat({inner})"
    if kind in ("tilde", "widetilde"):
        return f"~{inner}"
    if kind == "dot":
        return f"{inner}′"
    if kind == "ddot":
        return f"{inner}″"
    if kind in ("underbrace", "overbrace"):
        return inner
    return inner


def _to_unicode_nested_script(plain: str, mapping: dict[str, str], prefix: str) -> str:
    s = plain.strip()
    if not s:
        return ""
    mapped: list[str] = []
    for ch in s:
        if ch == " ":
            continue
        m = mapping.get(ch)
        if m is None:
            return f"{prefix}{s}" if len(s) == 1 else f"{prefix}({s})"
        mapped.append(m)
    return "".join(mapped)


def _format_blackboard(text: str) -> str:
    """Map N/Z/Q/R/C/P to Unicode blackboard bold when available, else bold."""
    if text and all(ch in _BLACKBOARD_MAP for ch in text):
        return "".join(_BLACKBOARD_MAP[ch] for ch in text)
    return f"<b>{html.escape(text, quote=False)}</b>"


def _is_single_upper(node: MathNode) -> bool:
    return isinstance(node, TextNode) and len(node.text) == 1 and node.text.isupper()


def _needs_space_after_opname(nxt: MathNode | None) -> bool:
    if nxt is None:
        return False
    if isinstance(nxt, TextNode):
        return nxt.style in ("math", "num", "rm", "bf", "it", "tt", "bb", "cal", "opname", "text")
    if isinstance(nxt, SymbolNode):
        return nxt.category in ("greek_lower", "greek_upper", "ord")
    if isinstance(nxt, (ScriptNode, SqrtNode, FracNode, BinomNode, AccentNode)):
        return True
    return False


def _render_xhtml_sequence(nodes: list[MathNode], *, compact: bool, in_script: bool = False) -> str:
    merged = _merge_adjacent_italic_letters(nodes)
    parts: list[str] = []
    n = len(merged)

    for idx, node in enumerate(merged):
        prev = merged[idx - 1] if idx > 0 else None
        nxt = merged[idx + 1] if idx + 1 < n else None

        if isinstance(node, SpaceNode):
            if node.kind == "neg":
                continue
            if node.kind in ("quad", "qquad"):
                parts.append("  " if node.kind == "qquad" else " ")
            else:
                parts.append(" ")
            continue

        if isinstance(node, TextNode):
            esc = html.escape(node.text, quote=False)
            if node.style == "math":
                parts.append(f"<i>{esc}</i>")
            elif node.style == "it":
                parts.append(f"<i>{esc}</i>")
            elif node.style == "bb":
                parts.append(_format_blackboard(node.text))
            elif node.style == "bf":
                parts.append(f"<b>{esc}</b>")
            elif node.style == "cal":
                parts.append(f"<i>{esc}</i>")
            elif node.style == "tt":
                parts.append(f"<code>{esc}</code>")
            elif node.style == "opname":
                # Ensure space before function name if immediately preceded by variable/number
                if prev is not None and _needs_space_after_opname(prev) and not _ends_with_space(parts):
                    parts.append(" ")
                parts.append(esc)
                if _needs_space_after_opname(nxt):
                    parts.append(" ")
            elif node.style == "rel":
                sp = "" if compact else " "
                parts.append(f"{sp}{esc}{sp}")
            elif node.style == "bin":
                if node.text in ("−", "+") and _is_unary_context(prev):
                    parts.append(esc)
                elif compact:
                    parts.append(esc)
                else:
                    parts.append(f" {esc} ")
            elif node.style == "punct":
                if node.text in (",", ";"):
                    parts.append(esc if compact else f"{esc} ")
                elif node.text == ":" and not compact:
                    parts.append(": ")
                else:
                    parts.append(esc)
            else:
                parts.append(esc)
            continue

        if isinstance(node, SymbolNode):
            esc = html.escape(node.char, quote=False)
            if node.category == "greek_lower":
                parts.append(f"<i>{esc}</i>")
            elif node.category == "rel":
                sp = "" if compact else " "
                parts.append(f"{sp}{esc}{sp}")
            elif node.category == "bin":
                sp = "" if compact else " "
                parts.append(f"{sp}{esc}{sp}")
            elif node.category in ("bigop", "bigop_word"):
                parts.append(esc)
                if _needs_space_after_opname(nxt):
                    parts.append(" ")
            else:
                parts.append(esc)
            continue

        if isinstance(node, ModNode):
            if node.kind == "bmod":
                parts.append(" mod ")
            elif node.kind == "pmod":
                arg_h = _render_xhtml_node(node.arg, compact=compact, in_script=in_script) if node.arg else ""
                parts.append(f" (mod {arg_h})")
            elif node.kind == "pod":
                arg_h = _render_xhtml_node(node.arg, compact=compact, in_script=in_script) if node.arg else ""
                parts.append(f" ({arg_h})")
            else:
                arg_h = _render_xhtml_node(node.arg, compact=compact, in_script=in_script) if node.arg else ""
                parts.append(f" mod {arg_h}")
            continue

        rendered = _render_xhtml_node(node, compact=compact, in_script=in_script)
        # Ensure space before/after opname-headed scripts like `O(n \log_2 n)`
        if isinstance(node, ScriptNode) and isinstance(node.base, TextNode) and node.base.style == "opname":
            if prev is not None and _needs_space_after_opname(prev) and not _ends_with_space(parts):
                parts.append(" ")
            parts.append(rendered)
            if _needs_space_after_opname(nxt):
                parts.append(" ")
        elif isinstance(node, ScriptNode) and isinstance(node.base, SymbolNode) and node.base.category in ("bigop", "bigop_word"):
            parts.append(rendered)
            if _needs_space_after_opname(nxt):
                parts.append(" ")
        else:
            parts.append(rendered)

    return _cleanup_xhtml_spacing("".join(parts))


def _ends_with_space(parts: list[str]) -> bool:
    return bool(parts) and parts[-1].endswith(" ")


def _render_xhtml_node(node: MathNode, *, compact: bool = False, in_script: bool = False) -> str:
    if isinstance(node, GroupNode):
        return _render_xhtml_sequence(node.children, compact=compact, in_script=in_script)

    if isinstance(node, (TextNode, SymbolNode, SpaceNode, ModNode)):
        return _render_xhtml_sequence([node], compact=compact, in_script=in_script)

    if isinstance(node, ScriptNode):
        base_h = _render_xhtml_node(node.base, compact=compact, in_script=in_script)
        if in_script:
            # CrossPoint <sup>/<sub> do NOT nest (x4c_epub_spec.md §4.2): use Unicode sub/sup inside scripts
            out = base_h
            if node.sub is not None:
                sub_plain = _cleanup_xhtml_spacing(_render_plain_node(node.sub))
                out += html.escape(_to_unicode_nested_script(sub_plain, _NESTED_SUB_MAP, "_"), quote=False)
            if node.sup is not None:
                if _is_pure_primes(node.sup):
                    out += _render_xhtml_node(node.sup, compact=True, in_script=True)
                else:
                    sup_plain = _cleanup_xhtml_spacing(_render_plain_node(node.sup))
                    out += html.escape(_to_unicode_nested_script(sup_plain, _NESTED_SUP_MAP, "^"), quote=False)
            return out

        sub_h = _render_xhtml_node(node.sub, compact=True, in_script=True) if node.sub is not None else ""
        sup_h = _render_xhtml_node(node.sup, compact=True, in_script=True) if node.sup is not None else ""
        # Primes alone in sup (e.g. f'(x)) render cleanly inline without tiny <sup>′</sup>
        if sup_h and _is_pure_primes(node.sup) and not sub_h:
            return f"{base_h}{sup_h}"
        out = base_h
        if sub_h:
            out += f"<sub>{sub_h}</sub>"
        if sup_h:
            if _is_pure_primes(node.sup):
                out += sup_h
            else:
                out += f"<sup>{sup_h}</sup>"
        return out

    if isinstance(node, FracNode):
        num_h = _render_xhtml_node(node.num, compact=compact, in_script=in_script)
        den_h = _render_xhtml_node(node.den, compact=compact, in_script=in_script)
        if _is_compound_for_frac(node.num):
            num_h = f"({num_h})"
        if _is_compound_for_frac(node.den):
            den_h = f"({den_h})"
        return f"{num_h}/{den_h}"

    if isinstance(node, BinomNode):
        top_h = _render_xhtml_node(node.top, compact=compact, in_script=in_script)
        bot_h = _render_xhtml_node(node.bottom, compact=compact, in_script=in_script)
        return f"<i>C</i>({top_h}, {bot_h})"

    if isinstance(node, SqrtNode):
        rad_h = _render_xhtml_node(node.radicand, compact=compact, in_script=in_script)
        if _is_compound_for_sqrt(node.radicand):
            rad_h = f"({rad_h})"
        if node.degree is not None:
            if in_script:
                deg_plain = _cleanup_xhtml_spacing(_render_plain_node(node.degree))
                return f"{html.escape(_to_unicode_nested_script(deg_plain, _NESTED_SUP_MAP, '^'), quote=False)}√{rad_h}"
            deg_h = _render_xhtml_node(node.degree, compact=True, in_script=True)
            return f"<sup>{deg_h}</sup>√{rad_h}"
        return f"√{rad_h}"

    if isinstance(node, AccentNode):
        return _render_inline_accent(node.kind, node.base, compact=compact, in_script=in_script)

    if isinstance(node, DelimNode):
        left_e = html.escape(node.left, quote=False)
        right_e = html.escape(node.right, quote=False)
        body_h = _render_xhtml_node(node.body, compact=compact, in_script=in_script)
        return f"{left_e}{body_h}{right_e}"

    if isinstance(node, StackNode):
        main_h = _render_xhtml_node(node.main, compact=compact, in_script=in_script)
        if in_script:
            return main_h
        if node.top is not None:
            top_h = _render_xhtml_node(node.top, compact=True, in_script=True)
            main_h = f"{main_h}<sup>{top_h}</sup>"
        if node.bottom is not None:
            bot_h = _render_xhtml_node(node.bottom, compact=True, in_script=True)
            main_h = f"{main_h}<sub>{bot_h}</sub>"
        return main_h

    if isinstance(node, EnvNode):
        rendered_rows: list[str] = []
        for row in node.rows:
            cells = [_render_xhtml_node(c, compact=compact, in_script=in_script) for c in row]
            if node.env in _CASES_ENVS:
                rendered_rows.append(" ".join(c for c in cells if c))
            elif node.env in _MATRIX_ENVS:
                rendered_rows.append("[" + ", ".join(cells) + "]")
            else:
                rendered_rows.append(" ".join(c for c in cells if c))
        if node.env in _CASES_ENVS:
            return "{ " + "; ".join(rendered_rows) + " }"
        if node.env in _MATRIX_ENVS:
            left_d, right_d = _MATRIX_ENVS[node.env]
            return f"{html.escape(left_d)}{'; '.join(rendered_rows)}{html.escape(right_d)}"
        return "; ".join(rendered_rows)

    return ""


def _is_pure_primes(node: MathNode | None) -> bool:
    if node is None:
        return False
    if isinstance(node, TextNode):
        return bool(node.text) and all(c in ("′", "″") for c in node.text)
    if isinstance(node, SymbolNode):
        return node.char in ("′", "″")
    if isinstance(node, GroupNode):
        return bool(node.children) and all(_is_pure_primes(c) for c in node.children)
    return False


_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_SPACE_BEFORE_PUNCT_RE = re.compile(r" ([,\.;:\)\]\}\u2309\u230b])")
_SPACE_AFTER_OPEN_RE = re.compile(r"([\(\[\{\u2308\u230a]) ")


def _cleanup_xhtml_spacing(s: str) -> str:
    s = _MULTI_SPACE_RE.sub(" ", s)
    s = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", s)
    s = _SPACE_AFTER_OPEN_RE.sub(r"\1", s)
    return s.strip()


def render_inline_math_xhtml(latex: str, *, wrap_span: bool = True) -> str:
    """Render a LaTeX math expression into rich CrossPoint-safe inline XHTML.

    Uses ``<i>`` for variables, native ``<sup>``/``<sub>`` tags for all scripts
    (flattening nested scripts cleanly so CrossPoint never drops nested tags),
    and clean Unicode symbols wrapped in ``<span class="math math-inline">``
    so the ``EduMath`` font alias stays active under ``PublisherFonts::Accents``.
    """
    ast = parse_latex_math(latex, allow_top_level_rows=False)
    inner = _render_xhtml_node(ast, compact=False, in_script=False)
    if not inner:
        return ""
    if wrap_span:
        return f'<span class="math math-inline">{inner}</span>'
    return inner


# ---------------------------------------------------------------------------
# Clean Plain-Text Unicode Renderer (for <img alt="...">)
# ---------------------------------------------------------------------------

_TAG_STRIP_RE = re.compile(r"<[^>]+>")


def render_math_alt_text(latex: str) -> str:
    """Produce clean, readable Unicode plain text for formula ``alt`` attributes."""
    ast = parse_latex_math(latex, allow_top_level_rows=True)
    return _cleanup_xhtml_spacing(_render_plain_node(ast))


def _render_plain_node(node: MathNode) -> str:
    if isinstance(node, GroupNode):
        parts: list[str] = []
        merged = _merge_adjacent_italic_letters(node.children)
        for idx, c in enumerate(merged):
            prev = merged[idx - 1] if idx > 0 else None
            nxt = merged[idx + 1] if idx + 1 < len(merged) else None
            if isinstance(c, SpaceNode):
                if c.kind != "neg":
                    parts.append(" ")
            elif isinstance(c, TextNode):
                if c.style == "rel":
                    parts.append(f" {c.text} ")
                elif c.style == "bin":
                    parts.append(c.text if c.text in ("−", "+") and _is_unary_context(prev) else f" {c.text} ")
                elif c.style == "opname":
                    if prev is not None and _needs_space_after_opname(prev) and not _ends_with_space(parts):
                        parts.append(" ")
                    parts.append(c.text)
                    if _needs_space_after_opname(nxt):
                        parts.append(" ")
                elif c.style == "punct" and c.text in (",", ";"):
                    parts.append(f"{c.text} ")
                elif c.style == "bb":
                    parts.append("".join(_BLACKBOARD_MAP.get(ch, ch) for ch in c.text))
                else:
                    parts.append(c.text)
            elif isinstance(c, SymbolNode):
                if c.category in ("rel", "bin"):
                    parts.append(f" {c.char} ")
                elif c.category in ("bigop", "bigop_word"):
                    parts.append(c.char)
                    if _needs_space_after_opname(nxt):
                        parts.append(" ")
                else:
                    parts.append(c.char)
            elif isinstance(c, ModNode):
                if c.kind == "bmod":
                    parts.append(" mod ")
                elif c.kind == "pmod":
                    parts.append(f" (mod {_render_plain_node(c.arg)})" if c.arg else " (mod)")
                else:
                    parts.append(f" mod {_render_plain_node(c.arg)}" if c.arg else " mod ")
            else:
                parts.append(_render_plain_node(c))
                if isinstance(c, ScriptNode) and (
                    (isinstance(c.base, SymbolNode) and c.base.category in ("bigop", "bigop_word"))
                    or (isinstance(c.base, TextNode) and c.base.style == "opname")
                ) and _needs_space_after_opname(nxt):
                    parts.append(" ")
        return "".join(parts)

    if isinstance(node, (TextNode, SymbolNode, SpaceNode, ModNode)):
        return _render_plain_node(GroupNode([node]))

    if isinstance(node, ScriptNode):
        base = _render_plain_node(node.base)
        out = base
        if node.sub is not None:
            sub = _cleanup_xhtml_spacing(_render_plain_node(node.sub))
            out += f"_{sub}" if len(sub) == 1 else f"_({sub})"
        if node.sup is not None:
            sup = _cleanup_xhtml_spacing(_render_plain_node(node.sup))
            if _is_pure_primes(node.sup):
                out += sup
            else:
                out += f"^{sup}" if len(sup) == 1 else f"^({sup})"
        return out

    if isinstance(node, FracNode):
        num = _cleanup_xhtml_spacing(_render_plain_node(node.num))
        den = _cleanup_xhtml_spacing(_render_plain_node(node.den))
        if _is_compound_for_frac(node.num):
            num = f"({num})"
        if _is_compound_for_frac(node.den):
            den = f"({den})"
        return f"{num}/{den}"

    if isinstance(node, BinomNode):
        top = _cleanup_xhtml_spacing(_render_plain_node(node.top))
        bot = _cleanup_xhtml_spacing(_render_plain_node(node.bottom))
        return f"C({top}, {bot})"

    if isinstance(node, SqrtNode):
        rad = _cleanup_xhtml_spacing(_render_plain_node(node.radicand))
        if _is_compound_for_sqrt(node.radicand):
            rad = f"({rad})"
        if node.degree is not None:
            deg = _cleanup_xhtml_spacing(_render_plain_node(node.degree))
            return f"root({deg}, {rad})"
        return f"√{rad}"

    if isinstance(node, AccentNode):
        inner = _cleanup_xhtml_spacing(_render_plain_node(node.base))
        if node.kind in ("overline", "bar"):
            return f"bar({inner})"
        if node.kind in ("hat", "widehat"):
            return f"hat({inner})"
        if node.kind in ("tilde", "widetilde"):
            return f"~{inner}"
        if node.kind in ("vec", "overrightarrow"):
            return f"vec({inner})"
        return inner

    if isinstance(node, DelimNode):
        return f"{node.left}{_render_plain_node(node.body)}{node.right}"

    if isinstance(node, StackNode):
        main = _render_plain_node(node.main)
        if node.top is not None:
            main = f"{main}^({_cleanup_xhtml_spacing(_render_plain_node(node.top))})"
        if node.bottom is not None:
            main = f"{main}_({_cleanup_xhtml_spacing(_render_plain_node(node.bottom))})"
        return main

    if isinstance(node, EnvNode):
        rows = []
        for row in node.rows:
            cells = [_cleanup_xhtml_spacing(_render_plain_node(c)) for c in row]
            if node.env in _MATRIX_ENVS:
                rows.append("[" + ", ".join(cells) + "]")
            else:
                rows.append(" ".join(c for c in cells if c))
        if node.env in _CASES_ENVS:
            cleaned_rows = [r.rstrip(",; ") for r in rows if r.strip()]
            return "{ " + "; ".join(cleaned_rows) + " }"
        cleaned_rows = [r.rstrip(",; ") for r in rows if r.strip()]
        return "; ".join(cleaned_rows)

    return ""


# ---------------------------------------------------------------------------
# Display Math Complexity Classifier
# ---------------------------------------------------------------------------


def _ast_contains_script(node: MathNode) -> bool:
    if isinstance(node, ScriptNode):
        return True
    if isinstance(node, GroupNode):
        return any(_ast_contains_script(c) for c in node.children)
    if isinstance(node, DelimNode):
        return _ast_contains_script(node.body)
    return False


def _ast_has_complex_2d(node: MathNode) -> bool:
    """Detect whether a parsed AST contains 2D or multi-line structures warranting PNG."""
    if isinstance(node, (FracNode, BinomNode, EnvNode, StackNode)):
        return True
    if isinstance(node, SqrtNode):
        # Simple \sqrt{n} can be crisp XHTML; compound/tall radicand or nth root -> PNG
        if node.degree is not None or _is_compound_for_sqrt(node.radicand):
            return True
        return _ast_has_complex_2d(node.radicand)
    if isinstance(node, AccentNode):
        if node.kind in ("overline", "widehat", "widetilde", "overbrace", "underbrace", "overrightarrow", "overleftarrow"):
            return True
        return _ast_has_complex_2d(node.base)
    if isinstance(node, ScriptNode):
        if node.limits and (node.sub is not None or node.sup is not None):
            return True
        if isinstance(node.base, SymbolNode) and node.base.category in ("bigop", "bigop_word"):
            return True
        # Nested scripts like 2^{2^n} or complex sub/sup -> Tier 2 PNG (x4c_epub_spec.md §4.2)
        if node.sub is not None and (_ast_has_complex_2d(node.sub) or _ast_contains_script(node.sub)):
            return True
        if node.sup is not None and (_ast_has_complex_2d(node.sup) or _ast_contains_script(node.sup)):
            return True
        return _ast_has_complex_2d(node.base)
    if isinstance(node, DelimNode):
        return _ast_has_complex_2d(node.body)
    if isinstance(node, GroupNode):
        return any(_ast_has_complex_2d(c) for c in node.children)
    return False


def is_complex_display_math(latex: str) -> bool:
    """Return True if ``latex`` has 2D/multi-line math that should render as a PNG."""
    ast = parse_latex_math(latex, allow_top_level_rows=True)
    return _ast_has_complex_2d(ast)


# ---------------------------------------------------------------------------
# Pure-Python TrueType Glyph Metric Reader (for Exact 2D SVG Math Layout)
# ---------------------------------------------------------------------------

_EDU_FONTS_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"

_FONT_PATHS: dict[str, tuple[str, ...]] = {
    "regular": (
        str(_EDU_FONTS_DIR / "EduSerif-Regular.ttf"),
        "/usr/share/fonts/noto/NotoSerif-Regular.ttf",
        "/usr/share/fonts/liberation/LiberationSerif-Regular.ttf",
    ),
    "italic": (
        str(_EDU_FONTS_DIR / "EduSerif-Italic.ttf"),
        "/usr/share/fonts/noto/NotoSerif-Italic.ttf",
        "/usr/share/fonts/liberation/LiberationSerif-Italic.ttf",
    ),
    "bold": (
        str(_EDU_FONTS_DIR / "EduSerif-Bold.ttf"),
        "/usr/share/fonts/noto/NotoSerif-Bold.ttf",
        "/usr/share/fonts/liberation/LiberationSerif-Bold.ttf",
    ),
    "math": (
        str(_EDU_FONTS_DIR / "EduSerif-Regular.ttf"),
        "/usr/share/fonts/noto/NotoSansMath-Regular.ttf",
        "/usr/share/fonts/noto/NotoSerif-Regular.ttf",
    ),
}


class _TtfMetrics:
    """Minimal SFNT/TTF advance-width reader (stdlib only, cached per font)."""

    def __init__(self, path: Path) -> None:
        self.units_per_em = 1000
        self.cmap: dict[int, int] = {}
        self.advances: list[int] = []
        self._load(path)

    def _load(self, path: Path) -> None:
        data = path.read_bytes()
        if len(data) < 12:
            return
        num_tables = struct.unpack(">H", data[4:6])[0]
        tables: dict[bytes, tuple[int, int]] = {}
        for i in range(num_tables):
            off = 12 + i * 16
            if off + 16 > len(data):
                break
            tag = data[off : off + 4]
            t_off, t_len = struct.unpack(">II", data[off + 8 : off + 16])
            tables[tag] = (t_off, t_len)

        if b"head" in tables:
            hoff, _ = tables[b"head"]
            self.units_per_em = struct.unpack(">H", data[hoff + 18 : hoff + 20])[0] or 1000

        num_hmetrics = 0
        if b"hhea" in tables:
            hhoff, _ = tables[b"hhea"]
            num_hmetrics = struct.unpack(">H", data[hhoff + 34 : hhoff + 36])[0]

        if b"hmtx" in tables and num_hmetrics > 0:
            m_off, m_len = tables[b"hmtx"]
            max_entries = min(num_hmetrics, m_len // 4)
            self.advances = [
                struct.unpack(">H", data[m_off + i * 4 : m_off + i * 4 + 2])[0]
                for i in range(max_entries)
            ]

        if b"cmap" in tables:
            c_off, _ = tables[b"cmap"]
            n_sub = struct.unpack(">H", data[c_off + 2 : c_off + 4])[0]
            best_f12: int | None = None
            best_f4: int | None = None
            for i in range(n_sub):
                rec = c_off + 4 + i * 8
                plat, enc, rel = struct.unpack(">HHI", data[rec : rec + 8])
                sub_off = c_off + rel
                fmt = struct.unpack(">H", data[sub_off : sub_off + 2])[0]
                if fmt == 12 and best_f12 is None:
                    best_f12 = sub_off
                elif fmt == 4 and best_f4 is None and (plat == 3 or plat == 0):
                    best_f4 = sub_off
            if best_f12 is not None:
                self._parse_cmap_f12(data, best_f12)
            if best_f4 is not None and not self.cmap:
                self._parse_cmap_f4(data, best_f4)

    def _parse_cmap_f12(self, data: bytes, off: int) -> None:
        n_groups = struct.unpack(">I", data[off + 12 : off + 16])[0]
        for i in range(n_groups):
            g_off = off + 16 + i * 12
            start_c, end_c, start_gid = struct.unpack(">III", data[g_off : g_off + 12])
            if end_c - start_c > 65536:
                continue
            for cp in range(start_c, end_c + 1):
                self.cmap[cp] = start_gid + (cp - start_c)

    def _parse_cmap_f4(self, data: bytes, off: int) -> None:
        seg_count = struct.unpack(">H", data[off + 6 : off + 8])[0] // 2
        end_off = off + 14
        start_off = end_off + 2 * seg_count + 2
        delta_off = start_off + 2 * seg_count
        range_off = delta_off + 2 * seg_count
        for i in range(seg_count):
            end_c = struct.unpack(">H", data[end_off + 2 * i : end_off + 2 * i + 2])[0]
            start_c = struct.unpack(">H", data[start_off + 2 * i : start_off + 2 * i + 2])[0]
            delta = struct.unpack(">h", data[delta_off + 2 * i : delta_off + 2 * i + 2])[0]
            ro_pos = range_off + 2 * i
            ro = struct.unpack(">H", data[ro_pos : ro_pos + 2])[0]
            if start_c == 0xFFFF:
                break
            for cp in range(start_c, end_c + 1):
                if ro == 0:
                    gid = (cp + delta) & 0xFFFF
                else:
                    g_pos = ro_pos + ro + 2 * (cp - start_c)
                    gid = struct.unpack(">H", data[g_pos : g_pos + 2])[0]
                    if gid != 0:
                        gid = (gid + delta) & 0xFFFF
                if gid != 0:
                    self.cmap[cp] = gid

    def advance_em(self, ch: str) -> float | None:
        gid = self.cmap.get(ord(ch))
        if gid is None or not self.advances:
            return None
        adv = self.advances[gid] if gid < len(self.advances) else self.advances[-1]
        return adv / self.units_per_em


@lru_cache(maxsize=8)
def _get_font_metrics(face: str) -> _TtfMetrics | None:
    for candidate in _FONT_PATHS.get(face, ()):
        p = Path(candidate)
        if p.is_file():
            try:
                return _TtfMetrics(p)
            except Exception:
                continue
    return None


def _measure_text_width(text: str, font_size: float, *, italic: bool = False, bold: bool = False) -> float:
    """Measure exact advance width of ``text`` in px using Noto Serif + Noto Sans Math TTF metrics."""
    if not text:
        return 0.0
    primary_face = "bold" if bold else ("italic" if italic else "regular")
    primary = _get_font_metrics(primary_face)
    regular = _get_font_metrics("regular")
    math_font = _get_font_metrics("math")

    total_em = 0.0
    for ch in text:
        adv: float | None = None
        if primary is not None:
            adv = primary.advance_em(ch)
        if adv is None and regular is not None and regular is not primary:
            adv = regular.advance_em(ch)
        if adv is None and math_font is not None:
            adv = math_font.advance_em(ch)
        if adv is None:
            # Sensible proportional fallback
            if ch in " ilj1.,;:|!'′":
                adv = 0.30
            elif ch in "mwMW∑∏⋃⋂":
                adv = 0.88
            elif ch == " ":
                adv = 0.28
            else:
                adv = 0.56
        total_em += adv

    # Small italic overhang compensation so italic right edges never touch next glyph
    if italic and text and not text[-1].isspace():
        total_em += 0.06
    return total_em * font_size


# ---------------------------------------------------------------------------
# 2D TeX Box-Model SVG Typesetter
# ---------------------------------------------------------------------------

_SVG_FONT_FAMILY = "'Noto Serif', 'Liberation Serif', serif"
_SVG_MATH_FONT_FAMILY = "'Noto Serif', 'Liberation Serif', serif"
_SVG_MONO_FAMILY = "'Liberation Mono', 'Noto Sans Mono', monospace"
_BASE_FONT_SIZE = 24.0
_AXIS_RATIO = 0.28  # math axis height above baseline as fraction of font_size
_ASCENT_RATIO = 0.78
_DESCENT_RATIO = 0.24


@dataclass
class _SvgBox:
    """A laid-out 2D SVG fragment whose local coordinate origin is (x=0, baseline y=0)."""

    width: float
    ascent: float  # >= 0, distance above baseline (negative y in SVG)
    descent: float  # >= 0, distance below baseline (positive y in SVG)
    axis: float  # distance of math axis above baseline
    svg: str
    italic_corr: float = 0.0

    @property
    def height(self) -> float:
        return self.ascent + self.descent


def _shift_box(box: _SvgBox, dx: float, dy: float) -> str:
    if not box.svg:
        return ""
    if abs(dx) < 1e-3 and abs(dy) < 1e-3:
        return box.svg
    return f'<g transform="translate({dx:.2f},{dy:.2f})">{box.svg}</g>'


def _hbox(boxes: list[_SvgBox], gaps: list[float] | None = None, *, base_size: float = _BASE_FONT_SIZE) -> _SvgBox:
    """Concatenate boxes horizontally aligned on their baselines."""
    if not boxes:
        return _SvgBox(0.0, 0.0, 0.0, base_size * _AXIS_RATIO, "")
    x = 0.0
    ascent = 0.0
    descent = 0.0
    parts: list[str] = []
    for idx, b in enumerate(boxes):
        parts.append(_shift_box(b, x, 0.0))
        x += b.width
        if gaps and idx < len(gaps):
            x += gaps[idx]
        ascent = max(ascent, b.ascent)
        descent = max(descent, b.descent)
    return _SvgBox(
        width=x,
        ascent=ascent,
        descent=descent,
        axis=base_size * _AXIS_RATIO,
        svg="".join(parts),
        italic_corr=boxes[-1].italic_corr if boxes else 0.0,
    )


def _text_box(
    text: str,
    size: float,
    *,
    italic: bool = False,
    bold: bool = False,
    mono: bool = False,
    math_symbol: bool = False,
) -> _SvgBox:
    if not text:
        return _SvgBox(0.0, 0.0, 0.0, size * _AXIS_RATIO, "")
    w = _measure_text_width(text, size, italic=italic, bold=bold)
    esc = html.escape(text, quote=False)
    fam = _SVG_MONO_FAMILY if mono else (_SVG_MATH_FONT_FAMILY if math_symbol else _SVG_FONT_FAMILY)
    attrs = [
        'x="0"',
        'y="0"',
        f'font-size="{size:.2f}"',
        f'font-family="{fam}"',
        'fill="#000000"',
    ]
    if italic:
        attrs.append('font-style="italic"')
    if bold:
        attrs.append('font-weight="bold"')
    if " " in text and (text.startswith(" ") or text.endswith(" ") or "  " in text):
        attrs.append('xml:space="preserve"')
    svg = f"<text {' '.join(attrs)}>{esc}</text>"
    return _SvgBox(
        width=w,
        ascent=size * _ASCENT_RATIO,
        descent=size * _DESCENT_RATIO,
        axis=size * _AXIS_RATIO,
        svg=svg,
        italic_corr=(0.07 * size if italic else 0.0),
    )


def _stretchy_delim_box(delim: str, target_ascent: float, target_descent: float, size: float) -> _SvgBox:
    """Draw a stretchy delimiter (crisp glyph for normal height, vector SVG path for tall)."""
    if not delim:
        return _SvgBox(0.0, target_ascent, target_descent, size * _AXIS_RATIO, "")

    total_h = target_ascent + target_descent
    # For normal single-line formulas, use the native font glyph directly
    if total_h <= size * 1.42 and delim not in ("{", "}"):
        return _text_box(delim, size)

    # Pad slightly beyond content height
    pad = max(2.5, size * 0.12)
    top = -(target_ascent + pad)
    bot = target_descent + pad
    h = bot - top
    mid = (top + bot) / 2.0
    sw = max(1.3, min(2.0, size * 0.075))

    if delim == "(":
        w = max(7.5, min(14.0, h * 0.16))
        x0 = w - 1.5
        xc = 1.2
        path = f"M {x0:.2f} {top:.2f} C {xc:.2f} {top + h * 0.22:.2f}, {xc:.2f} {bot - h * 0.22:.2f}, {x0:.2f} {bot:.2f}"
        svg = f'<path d="{path}" fill="none" stroke="#000000" stroke-width="{sw:.2f}" stroke-linecap="round"/>'
        return _SvgBox(w, -top, bot, size * _AXIS_RATIO, svg)

    if delim == ")":
        w = max(7.5, min(14.0, h * 0.16))
        x0 = 1.5
        xc = w - 1.2
        path = f"M {x0:.2f} {top:.2f} C {xc:.2f} {top + h * 0.22:.2f}, {xc:.2f} {bot - h * 0.22:.2f}, {x0:.2f} {bot:.2f}"
        svg = f'<path d="{path}" fill="none" stroke="#000000" stroke-width="{sw:.2f}" stroke-linecap="round"/>'
        return _SvgBox(w, -top, bot, size * _AXIS_RATIO, svg)

    if delim == "[":
        w = max(7.0, size * 0.36)
        x_left = 2.0
        x_tip = w - 1.0
        path = f"M {x_tip:.2f} {top:.2f} L {x_left:.2f} {top:.2f} L {x_left:.2f} {bot:.2f} L {x_tip:.2f} {bot:.2f}"
        svg = f'<path d="{path}" fill="none" stroke="#000000" stroke-width="{sw:.2f}" stroke-linejoin="miter"/>'
        return _SvgBox(w, -top, bot, size * _AXIS_RATIO, svg)

    if delim == "]":
        w = max(7.0, size * 0.36)
        x_tip = 1.0
        x_right = w - 2.0
        path = f"M {x_tip:.2f} {top:.2f} L {x_right:.2f} {top:.2f} L {x_right:.2f} {bot:.2f} L {x_tip:.2f} {bot:.2f}"
        svg = f'<path d="{path}" fill="none" stroke="#000000" stroke-width="{sw:.2f}" stroke-linejoin="miter"/>'
        return _SvgBox(w, -top, bot, size * _AXIS_RATIO, svg)

    if delim == "⌊":
        w = max(7.5, size * 0.38)
        x_left = 2.0
        x_tip = w - 1.0
        path = f"M {x_left:.2f} {top:.2f} L {x_left:.2f} {bot:.2f} L {x_tip:.2f} {bot:.2f}"
        svg = f'<path d="{path}" fill="none" stroke="#000000" stroke-width="{sw:.2f}"/>'
        return _SvgBox(w, -top, bot, size * _AXIS_RATIO, svg)

    if delim == "⌋":
        w = max(7.5, size * 0.38)
        x_tip = 1.0
        x_right = w - 2.0
        path = f"M {x_right:.2f} {top:.2f} L {x_right:.2f} {bot:.2f} L {x_tip:.2f} {bot:.2f}"
        svg = f'<path d="{path}" fill="none" stroke="#000000" stroke-width="{sw:.2f}"/>'
        return _SvgBox(w, -top, bot, size * _AXIS_RATIO, svg)

    if delim == "⌈":
        w = max(7.5, size * 0.38)
        x_left = 2.0
        x_tip = w - 1.0
        path = f"M {x_tip:.2f} {top:.2f} L {x_left:.2f} {top:.2f} L {x_left:.2f} {bot:.2f}"
        svg = f'<path d="{path}" fill="none" stroke="#000000" stroke-width="{sw:.2f}"/>'
        return _SvgBox(w, -top, bot, size * _AXIS_RATIO, svg)

    if delim == "⌉":
        w = max(7.5, size * 0.38)
        x_tip = 1.0
        x_right = w - 2.0
        path = f"M {x_tip:.2f} {top:.2f} L {x_right:.2f} {top:.2f} L {x_right:.2f} {bot:.2f}"
        svg = f'<path d="{path}" fill="none" stroke="#000000" stroke-width="{sw:.2f}"/>'
        return _SvgBox(w, -top, bot, size * _AXIS_RATIO, svg)

    if delim == "{":
        w = max(10.0, min(16.0, size * 0.58))
        x_tip = 1.5
        x_mid = w * 0.52
        x_end = w - 1.2
        r = min(8.0, h * 0.16)
        path = (
            f"M {x_end:.2f} {top:.2f} "
            f"Q {x_mid:.2f} {top:.2f}, {x_mid:.2f} {top + r:.2f} "
            f"L {x_mid:.2f} {mid - r:.2f} "
            f"Q {x_mid:.2f} {mid:.2f}, {x_tip:.2f} {mid:.2f} "
            f"Q {x_mid:.2f} {mid:.2f}, {x_mid:.2f} {mid + r:.2f} "
            f"L {x_mid:.2f} {bot - r:.2f} "
            f"Q {x_mid:.2f} {bot:.2f}, {x_end:.2f} {bot:.2f}"
        )
        svg = f'<path d="{path}" fill="none" stroke="#000000" stroke-width="{sw:.2f}" stroke-linecap="round" stroke-linejoin="round"/>'
        return _SvgBox(w, -top, bot, size * _AXIS_RATIO, svg)

    if delim == "}":
        w = max(10.0, min(16.0, size * 0.58))
        x_end = 1.2
        x_mid = w * 0.48
        x_tip = w - 1.5
        r = min(8.0, h * 0.16)
        path = (
            f"M {x_end:.2f} {top:.2f} "
            f"Q {x_mid:.2f} {top:.2f}, {x_mid:.2f} {top + r:.2f} "
            f"L {x_mid:.2f} {mid - r:.2f} "
            f"Q {x_mid:.2f} {mid:.2f}, {x_tip:.2f} {mid:.2f} "
            f"Q {x_mid:.2f} {mid:.2f}, {x_mid:.2f} {mid + r:.2f} "
            f"L {x_mid:.2f} {bot - r:.2f} "
            f"Q {x_mid:.2f} {bot:.2f}, {x_end:.2f} {bot:.2f}"
        )
        svg = f'<path d="{path}" fill="none" stroke="#000000" stroke-width="{sw:.2f}" stroke-linecap="round" stroke-linejoin="round"/>'
        return _SvgBox(w, -top, bot, size * _AXIS_RATIO, svg)

    if delim == "|":
        w = 6.0
        svg = f'<line x1="3.0" y1="{top:.2f}" x2="3.0" y2="{bot:.2f}" stroke="#000000" stroke-width="{sw:.2f}"/>'
        return _SvgBox(w, -top, bot, size * _AXIS_RATIO, svg)

    if delim == "‖":
        w = 9.0
        svg = (
            f'<line x1="2.8" y1="{top:.2f}" x2="2.8" y2="{bot:.2f}" stroke="#000000" stroke-width="{sw:.2f}"/>'
            f'<line x1="6.2" y1="{top:.2f}" x2="6.2" y2="{bot:.2f}" stroke="#000000" stroke-width="{sw:.2f}"/>'
        )
        return _SvgBox(w, -top, bot, size * _AXIS_RATIO, svg)

    if delim == "⟨":
        w = max(8.0, size * 0.4)
        path = f"M {w - 1.5:.2f} {top:.2f} L 1.5 {mid:.2f} L {w - 1.5:.2f} {bot:.2f}"
        svg = f'<path d="{path}" fill="none" stroke="#000000" stroke-width="{sw:.2f}" stroke-linecap="round" stroke-linejoin="round"/>'
        return _SvgBox(w, -top, bot, size * _AXIS_RATIO, svg)

    if delim == "⟩":
        w = max(8.0, size * 0.4)
        path = f"M 1.5 {top:.2f} L {w - 1.5:.2f} {mid:.2f} L 1.5 {bot:.2f}"
        svg = f'<path d="{path}" fill="none" stroke="#000000" stroke-width="{sw:.2f}" stroke-linecap="round" stroke-linejoin="round"/>'
        return _SvgBox(w, -top, bot, size * _AXIS_RATIO, svg)

    if delim == "/":
        w = max(8.0, size * 0.4)
        svg = f'<line x1="{w - 1.5:.2f}" y1="{top:.2f}" x2="1.5" y2="{bot:.2f}" stroke="#000000" stroke-width="{sw:.2f}"/>'
        return _SvgBox(w, -top, bot, size * _AXIS_RATIO, svg)

    return _text_box(delim, size)


def _script_size(size: float) -> float:
    return max(11.0, size * 0.72)


def _layout_sequence(nodes: list[MathNode], size: float, *, display: bool, in_script: bool = False) -> _SvgBox:
    merged = _merge_adjacent_italic_letters(nodes)
    boxes: list[_SvgBox] = []
    gaps: list[float] = []
    n = len(merged)

    # Space constants scaled by current font size
    thin_sp = size * 0.16
    med_sp = size * 0.24
    thick_sp = size * 0.30
    quad_sp = size * 0.85

    for idx, node in enumerate(merged):
        prev = merged[idx - 1] if idx > 0 else None
        nxt = merged[idx + 1] if idx + 1 < n else None

        if isinstance(node, SpaceNode):
            sp_w = {
                "neg": -size * 0.10,
                "thin": thin_sp,
                "med": med_sp,
                "normal": size * 0.28,
                "en": size * 0.50,
                "quad": quad_sp,
                "qquad": quad_sp * 2.0,
            }.get(node.kind, thin_sp)
            boxes.append(_SvgBox(max(0.0, sp_w), 0.0, 0.0, size * _AXIS_RATIO, ""))
            gaps.append(0.0)
            continue

        pre_gap = 0.0
        post_gap = 0.0

        if isinstance(node, TextNode):
            if node.style == "math":
                box = _text_box(node.text, size, italic=True)
            elif node.style == "it":
                box = _text_box(node.text, size, italic=True)
            elif node.style == "bb":
                mapped = "".join(_BLACKBOARD_MAP.get(ch, ch) for ch in node.text)
                box = _text_box(mapped, size, bold=(mapped == node.text))
            elif node.style == "bf":
                box = _text_box(node.text, size, bold=True)
            elif node.style == "cal":
                box = _text_box(node.text, size, italic=True)
            elif node.style == "tt":
                box = _text_box(node.text, size, mono=True)
            elif node.style == "opname":
                box = _text_box(node.text, size)
                if prev is not None and _needs_space_after_opname(prev):
                    pre_gap = thin_sp
                if _needs_space_after_opname(nxt):
                    post_gap = thin_sp
            elif node.style == "rel":
                box = _text_box(node.text, size)
                if not in_script:
                    pre_gap = thick_sp
                    post_gap = thick_sp
                else:
                    pre_gap = thin_sp * 0.55
                    post_gap = thin_sp * 0.55
            elif node.style == "bin":
                box = _text_box(node.text, size)
                if not (node.text in ("−", "+") and _is_unary_context(prev)):
                    if not in_script:
                        pre_gap = med_sp if display else med_sp * 0.78
                        post_gap = med_sp if display else med_sp * 0.78
                    else:
                        pre_gap = thin_sp * 0.45
                        post_gap = thin_sp * 0.45
            elif node.style == "punct":
                box = _text_box(node.text, size)
                if node.text in (",", ";"):
                    if isinstance(prev, ScriptNode) and prev.sub is not None:
                        pre_gap = max(pre_gap, size * 0.09)
                    if nxt is not None:
                        post_gap = thin_sp * 1.2
            else:
                box = _text_box(node.text, size)
        elif isinstance(node, SymbolNode):
            if node.category == "greek_lower":
                box = _text_box(node.char, size, italic=True)
            elif node.category == "rel":
                box = _text_box(node.char, size)
                pre_gap = thick_sp if not in_script else thin_sp * 0.55
                post_gap = thick_sp if not in_script else thin_sp * 0.55
            elif node.category == "bin":
                box = _text_box(node.char, size)
                pre_gap = med_sp if not in_script else thin_sp * 0.45
                post_gap = med_sp if not in_script else thin_sp * 0.45
            elif node.category == "bigop":
                op_size = size * 1.48 if display else size * 1.15
                raw_op = _text_box(node.char, op_size, math_symbol=True)
                # Vertically center the big operator glyph on the current math axis
                glyph_mid = (raw_op.ascent - raw_op.descent) / 2.0
                shift_y = glyph_mid - size * _AXIS_RATIO
                box = _SvgBox(
                    width=raw_op.width,
                    ascent=max(0.0, raw_op.ascent - shift_y),
                    descent=max(0.0, raw_op.descent + shift_y),
                    axis=size * _AXIS_RATIO,
                    svg=_shift_box(raw_op, 0.0, shift_y),
                )
                post_gap = thin_sp
            elif node.category == "bigop_word":
                box = _text_box(node.char, size)
                post_gap = thin_sp
            else:
                box = _text_box(node.char, size)
        elif isinstance(node, ModNode):
            if node.kind == "bmod":
                box = _text_box("mod", size)
                pre_gap = med_sp
                post_gap = med_sp
            elif node.kind == "pmod":
                arg_b = _layout_node(node.arg, size, display=display, in_script=in_script) if node.arg else _SvgBox(0, 0, 0, size * _AXIS_RATIO, "")
                box = _hbox(
                    [_text_box("(mod", size), arg_b, _text_box(")", size)],
                    [thin_sp * 1.4, 0.0],
                    base_size=size,
                )
                pre_gap = quad_sp * 0.75
            elif node.kind == "pod":
                arg_b = _layout_node(node.arg, size, display=display, in_script=in_script) if node.arg else _SvgBox(0, 0, 0, size * _AXIS_RATIO, "")
                box = _hbox([_text_box("(", size), arg_b, _text_box(")", size)], base_size=size)
                pre_gap = quad_sp * 0.75
            else:
                arg_b = _layout_node(node.arg, size, display=display, in_script=in_script) if node.arg else _SvgBox(0, 0, 0, size * _AXIS_RATIO, "")
                box = _hbox([_text_box("mod", size), arg_b], [thin_sp * 1.4], base_size=size)
                pre_gap = quad_sp * 0.6
        else:
            box = _layout_node(node, size, display=display, in_script=in_script)
            if isinstance(node, ScriptNode) and isinstance(node.base, SymbolNode) and node.base.category in ("bigop", "bigop_word"):
                post_gap = thin_sp * 1.35
            elif isinstance(node, ScriptNode) and isinstance(node.base, TextNode) and node.base.style == "opname":
                if prev is not None and _needs_space_after_opname(prev):
                    pre_gap = thin_sp
                if _needs_space_after_opname(nxt):
                    post_gap = thin_sp * 1.35
            elif isinstance(node, ScriptNode) and isinstance(node.base, EnvNode) and nxt is not None:
                post_gap = thin_sp * 1.2

        if pre_gap > 0.0 and boxes:
            gaps[-1] = max(gaps[-1], pre_gap)
        boxes.append(box)
        gaps.append(post_gap)

    if gaps:
        gaps.pop()
    return _hbox(boxes, gaps, base_size=size)


def _layout_node(node: MathNode, size: float, *, display: bool = True, in_script: bool = False) -> _SvgBox:
    if isinstance(node, GroupNode):
        return _layout_sequence(node.children, size, display=display, in_script=in_script)

    if isinstance(node, (TextNode, SymbolNode, SpaceNode, ModNode)):
        return _layout_sequence([node], size, display=display, in_script=in_script)

    if isinstance(node, ScriptNode):
        return _layout_script(node, size, display=display)

    if isinstance(node, FracNode):
        return _layout_frac(node, size, display=display)

    if isinstance(node, BinomNode):
        return _layout_binom(node, size, display=display)

    if isinstance(node, SqrtNode):
        return _layout_sqrt(node, size, display=display)

    if isinstance(node, AccentNode):
        return _layout_accent(node, size, display=display)

    if isinstance(node, DelimNode):
        body_b = _layout_node(node.body, size, display=display, in_script=in_script)
        left_b = _stretchy_delim_box(node.left, body_b.ascent, body_b.descent, size)
        right_b = _stretchy_delim_box(node.right, body_b.ascent, body_b.descent, size)
        pad = size * 0.08
        return _hbox(
            [left_b, body_b, right_b],
            [pad if node.left else 0.0, pad if node.right else 0.0],
            base_size=size,
        )

    if isinstance(node, StackNode):
        return _layout_stack(node, size, display=display)

    if isinstance(node, EnvNode):
        return _layout_env(node, size, display=display)

    return _SvgBox(0.0, 0.0, 0.0, size * _AXIS_RATIO, "")


def _layout_script(node: ScriptNode, size: float, *, display: bool) -> _SvgBox:
    base_b = _layout_node(node.base, size, display=display)
    sc_size = _script_size(size)
    sub_b = _layout_node(node.sub, sc_size, display=False, in_script=True) if node.sub is not None else None
    sup_b = _layout_node(node.sup, sc_size, display=False, in_script=True) if node.sup is not None else None

    # Display-style stacked limits above/below big operators (\sum, \prod, \min, \max, \lim, \underbrace)
    if node.limits and display:
        total_w = max(
            base_b.width,
            sub_b.width if sub_b else 0.0,
            sup_b.width if sup_b else 0.0,
        )
        parts: list[str] = []
        base_x = (total_w - base_b.width) / 2.0
        parts.append(_shift_box(base_b, base_x, 0.0))
        ascent = base_b.ascent
        descent = base_b.descent
        vgap = max(2.5, size * 0.14)

        if sup_b is not None:
            sup_baseline_y = -(base_b.ascent + vgap + sup_b.descent)
            sup_x = (total_w - sup_b.width) / 2.0
            parts.append(_shift_box(sup_b, sup_x, sup_baseline_y))
            ascent = max(ascent, -sup_baseline_y + sup_b.ascent)

        if sub_b is not None:
            sub_baseline_y = base_b.descent + vgap + sub_b.ascent
            sub_x = (total_w - sub_b.width) / 2.0
            parts.append(_shift_box(sub_b, sub_x, sub_baseline_y))
            descent = max(descent, sub_baseline_y + sub_b.descent)

        return _SvgBox(total_w, ascent, descent, size * _AXIS_RATIO, "".join(parts))

    # Standard right-hand subscript / superscript placement
    parts = [base_b.svg]
    x_sub = base_b.width
    x_sup = base_b.width + base_b.italic_corr
    ascent = base_b.ascent
    descent = base_b.descent
    max_x = base_b.width

    sup_shift_y = -max(size * 0.42, base_b.ascent - sc_size * 0.42)
    sub_shift_y = max(size * 0.25, base_b.descent + sc_size * 0.22)

    # Prevent overlap if both sub and sup exist
    if sup_b is not None and sub_b is not None:
        sup_bottom = sup_shift_y + sup_b.descent
        sub_top = sub_shift_y - sub_b.ascent
        min_clear = max(1.5, size * 0.08)
        if sub_top - sup_bottom < min_clear:
            push = (min_clear - (sub_top - sup_bottom)) / 2.0
            sup_shift_y -= push
            sub_shift_y += push

    if sup_b is not None:
        parts.append(_shift_box(sup_b, x_sup, sup_shift_y))
        ascent = max(ascent, -sup_shift_y + sup_b.ascent)
        max_x = max(max_x, x_sup + sup_b.width)

    if sub_b is not None:
        parts.append(_shift_box(sub_b, x_sub, sub_shift_y))
        descent = max(descent, sub_shift_y + sub_b.descent)
        max_x = max(max_x, x_sub + sub_b.width)

    return _SvgBox(max_x + size * 0.04, ascent, descent, size * _AXIS_RATIO, "".join(parts))


def _layout_frac(node: FracNode, size: float, *, display: bool) -> _SvgBox:
    if node.style == "tfrac":
        child_size = max(12.0, size * 0.72)
    elif node.style == "dfrac" or display:
        child_size = max(13.0, size * 0.90)
    else:
        child_size = max(11.5, size * 0.78)

    num_b = _layout_node(node.num, child_size, display=False)
    den_b = _layout_node(node.den, child_size, display=False)

    bar_pad_x = max(3.5, size * 0.16)
    bar_w = max(num_b.width, den_b.width) + 2 * bar_pad_x
    axis_y = -size * _AXIS_RATIO
    rule_thick = max(1.2, size * 0.062)
    vgap = max(3.2, size * 0.16)

    num_y = axis_y - rule_thick / 2.0 - vgap - num_b.descent
    den_y = axis_y + rule_thick / 2.0 + vgap + den_b.ascent

    num_x = (bar_w - num_b.width) / 2.0
    den_x = (bar_w - den_b.width) / 2.0

    side_margin = max(2.0, size * 0.10)
    svg = (
        _shift_box(num_b, side_margin + num_x, num_y)
        + f'<line x1="{side_margin:.2f}" y1="{axis_y:.2f}" x2="{side_margin + bar_w:.2f}" y2="{axis_y:.2f}" '
        f'stroke="#000000" stroke-width="{rule_thick:.2f}"/>'
        + _shift_box(den_b, side_margin + den_x, den_y)
    )
    ascent = max(size * _ASCENT_RATIO, -num_y + num_b.ascent)
    descent = max(size * _DESCENT_RATIO, den_y + den_b.descent)
    return _SvgBox(bar_w + 2 * side_margin, ascent, descent, size * _AXIS_RATIO, svg)


def _layout_binom(node: BinomNode, size: float, *, display: bool) -> _SvgBox:
    child_size = max(12.0, size * (0.86 if display else 0.74))
    top_b = _layout_node(node.top, child_size, display=False)
    bot_b = _layout_node(node.bottom, child_size, display=False)

    inner_w = max(top_b.width, bot_b.width) + size * 0.16
    axis_y = -size * _AXIS_RATIO
    vgap = max(3.0, size * 0.14)

    top_y = axis_y - vgap - top_b.descent
    bot_y = axis_y + vgap + bot_b.ascent
    inner_svg = (
        _shift_box(top_b, (inner_w - top_b.width) / 2.0, top_y)
        + _shift_box(bot_b, (inner_w - bot_b.width) / 2.0, bot_y)
    )
    inner_ascent = max(size * _ASCENT_RATIO, -top_y + top_b.ascent)
    inner_descent = max(size * _DESCENT_RATIO, bot_y + bot_b.descent)
    inner_box = _SvgBox(inner_w, inner_ascent, inner_descent, size * _AXIS_RATIO, inner_svg)

    left_p = _stretchy_delim_box("(", inner_ascent, inner_descent, size)
    right_p = _stretchy_delim_box(")", inner_ascent, inner_descent, size)
    return _hbox([left_p, inner_box, right_p], [1.5, 1.5], base_size=size)


def _layout_sqrt(node: SqrtNode, size: float, *, display: bool) -> _SvgBox:
    rad_b = _layout_node(node.radicand, size, display=display)
    sw = max(1.25, size * 0.062)
    bar_gap = max(3.0, size * 0.15)
    top_y = -(rad_b.ascent + bar_gap)
    bot_y = rad_b.descent + max(1.5, size * 0.06)

    # Radical sign geometry
    hook_w = max(11.0, size * 0.56)
    rad_pad_x = max(2.5, size * 0.12)
    x0 = 1.0
    x1 = hook_w * 0.30
    x2 = hook_w * 0.56
    x3 = hook_w
    x_end = hook_w + rad_pad_x + rad_b.width + rad_pad_x

    mid_y = (top_y + bot_y) * 0.45
    path = (
        f"M {x0:.2f} {mid_y:.2f} "
        f"L {x1:.2f} {mid_y - 1.5:.2f} "
        f"L {x2:.2f} {bot_y:.2f} "
        f"L {x3:.2f} {top_y:.2f} "
        f"L {x_end:.2f} {top_y:.2f}"
    )

    deg_shift_x = 0.0
    deg_svg = ""
    extra_ascent = 0.0
    if node.degree is not None:
        deg_size = max(10.0, size * 0.55)
        deg_b = _layout_node(node.degree, deg_size, display=False)
        deg_shift_x = max(0.0, deg_b.width - hook_w * 0.45)
        deg_y = mid_y - 3.5 - deg_b.descent
        deg_svg = _shift_box(deg_b, 0.0, deg_y)
        extra_ascent = max(0.0, -deg_y + deg_b.ascent - (-top_y))

    svg = (
        deg_svg
        + f'<g transform="translate({deg_shift_x:.2f},0)">'
        + f'<path d="{path}" fill="none" stroke="#000000" stroke-width="{sw:.2f}" stroke-linejoin="round" stroke-linecap="round"/>'
        + _shift_box(rad_b, hook_w + rad_pad_x, 0.0)
        + "</g>"
    )
    return _SvgBox(
        width=deg_shift_x + x_end + 1.5,
        ascent=-top_y + sw + extra_ascent,
        descent=bot_y + sw,
        axis=size * _AXIS_RATIO,
        svg=svg,
    )


def _layout_accent(node: AccentNode, size: float, *, display: bool) -> _SvgBox:
    base_b = _layout_node(node.base, size, display=display)
    sw = max(1.15, size * 0.058)
    w = max(base_b.width, size * 0.4)
    gap = max(2.2, size * 0.11)

    if node.kind in ("overline", "bar"):
        y = -(base_b.ascent + gap)
        x0 = 1.0 if node.kind == "bar" else 0.0
        x1 = max(x0 + 4.0, w - (1.0 if node.kind == "bar" else 0.0))
        svg = base_b.svg + f'<line x1="{x0:.2f}" y1="{y:.2f}" x2="{x1:.2f}" y2="{y:.2f}" stroke="#000000" stroke-width="{sw:.2f}"/>'
        return _SvgBox(w, -y + sw, base_b.descent, size * _AXIS_RATIO, svg)

    if node.kind == "underline":
        y = base_b.descent + gap
        svg = base_b.svg + f'<line x1="0" y1="{y:.2f}" x2="{w:.2f}" y2="{y:.2f}" stroke="#000000" stroke-width="{sw:.2f}"/>'
        return _SvgBox(w, base_b.ascent, y + sw, size * _AXIS_RATIO, svg)

    if node.kind in ("hat", "widehat"):
        y_bot = -(base_b.ascent + gap)
        h = max(3.5, min(6.5, size * 0.22))
        y_top = y_bot - h
        pad = 0.5 if node.kind == "widehat" else max(0.5, (w - size * 0.45) / 2.0)
        x0 = pad
        x1 = max(x0 + 5.0, w - pad)
        xm = (x0 + x1) / 2.0
        svg = base_b.svg + f'<path d="M {x0:.2f} {y_bot:.2f} L {xm:.2f} {y_top:.2f} L {x1:.2f} {y_bot:.2f}" fill="none" stroke="#000000" stroke-width="{sw:.2f}" stroke-linecap="round" stroke-linejoin="round"/>'
        return _SvgBox(w, -y_top + sw, base_b.descent, size * _AXIS_RATIO, svg)

    if node.kind in ("tilde", "widetilde"):
        y_mid = -(base_b.ascent + gap + 2.0)
        amp = max(2.2, size * 0.11)
        x0 = 0.5
        x1 = max(6.0, w - 0.5)
        xm = (x0 + x1) / 2.0
        path = (
            f"M {x0:.2f} {y_mid + amp * 0.4:.2f} "
            f"Q {(x0 + xm) / 2:.2f} {y_mid - amp:.2f}, {xm:.2f} {y_mid:.2f} "
            f"Q {(xm + x1) / 2:.2f} {y_mid + amp:.2f}, {x1:.2f} {y_mid - amp * 0.4:.2f}"
        )
        svg = base_b.svg + f'<path d="{path}" fill="none" stroke="#000000" stroke-width="{sw:.2f}" stroke-linecap="round"/>'
        return _SvgBox(w, -(y_mid - amp) + sw, base_b.descent, size * _AXIS_RATIO, svg)

    if node.kind in ("vec", "overrightarrow", "overleftarrow"):
        y = -(base_b.ascent + gap + 2.5)
        x0 = 0.5
        x1 = max(8.0, w - 0.5)
        ah = max(3.0, size * 0.15)
        if node.kind == "overleftarrow":
            arrow = f"M {x1:.2f} {y:.2f} L {x0:.2f} {y:.2f} M {x0 + ah:.2f} {y - ah * 0.65:.2f} L {x0:.2f} {y:.2f} L {x0 + ah:.2f} {y + ah * 0.65:.2f}"
        else:
            arrow = f"M {x0:.2f} {y:.2f} L {x1:.2f} {y:.2f} M {x1 - ah:.2f} {y - ah * 0.65:.2f} L {x1:.2f} {y:.2f} L {x1 - ah:.2f} {y + ah * 0.65:.2f}"
        svg = base_b.svg + f'<path d="{arrow}" fill="none" stroke="#000000" stroke-width="{sw:.2f}" stroke-linecap="round" stroke-linejoin="round"/>'
        return _SvgBox(w, -(y - ah * 0.7) + sw, base_b.descent, size * _AXIS_RATIO, svg)

    if node.kind in ("dot", "ddot"):
        y = -(base_b.ascent + gap + 1.8)
        r = max(1.2, size * 0.065)
        cx = w / 2.0
        if node.kind == "dot":
            dots = f'<circle cx="{cx:.2f}" cy="{y:.2f}" r="{r:.2f}" fill="#000000"/>'
        else:
            d = r * 2.2
            dots = (
                f'<circle cx="{cx - d:.2f}" cy="{y:.2f}" r="{r:.2f}" fill="#000000"/>'
                f'<circle cx="{cx + d:.2f}" cy="{y:.2f}" r="{r:.2f}" fill="#000000"/>'
            )
        return _SvgBox(w, -(y - r) + 1.0, base_b.descent, size * _AXIS_RATIO, base_b.svg + dots)

    if node.kind == "underbrace":
        y_top = base_b.descent + gap
        h = max(6.0, size * 0.28)
        y_mid = y_top + h * 0.5
        y_bot = y_top + h
        xm = w / 2.0
        r = min(5.0, w * 0.15)
        path = (
            f"M 0 {y_top:.2f} Q 0 {y_mid:.2f}, {r:.2f} {y_mid:.2f} "
            f"L {xm - r:.2f} {y_mid:.2f} Q {xm:.2f} {y_mid:.2f}, {xm:.2f} {y_bot:.2f} "
            f"Q {xm:.2f} {y_mid:.2f}, {xm + r:.2f} {y_mid:.2f} "
            f"L {w - r:.2f} {y_mid:.2f} Q {w:.2f} {y_mid:.2f}, {w:.2f} {y_top:.2f}"
        )
        svg = base_b.svg + f'<path d="{path}" fill="none" stroke="#000000" stroke-width="{sw:.2f}" stroke-linecap="round"/>'
        return _SvgBox(w, base_b.ascent, y_bot + 1.5, size * _AXIS_RATIO, svg)

    if node.kind == "overbrace":
        y_bot = -(base_b.ascent + gap)
        h = max(6.0, size * 0.28)
        y_mid = y_bot - h * 0.5
        y_top = y_bot - h
        xm = w / 2.0
        r = min(5.0, w * 0.15)
        path = (
            f"M 0 {y_bot:.2f} Q 0 {y_mid:.2f}, {r:.2f} {y_mid:.2f} "
            f"L {xm - r:.2f} {y_mid:.2f} Q {xm:.2f} {y_mid:.2f}, {xm:.2f} {y_top:.2f} "
            f"Q {xm:.2f} {y_mid:.2f}, {xm + r:.2f} {y_mid:.2f} "
            f"L {w - r:.2f} {y_mid:.2f} Q {w:.2f} {y_mid:.2f}, {w:.2f} {y_bot:.2f}"
        )
        svg = base_b.svg + f'<path d="{path}" fill="none" stroke="#000000" stroke-width="{sw:.2f}" stroke-linecap="round"/>'
        return _SvgBox(w, -y_top + 1.5, base_b.descent, size * _AXIS_RATIO, svg)

    return base_b


def _layout_stack(node: StackNode, size: float, *, display: bool) -> _SvgBox:
    main_b = _layout_node(node.main, size, display=display)
    sc_size = _script_size(size)
    top_b = _layout_node(node.top, sc_size, display=False) if node.top else None
    bot_b = _layout_node(node.bottom, sc_size, display=False) if node.bottom else None

    total_w = max(main_b.width, top_b.width if top_b else 0.0, bot_b.width if bot_b else 0.0)
    parts = [_shift_box(main_b, (total_w - main_b.width) / 2.0, 0.0)]
    ascent = main_b.ascent
    descent = main_b.descent
    vgap = max(2.2, size * 0.12)

    if top_b is not None:
        y = -(main_b.ascent + vgap + top_b.descent)
        parts.append(_shift_box(top_b, (total_w - top_b.width) / 2.0, y))
        ascent = max(ascent, -y + top_b.ascent)
    if bot_b is not None:
        y = main_b.descent + vgap + bot_b.ascent
        parts.append(_shift_box(bot_b, (total_w - bot_b.width) / 2.0, y))
        descent = max(descent, y + bot_b.descent)

    return _SvgBox(total_w, ascent, descent, size * _AXIS_RATIO, "".join(parts))


def _layout_env(node: EnvNode, size: float, *, display: bool) -> _SvgBox:
    env = node.env
    cell_size = max(11.0, size * 0.78) if env in ("smallmatrix", "substack") else size
    cell_display = display and env not in ("smallmatrix", "substack")

    grid: list[list[_SvgBox]] = [
        [_layout_node(cell, cell_size, display=cell_display) for cell in row]
        for row in node.rows
    ]
    n_rows = len(grid)
    n_cols = max((len(r) for r in grid), default=1)
    for r in grid:
        while len(r) < n_cols:
            r.append(_SvgBox(0.0, 0.0, 0.0, cell_size * _AXIS_RATIO, ""))

    col_widths = [max(grid[r][c].width for r in range(n_rows)) for c in range(n_cols)]
    row_ascents = [max(cell_size * _ASCENT_RATIO, *(grid[r][c].ascent for c in range(n_cols))) for r in range(n_rows)]
    row_descents = [max(cell_size * _DESCENT_RATIO, *(grid[r][c].descent for c in range(n_cols))) for r in range(n_rows)]

    row_gap = max(4.0, cell_size * (0.20 if env == "substack" else 0.36))
    if env in _CASES_ENVS:
        col_gap = max(14.0, cell_size * 0.75)
    elif env in _ALIGN_ENVS:
        col_gap = max(6.0, cell_size * 0.28)
    elif env in _MATRIX_ENVS:
        col_gap = max(12.0, cell_size * 0.65)
    else:
        col_gap = max(10.0, cell_size * 0.5)

    # Compute column x starts
    col_x: list[float] = []
    cx = 0.0
    for c in range(n_cols):
        col_x.append(cx)
        cx += col_widths[c]
        if c + 1 < n_cols:
            # In align/aligned, odd-to-even columns are separate equation blocks with wider gap
            if env in _ALIGN_ENVS and c % 2 == 1:
                cx += max(18.0, cell_size * 0.9)
            else:
                cx += col_gap
    total_w = cx

    # Compute row baselines starting from top = 0, then center vertically on math axis
    row_y: list[float] = []
    cy = 0.0
    for r in range(n_rows):
        cy += row_ascents[r]
        row_y.append(cy)
        cy += row_descents[r]
        if r + 1 < n_rows:
            cy += row_gap
    total_h = cy
    axis_y = -size * _AXIS_RATIO
    offset_y = axis_y - total_h / 2.0

    parts: list[str] = []
    for r in range(n_rows):
        y = row_y[r] + offset_y
        for c in range(n_cols):
            box = grid[r][c]
            if env in _CASES_ENVS:
                x = col_x[c]  # left-align all columns in cases
            elif env in _ALIGN_ENVS:
                # Right-align even columns (LHS before &), left-align odd columns (RHS after &)
                if c % 2 == 0:
                    x = col_x[c] + (col_widths[c] - box.width)
                else:
                    x = col_x[c]
            else:
                # Center-align matrix / gather / substack columns
                x = col_x[c] + (col_widths[c] - box.width) / 2.0
            parts.append(_shift_box(box, x, y))

    ascent = max(size * _ASCENT_RATIO, -(offset_y))
    descent = max(size * _DESCENT_RATIO, total_h + offset_y)
    grid_box = _SvgBox(total_w, ascent, descent, size * _AXIS_RATIO, "".join(parts))

    if env in _CASES_ENVS:
        if env == "rcases":
            brace = _stretchy_delim_box("}", ascent, descent, size)
            return _hbox([grid_box, brace], [4.0], base_size=size)
        brace = _stretchy_delim_box("{", ascent, descent, size)
        return _hbox([brace, grid_box], [5.0], base_size=size)

    if env in _MATRIX_ENVS:
        left_d, right_d = _MATRIX_ENVS[env]
        if left_d or right_d:
            lb = _stretchy_delim_box(left_d, ascent, descent, size)
            rb = _stretchy_delim_box(right_d, ascent, descent, size)
            return _hbox([lb, grid_box, rb], [4.0, 4.0], base_size=size)

    return grid_box


def _render_ast_to_svg(ast: MathNode, *, base_size: float = _BASE_FONT_SIZE) -> str:
    """Lay out an AST into a self-contained SVG document on pure white #FFFFFF."""
    box = _layout_node(ast, base_size, display=True)
    margin_x = 8.0
    margin_y = 6.0
    svg_w = max(16.0, box.width + 2 * margin_x)
    svg_h = max(16.0, box.ascent + box.descent + 2 * margin_y)
    origin_x = margin_x
    origin_y = margin_y + box.ascent

    return (
        f'<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{svg_w:.1f}" height="{svg_h:.1f}" '
        f'viewBox="0 0 {svg_w:.1f} {svg_h:.1f}">\n'
        f'  <rect width="100%" height="100%" fill="#FFFFFF"/>\n'
        f'  <g transform="translate({origin_x:.2f},{origin_y:.2f})">{box.svg}</g>\n'
        f"</svg>\n"
    )


# ---------------------------------------------------------------------------
# Public Display Math Renderer
# ---------------------------------------------------------------------------


def render_display_math(
    latex: str,
    assets_dir: Path | str,
    max_width_px: int = DEFAULT_MAX_WIDTH_PX,
    *,
    img_src_prefix: str = DEFAULT_IMG_SRC_PREFIX,
    force_png: bool = False,
) -> tuple[str, Path | None]:
    """Render a display math expression to either a crisp E-Ink PNG or centered XHTML.

    Returns ``(xhtml_snippet, png_path_or_none)``.
    - Complex 2D/multi-line formulas (environments, fractions, binomials, big operators
      with stacked bounds, etc.) are rendered to a deterministic, cached 4-level grayscale
      PNG inside ``assets_dir`` with width <= ``max_width_px``.
    - Simple single-line display equations render directly as clean centered XHTML
      ``<div class="math-display">...</div>`` with ``None`` as the second element.
    """
    ast = parse_latex_math(latex, allow_top_level_rows=True)
    if _is_empty_node(ast):
        return "", None

    if not force_png and not _ast_has_complex_2d(ast):
        inner = _render_xhtml_node(ast, compact=False, in_script=False)
        return f'<div class="math-display"><span class="math">{inner}</span></div>', None

    out_dir = Path(assets_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    cleaned = _strip_latex_comments(_strip_outer_delimiters(html.unescape(latex or "")))
    digest = hashlib.sha256(f"{_RENDER_VERSION}|w={max_width_px}|{cleaned}".encode("utf-8")).hexdigest()[:16]
    filename = f"math_{digest}.png"
    target_path = out_dir / filename

    if not (target_path.is_file() and target_path.stat().st_size > 0):
        svg_doc = _render_ast_to_svg(ast)
        finalize_math_svg_to_png(
            svg_doc,
            target_path,
            max_width_px=max_width_px,
            padding_px=6,
            render_scale=2.0,
        )

    alt_text = html.escape(render_math_alt_text(cleaned), quote=True)
    prefix = img_src_prefix
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    src = f"{prefix}{filename}"
    xhtml = f'<figure class="formula math-block"><img src="{src}" alt="{alt_text}" class="math-img" /></figure>'
    return xhtml, target_path


# ---------------------------------------------------------------------------
# HTML / XHTML Fragment Math Processor
# ---------------------------------------------------------------------------

_PROTECTED_TAGS = frozenset({"pre", "code", "script", "style"})
_MATH_SPAN_CLASSES = frozenset({"tex-span", "tex-formula", "math-tex", "katex"})
_TAG_TOKEN_RE = re.compile(r"(<!--.*?-->|<!\[CDATA\[.*?\]\]>|<[^>]+>)", re.DOTALL)
_CLASS_ATTR_RE = re.compile(r'\bclass\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', re.IGNORECASE)
_COMPLEX_ENV_RE = re.compile(
    r"\\begin\s*\{(?:" + "|".join(re.escape(e) for e in sorted(_ALL_COMPLEX_ENVS)) + r")\}"
)

# Precedence-ordered math delimiters:
# 1. Codeforces 6-dollar display: $$$$$$...$$$$$$
# 2. Codeforces 3-dollar inline:  $$$...$$$
# 3. Standard 2-dollar display:   $$...$$
# 4. LaTeX bracket display:       \[...\]
# 5. LaTeX paren inline:          \(...\)
_DELIM_MATH_RE = re.compile(
    r"(?P<cf_display>\${6}(?P<cf_display_body>.+?)\${6})"
    r"|(?P<cf_inline>\${3}(?P<cf_inline_body>.+?)\${3})"
    r"|(?P<dd_display>\${2}(?P<dd_display_body>.+?)\${2})"
    r"|(?P<brk_display>\\\[(?P<brk_display_body>.+?)\\\])"
    r"|(?P<par_inline>\\\((?P<par_inline_body>.+?)\\\))",
    re.DOTALL,
)

# Standalone paragraph wrapping a single display math formula
_STANDALONE_P_DISPLAY_RE = re.compile(
    r"<p(?:\s+[^>]*)?>\s*(?:"
    r"\${6}(?P<cf6>.+?)\${6}"
    r"|\${2}(?P<dd>.+?)\${2}"
    r"|\\\[(?P<brk>.+?)\\\]"
    r")\s*</p>",
    re.DOTALL | re.IGNORECASE,
)

# Matches a <p>...</p> that contains a block display math element inside it
_P_WITH_MATH_DIV_RE = re.compile(
    r'<p(?P<pattrs>(?:\s+[^>]*)?)>(?P<pinner>(?:(?!</p>).)*?(?:<div class="math-(?:block|display)">|<figure class="formula math-block">).*?</p>)',
    re.DOTALL | re.IGNORECASE,
)
_MATH_DIV_RE = re.compile(
    r'<div class="math-(?:block|display)">.*?</div>|<figure class="formula math-block">.*?</figure>',
    re.DOTALL,
)


def _extract_tag_info(tag_token: str) -> tuple[str, bool, bool, set[str]]:
    """Return ``(tag_name_lower, is_closing, is_self_closing, class_set)``."""
    if tag_token.startswith("<!--") or tag_token.startswith("<!") or tag_token.startswith("<?"):
        return ("", False, True, set())
    inner = tag_token[1:-1].strip()
    if not inner:
        return ("", False, True, set())
    is_closing = inner.startswith("/")
    is_self_closing = inner.endswith("/")
    if is_closing:
        inner = inner[1:].lstrip()
    if is_self_closing:
        inner = inner[:-1].rstrip()
    m_name = re.match(r"([a-zA-Z][a-zA-Z0-9:_-]*)", inner)
    if not m_name:
        return ("", is_closing, is_self_closing, set())
    tag_name = m_name.group(1).lower()
    classes: set[str] = set()
    if not is_closing:
        m_cls = _CLASS_ATTR_RE.search(inner)
        if m_cls:
            cls_val = m_cls.group(1) if m_cls.group(1) is not None else m_cls.group(2)
            classes = {c.strip().lower() for c in cls_val.split() if c.strip()}
    return (tag_name, is_closing, is_self_closing, classes)


_NON_XML_ENTITY_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|apos);)([a-zA-Z][a-zA-Z0-9]+|#\d+|#x[0-9a-fA-F]+);")


def _resolve_html_entities_to_utf8(s: str) -> str:
    """Convert HTML named/numeric entities (e.g. &ge;, &le;, &nbsp;, &thinsp;) to UTF-8
    while keeping XML built-in entities (&amp;, &lt;, &gt;, &quot;, &apos;) intact for Expat."""
    if "&" not in s:
        return s

    def _sub(m: re.Match[str]) -> str:
        raw = m.group(0)
        resolved = html.unescape(raw)
        if resolved == raw:
            return raw
        if resolved in ("<", ">", "&"):
            return html.escape(resolved, quote=False)
        return resolved

    return _NON_XML_ENTITY_RE.sub(_sub, s)


def _normalize_rendered_tex_span_html(inner_html: str) -> str:
    """Preserve already-rendered Codeforces HTML inside ``.tex-span`` cleanly as XHTML."""
    # Resolve HTML named entities (&ge;, &le;, &thinsp;, &minus;, etc.) to UTF-8 for strict Expat XML
    work = _resolve_html_entities_to_utf8(inner_html)
    # Replace thin/non-breaking spaces with clean ASCII spaces, keep <i>/<sup>/<sub>/<b>
    work = work.replace("\u2009", " ").replace("\u202f", " ").replace("\u00a0", " ")
    # Normalize font/span wrappers while keeping semantic <i>, <sup>, <sub>, <b>
    work = re.sub(r"</?span\b[^>]*>", "", work, flags=re.IGNORECASE)
    work = re.sub(r"<em\b[^>]*>", "<i>", work, flags=re.IGNORECASE)
    work = re.sub(r"</em>", "</i>", work, flags=re.IGNORECASE)
    work = re.sub(r"<strong\b[^>]*>", "<b>", work, flags=re.IGNORECASE)
    work = re.sub(r"</strong>", "</b>", work, flags=re.IGNORECASE)
    work = re.sub(r"<(i|b|sup|sub)\b[^>]*>", r"<\1>", work, flags=re.IGNORECASE)
    work = re.sub(r"</(i|b|sup|sub)>", lambda m: f"</{m.group(1).lower()}>", work, flags=re.IGNORECASE)
    # Replace common hyphen-minus between spaces with proper Unicode minus
    work = re.sub(r" - ", " − ", work)
    work = _cleanup_xhtml_spacing(work)
    return f'<span class="math math-inline">{work}</span>' if work else ""


def _wrap_stray_prose_symbols(text: str) -> str:
    """Wrap stray Greek, floor/ceil, angle, blackboard, or slanted inequality glyphs
    in running prose outside math with ``<span class="sym">`` (x4c_epub_spec.md §2.3)."""
    if not text or not _PROSE_SYM_RE.search(text):
        return text
    return _PROSE_SYM_RE.sub(r'<span class="sym">\1</span>', text)


def _convert_tex_span_element(
    tag_name: str,
    inner_html: str,
    assets_dir: Path,
    max_width_px: int,
    img_src_prefix: str,
    generated: list[Path],
) -> str:
    """Convert a ``.tex-span`` / ``.tex-formula`` / ``.math-tex`` / ``.katex`` element."""
    plain_text = html.unescape(_TAG_STRIP_RE.sub("", inner_html)).strip()
    if not plain_text:
        return ""

    has_latex = (
        "\\" in plain_text
        or "{" in plain_text
        or "}" in plain_text
        or "^" in plain_text
        or "_" in plain_text
        or "$$" in plain_text
    )
    if not has_latex:
        # Codeforces pre-rendered HTML span (<i>, <sup>, <sub>)
        if tag_name == "div":
            inner = _normalize_rendered_tex_span_html(inner_html)
            inner = re.sub(r'^<span class="math math-inline">(.*)</span>$', r"\1", inner, flags=re.DOTALL)
            return f'<div class="math-display"><span class="math">{inner}</span></div>'
        return _normalize_rendered_tex_span_html(inner_html)

    # Convert HTML <sup>/<sub> inside mixed spans back to LaTeX scripts before parsing
    work = inner_html
    work = re.sub(
        r"<sup\b[^>]*>(.*?)</sup>",
        lambda m: "^{" + html.unescape(_TAG_STRIP_RE.sub("", m.group(1))) + "}",
        work,
        flags=re.DOTALL | re.IGNORECASE,
    )
    work = re.sub(
        r"<sub\b[^>]*>(.*?)</sub>",
        lambda m: "_{" + html.unescape(_TAG_STRIP_RE.sub("", m.group(1))) + "}",
        work,
        flags=re.DOTALL | re.IGNORECASE,
    )
    latex = html.unescape(_TAG_STRIP_RE.sub("", work)).strip()

    is_display = tag_name == "div" or latex.startswith("$$$$$$") or latex.startswith("$$") or latex.startswith("\\[") or bool(_COMPLEX_ENV_RE.search(latex))
    if is_display:
        snippet, png_path = render_display_math(
            latex,
            assets_dir,
            max_width_px=max_width_px,
            img_src_prefix=img_src_prefix,
        )
        if png_path is not None:
            generated.append(png_path)
        return snippet
    return render_inline_math_xhtml(latex)


def _split_paragraphs_around_math_divs(xhtml: str) -> str:
    """Ensure block display math is never nested inside `<p>...</p>`."""
    if '<div class="math-' not in xhtml and '<figure class="formula math-block">' not in xhtml:
        return xhtml

    def _split_p(match: re.Match[str]) -> str:
        pattrs = match.group("pattrs") or ""
        pinner = match.group("pinner")
        # Remove the trailing </p> captured in pinner
        if pinner.lower().endswith("</p>"):
            pinner = pinner[:-4]
        out_chunks: list[str] = []
        last = 0
        for dm in _MATH_DIV_RE.finditer(pinner):
            before = pinner[last : dm.start()].strip()
            if before:
                out_chunks.append(f"<p{pattrs}>{before}</p>")
            out_chunks.append(dm.group(0))
            last = dm.end()
        after = pinner[last:].strip()
        if after:
            out_chunks.append(f"<p{pattrs}>{after}</p>")
        return "".join(out_chunks)

    return _P_WITH_MATH_DIV_RE.sub(_split_p, xhtml)


def process_xhtml_fragment_math(
    xhtml_or_html: str,
    assets_dir: Path | str,
    *,
    max_width_px: int = DEFAULT_MAX_WIDTH_PX,
    img_src_prefix: str = DEFAULT_IMG_SRC_PREFIX,
) -> tuple[str, list[Path]]:
    """Process all LaTeX and ``.tex-span`` math inside an XHTML/HTML fragment.

    NEVER modifies content inside ``<pre>``, ``<code>``, ``<script>``, or ``<style>``
    elements or inside HTML tag attributes. Returns ``(processed_xhtml, png_paths)``.
    """
    if not xhtml_or_html:
        return "", []

    out_dir = Path(assets_dir)
    generated: list[Path] = []
    tokens = _TAG_TOKEN_RE.split(xhtml_or_html)
    n_tok = len(tokens)
    out: list[str] = []

    protected_stack: list[str] = []
    sym_exempt_stack: list[str] = []
    i = 0

    def _replace_text_math(text_chunk: str, *, wrap_prose_syms: bool) -> str:
        if "$" not in text_chunk and "\\[" not in text_chunk and "\\(" not in text_chunk:
            return _wrap_stray_prose_symbols(text_chunk) if wrap_prose_syms else text_chunk

        out_parts: list[str] = []
        last = 0
        for m in _DELIM_MATH_RE.finditer(text_chunk):
            before = text_chunk[last : m.start()]
            if before:
                out_parts.append(_wrap_stray_prose_symbols(before) if wrap_prose_syms else before)
            if m.group("cf_display") is not None:
                body = m.group("cf_display_body")
                snippet, p = render_display_math(
                    body, out_dir, max_width_px=max_width_px, img_src_prefix=img_src_prefix
                )
                if p is not None:
                    generated.append(p)
                out_parts.append(snippet)
            elif m.group("dd_display") is not None:
                body = m.group("dd_display_body")
                snippet, p = render_display_math(
                    body, out_dir, max_width_px=max_width_px, img_src_prefix=img_src_prefix
                )
                if p is not None:
                    generated.append(p)
                out_parts.append(snippet)
            elif m.group("brk_display") is not None:
                body = m.group("brk_display_body")
                snippet, p = render_display_math(
                    body, out_dir, max_width_px=max_width_px, img_src_prefix=img_src_prefix
                )
                if p is not None:
                    generated.append(p)
                out_parts.append(snippet)
            elif m.group("cf_inline") is not None:
                body = m.group("cf_inline_body")
                if _COMPLEX_ENV_RE.search(html.unescape(body)):
                    snippet, p = render_display_math(
                        body, out_dir, max_width_px=max_width_px, img_src_prefix=img_src_prefix
                    )
                    if p is not None:
                        generated.append(p)
                    out_parts.append(snippet)
                else:
                    out_parts.append(render_inline_math_xhtml(body))
            elif m.group("par_inline") is not None:
                body = m.group("par_inline_body")
                if _COMPLEX_ENV_RE.search(html.unescape(body)):
                    snippet, p = render_display_math(
                        body, out_dir, max_width_px=max_width_px, img_src_prefix=img_src_prefix
                    )
                    if p is not None:
                        generated.append(p)
                    out_parts.append(snippet)
                else:
                    out_parts.append(render_inline_math_xhtml(body))
            else:
                out_parts.append(m.group(0))
            last = m.end()
        tail = text_chunk[last:]
        if tail:
            out_parts.append(_wrap_stray_prose_symbols(tail) if wrap_prose_syms else tail)
        return "".join(out_parts)

    while i < n_tok:
        tok = tokens[i]
        if not tok:
            i += 1
            continue

        # Tag / comment / CDATA token
        if tok.startswith("<"):
            tag_name, is_closing, is_self_closing, classes = _extract_tag_info(tok)

            # Track protected tags (<pre>, <code>, <script>, <style>)
            if tag_name in _PROTECTED_TAGS:
                if not is_closing and not is_self_closing:
                    protected_stack.append(tag_name)
                elif is_closing and protected_stack:
                    # Pop matching tag cleanly
                    for k in range(len(protected_stack) - 1, -1, -1):
                        if protected_stack[k] == tag_name:
                            del protected_stack[k:]
                            break
                out.append(tok)
                i += 1
                continue

            if protected_stack:
                out.append(tok)
                i += 1
                continue

            # Track tags that already use EduMath (headings, existing .math/.sym spans) so we don't double-wrap .sym
            is_sym_exempt = tag_name in ("h1", "h2", "h3", "h4") or bool(classes & {"math", "math-inline", "sym"})
            if not is_closing and not is_self_closing and is_sym_exempt:
                sym_exempt_stack.append(tag_name)
            elif is_closing and sym_exempt_stack and sym_exempt_stack[-1] == tag_name:
                sym_exempt_stack.pop()

            # Capture balanced .tex-span / .tex-formula / .math-tex / .katex element
            if not is_closing and not is_self_closing and tag_name in ("span", "div") and (classes & _MATH_SPAN_CLASSES):
                depth = 1
                j = i + 1
                inner_parts: list[str] = []
                while j < n_tok and depth > 0:
                    sub_tok = tokens[j]
                    if sub_tok.startswith("<"):
                        sub_name, sub_close, sub_self, _ = _extract_tag_info(sub_tok)
                        if sub_name == tag_name and not sub_self:
                            if sub_close:
                                depth -= 1
                                if depth == 0:
                                    j += 1
                                    break
                            else:
                                depth += 1
                    inner_parts.append(sub_tok)
                    j += 1
                converted = _convert_tex_span_element(
                    tag_name,
                    "".join(inner_parts),
                    out_dir,
                    max_width_px,
                    img_src_prefix,
                    generated,
                )
                out.append(converted)
                i = j
                continue

            out.append(tok)
            i += 1
            continue

        # Text node
        if protected_stack:
            out.append(tok)
        else:
            out.append(_replace_text_math(tok, wrap_prose_syms=(not sym_exempt_stack)))
        i += 1

    result = _split_paragraphs_around_math_divs("".join(out))

    # Deduplicate generated PNG paths while preserving encounter order
    seen: set[Path] = set()
    unique_paths: list[Path] = []
    for p in generated:
        if p not in seen:
            seen.add(p)
            unique_paths.append(p)

    return result, unique_paths
