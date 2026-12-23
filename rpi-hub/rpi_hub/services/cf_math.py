"""LaTeX / MathJax / Codeforces `.tex-span` converter for e-ink readers.

Converts math expressions to crisp UTF-8 Unicode (default) or plain ASCII fallback
so theoretical EDU lectures render cleanly on monochrome E-Ink displays without
needing a heavyweight math typesetting engine.
"""

from __future__ import annotations

import html
import re

# Unicode superscript and subscript translation maps
_SUP_MAP: dict[str, str] = {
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
    "k": "ᵏ",
    "m": "ᵐ",
    "x": "ˣ",
    "y": "ʸ",
    "a": "ᵃ",
    "b": "ᵇ",
    "c": "ᶜ",
    "d": "ᵈ",
    "e": "ᵉ",
    "r": "ʳ",
    "t": "ᵗ",
}

_SUB_MAP: dict[str, str] = {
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

_UNICODE_COMMANDS: dict[str, str] = {
    # Comparison & relations
    "le": "≤",
    "leq": "≤",
    "leqslant": "≤",
    "ge": "≥",
    "geq": "≥",
    "geqslant": "≥",
    "ne": "≠",
    "neq": "≠",
    "approx": "≈",
    "equiv": "≡",
    "sim": "∼",
    "simeq": "≃",
    "cong": "≅",
    "propto": "∝",
    "ll": "≪",
    "gg": "≫",
    "mid": "∣",
    # Operators
    "times": "×",
    "cdot": "·",
    "div": "÷",
    "pm": "±",
    "mp": "∓",
    "oplus": "⊕",
    "ominus": "⊖",
    "otimes": "⊗",
    "circ": "∘",
    "bullet": "•",
    "star": "⋆",
    "setminus": "∖",
    "land": "∧",
    "lor": "∨",
    "lnot": "¬",
    "neg": "¬",
    # Constants / big operators
    "infty": "∞",
    "sum": "∑",
    "prod": "∏",
    "int": "∫",
    "partial": "∂",
    "nabla": "∇",
    # Arrows
    "to": "→",
    "rightarrow": "→",
    "gets": "←",
    "leftarrow": "←",
    "leftrightarrow": "↔",
    "iff": "↔",
    "implies": "⇒",
    "Rightarrow": "⇒",
    "Leftarrow": "⇐",
    "Leftrightarrow": "⇔",
    "mapsto": "↦",
    "uparrow": "↑",
    "downarrow": "↓",
    # Floor / ceiling / brackets
    "lfloor": "⌊",
    "rfloor": "⌋",
    "lceil": "⌈",
    "rceil": "⌉",
    "langle": "⟨",
    "rangle": "⟩",
    # Sets & logic
    "in": "∈",
    "notin": "∉",
    "ni": "∋",
    "subset": "⊂",
    "subseteq": "⊆",
    "supset": "⊃",
    "supseteq": "⊇",
    "cup": "∪",
    "cap": "∩",
    "bigcup": "⋃",
    "bigcap": "⋂",
    "emptyset": "∅",
    "varnothing": "∅",
    "forall": "∀",
    "exists": "∃",
    "nexists": "∄",
    # Ellipsis & spacing
    "dots": "…",
    "ldots": "…",
    "cdots": "…",
    "vdots": "⋮",
    "ddots": "⋱",
    "quad": " ",
    "qquad": "  ",
    "enspace": " ",
    "thinspace": "",
    "space": " ",
    # Math functions (kept readable)
    "log": "log",
    "ln": "ln",
    "lg": "lg",
    "exp": "exp",
    "sin": "sin",
    "cos": "cos",
    "tan": "tan",
    "cot": "cot",
    "min": "min",
    "max": "max",
    "gcd": "gcd",
    "lcm": "lcm",
    "sup": "sup",
    "inf": "inf",
    "lim": "lim",
    "deg": "deg",
    "dim": "dim",
    "det": "det",
    "mod": "mod",
    "bmod": "mod",
    "xor": "xor",
    # Greek lowercase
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
    "sigma": "σ",
    "tau": "τ",
    "upsilon": "υ",
    "phi": "φ",
    "varphi": "φ",
    "chi": "χ",
    "psi": "ψ",
    "omega": "ω",
    # Greek uppercase
    "Gamma": "Γ",
    "Delta": "Δ",
    "Theta": "Θ",
    "Lambda": "Λ",
    "Xi": "Ξ",
    "Pi": "Π",
    "Sigma": "Σ",
    "Phi": "Φ",
    "Psi": "Ψ",
    "Omega": "Ω",
    # Blackboard / special
    "mathbb": "",
    "mathcal": "",
    "mathfrak": "",
}

_ASCII_COMMANDS: dict[str, str] = {
    "le": "<=",
    "leq": "<=",
    "leqslant": "<=",
    "ge": ">=",
    "geq": ">=",
    "geqslant": ">=",
    "ne": "!=",
    "neq": "!=",
    "approx": "~",
    "equiv": "===",
    "sim": "~",
    "simeq": "~=",
    "cong": "~=",
    "propto": "prop",
    "ll": "<<",
    "gg": ">>",
    "mid": "|",
    "times": "*",
    "cdot": "*",
    "div": "/",
    "pm": "+/-",
    "mp": "-/+",
    "oplus": "XOR",
    "ominus": "-",
    "otimes": "x",
    "circ": "o",
    "bullet": "*",
    "star": "*",
    "setminus": "\\",
    "land": "AND",
    "lor": "OR",
    "lnot": "NOT",
    "neg": "NOT",
    "infty": "inf",
    "sum": "sum",
    "prod": "prod",
    "int": "int",
    "partial": "d",
    "nabla": "nabla",
    "to": "->",
    "rightarrow": "->",
    "gets": "<-",
    "leftarrow": "<-",
    "leftrightarrow": "<->",
    "iff": "<->",
    "implies": "=>",
    "Rightarrow": "=>",
    "Leftarrow": "<=",
    "Leftrightarrow": "<=>",
    "mapsto": "|->",
    "uparrow": "^",
    "downarrow": "v",
    "lfloor": "floor(",
    "rfloor": ")",
    "lceil": "ceil(",
    "rceil": ")",
    "langle": "<",
    "rangle": ">",
    "in": "in",
    "notin": "not in",
    "ni": "contains",
    "subset": "subset",
    "subseteq": "subset=",
    "supset": "supset",
    "supseteq": "supset=",
    "cup": "U",
    "cap": "n",
    "bigcup": "U",
    "bigcap": "n",
    "emptyset": "{}",
    "varnothing": "{}",
    "forall": "forall",
    "exists": "exists",
    "nexists": "!exists",
    "dots": "...",
    "ldots": "...",
    "cdots": "...",
    "vdots": "...",
    "ddots": "...",
    "quad": " ",
    "qquad": "  ",
    "enspace": " ",
    "thinspace": "",
    "space": " ",
    "log": "log",
    "ln": "ln",
    "lg": "lg",
    "exp": "exp",
    "sin": "sin",
    "cos": "cos",
    "tan": "tan",
    "cot": "cot",
    "min": "min",
    "max": "max",
    "gcd": "gcd",
    "lcm": "lcm",
    "sup": "sup",
    "inf": "inf",
    "lim": "lim",
    "deg": "deg",
    "dim": "dim",
    "det": "det",
    "mod": "mod",
    "bmod": "mod",
    "xor": "xor",
}

_TEXT_WRAPPER_CMDS = {
    "text",
    "textrm",
    "textbf",
    "textit",
    "texttt",
    "mathrm",
    "mathbf",
    "mathit",
    "mathtt",
    "mathsf",
    "operatorname",
    "mbox",
    "hbox",
    "overline",
    "underline",
    "hat",
    "tilde",
    "vec",
    "bar",
    "dot",
    "ddot",
    "boldsymbol",
    "bm",
}

_STRIP_CMDS = {"left", "right", "big", "Big", "bigg", "Bigg", "limits", "nolimits", "displaystyle"}

_CF_DOLLAR_RE = re.compile(r"\$\$\$(.+?)\$\$\$", re.DOTALL)
_DISPLAY_BRACKET_RE = re.compile(r"\\\[(.+?)\\\]", re.DOTALL)
_INLINE_PAREN_RE = re.compile(r"\\\((.+?)\\\)", re.DOTALL)
_DOUBLE_DOLLAR_RE = re.compile(r"\$\$(.+?)\$\$", re.DOTALL)
_TEX_SPAN_RE = re.compile(
    r'<(?P<tag>span|div)\b[^>]*\bclass=["\'][^"\']*\b(?:tex-span|tex-formula|math-tex|katex)\b[^"\']*["\'][^>]*>(?P<inner>.*?)</(?P=tag)>',
    re.DOTALL | re.IGNORECASE,
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SUP_HTML_RE = re.compile(r"<sup[^>]*>(.*?)</sup>", re.DOTALL | re.IGNORECASE)
_SUB_HTML_RE = re.compile(r"<sub[^>]*>(.*?)</sub>", re.DOTALL | re.IGNORECASE)
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")


def _read_braced(s: str, idx: int) -> tuple[str, int]:
    """Read a balanced `{...}` group starting at `idx`, or return a single token."""
    n = len(s)
    while idx < n and s[idx].isspace():
        idx += 1
    if idx >= n:
        return "", idx
    if s[idx] == "{":
        depth = 1
        pos = idx + 1
        while pos < n and depth > 0:
            ch = s[pos]
            if ch == "\\" and pos + 1 < n:
                pos += 2
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            pos += 1
        return s[idx + 1 : pos - 1 if depth == 0 else pos], pos
    if s[idx] == "\\":
        pos = idx + 1
        while pos < n and s[pos].isalpha():
            pos += 1
        if pos == idx + 1 and pos < n:
            pos += 1
        return s[idx:pos], pos
    return s[idx], idx + 1


def _to_script(text: str, mapping: dict[str, str], prefix: str, mode: str) -> str:
    stripped = text.strip()
    if not stripped:
        return ""
    if mode != "unicode":
        return f"{prefix}{stripped}" if len(stripped) == 1 else f"{prefix}({stripped})"
    out: list[str] = []
    for ch in stripped:
        mapped = mapping.get(ch)
        if mapped is None:
            return f"{prefix}{stripped}" if len(stripped) == 1 else f"{prefix}({stripped})"
        out.append(mapped)
    return "".join(out)


def _needs_parens(expr: str) -> bool:
    e = expr.strip()
    if len(e) <= 1:
        return False
    if e.startswith("(") and e.endswith(")"):
        return False
    return any(op in e for op in (" ", "+", "-", "−", "*", "×", "/", "·"))


def _convert_latex_tokens(expr: str, mode: str) -> str:
    cmd_map = _UNICODE_COMMANDS if mode == "unicode" else _ASCII_COMMANDS
    out: list[str] = []
    i = 0
    n = len(expr)

    while i < n:
        ch = expr[i]
        if ch == "\\":
            i += 1
            if i >= n:
                break
            nxt = expr[i]
            # Escaped punctuation / spacing commands
            if not nxt.isalpha():
                if nxt in ("{", "}", "%", "$", "_", "#", "&"):
                    out.append(nxt)
                elif nxt in (",", ";", ":", "!"):
                    out.append(" " if nxt in (";", ":") else "")
                elif nxt == " ":
                    out.append(" ")
                elif nxt == "\\":
                    out.append("\n")
                else:
                    out.append(nxt)
                i += 1
                continue

            start = i
            while i < n and expr[i].isalpha():
                i += 1
            cmd = expr[start:i]

            if cmd in _STRIP_CMDS:
                continue

            if cmd in ("frac", "dfrac", "tfrac"):
                num_raw, i = _read_braced(expr, i)
                den_raw, i = _read_braced(expr, i)
                num = _convert_latex_tokens(num_raw, mode).strip()
                den = _convert_latex_tokens(den_raw, mode).strip()
                if _needs_parens(num):
                    num = f"({num})"
                if _needs_parens(den):
                    den = f"({den})"
                out.append(f"{num}/{den}")
                continue

            if cmd == "sqrt":
                # Optional root degree [n]
                j = i
                while j < n and expr[j].isspace():
                    j += 1
                degree = ""
                if j < n and expr[j] == "[":
                    end_br = expr.find("]", j + 1)
                    if end_br != -1:
                        degree = _convert_latex_tokens(expr[j + 1 : end_br], mode).strip()
                        i = end_br + 1
                arg_raw, i = _read_braced(expr, i)
                arg = _convert_latex_tokens(arg_raw, mode).strip()
                if degree:
                    out.append(f"root({degree}, {arg})")
                elif mode == "unicode":
                    out.append(f"√({arg})" if _needs_parens(arg) or len(arg) > 1 else f"√{arg}")
                else:
                    out.append(f"sqrt({arg})")
                continue

            if cmd in ("binom", "dbinom", "tbinom"):
                top_raw, i = _read_braced(expr, i)
                bot_raw, i = _read_braced(expr, i)
                top = _convert_latex_tokens(top_raw, mode).strip()
                bot = _convert_latex_tokens(bot_raw, mode).strip()
                out.append(f"C({top}, {bot})")
                continue

            if cmd == "pmod":
                arg_raw, i = _read_braced(expr, i)
                arg = _convert_latex_tokens(arg_raw, mode).strip()
                out.append(f" (mod {arg})")
                continue

            if cmd in _TEXT_WRAPPER_CMDS:
                arg_raw, i = _read_braced(expr, i)
                inner = _convert_latex_tokens(arg_raw, mode)
                if cmd == "overline":
                    out.append(inner)
                else:
                    out.append(inner)
                continue

            if cmd in cmd_map:
                mapped = cmd_map[cmd]
                # Ensure separation between adjacent alphabetic tokens (e.g. `a \in S`)
                if mapped and mapped[0].isalpha() and out and out[-1] and out[-1][-1].isalnum():
                    out.append(" ")
                out.append(mapped)
                if mapped and mapped[-1].isalpha() and i < n and expr[i].isalnum():
                    out.append(" ")
                continue

            # Unknown LaTeX command: keep name cleanly in ASCII fallback or strip backslash
            out.append(cmd)
            continue

        if ch == "^":
            arg_raw, i = _read_braced(expr, i + 1)
            arg = _convert_latex_tokens(arg_raw, mode)
            out.append(_to_script(arg, _SUP_MAP, "^", mode))
            continue

        if ch == "_":
            arg_raw, i = _read_braced(expr, i + 1)
            arg = _convert_latex_tokens(arg_raw, mode)
            out.append(_to_script(arg, _SUB_MAP, "_", mode))
            continue

        if ch == "{":
            inner_raw, i = _read_braced(expr, i)
            out.append(_convert_latex_tokens(inner_raw, mode))
            continue

        if ch == "}":
            i += 1
            continue

        if ch == "~":
            out.append(" ")
            i += 1
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def convert_latex(expr: str, mode: str = "unicode") -> str:
    """Convert a raw LaTeX math expression to readable UTF-8 Unicode or ASCII."""
    resolved_mode = "ascii" if (mode or "").lower() == "ascii" else "unicode"
    text = html.unescape(expr or "")
    converted = _convert_latex_tokens(text, resolved_mode)
    # Normalize ASCII minus between tokens only gently; keep negative numbers intact
    lines = [_MULTI_SPACE_RE.sub(" ", line).strip() for line in converted.split("\n")]
    return "\n".join(line for line in lines if line != "")


def _convert_tex_span_inner(inner_html: str, mode: str) -> str:
    resolved_mode = "ascii" if (mode or "").lower() == "ascii" else "unicode"
    work = inner_html
    work = _SUP_HTML_RE.sub(
        lambda m: _to_script(
            _HTML_TAG_RE.sub("", html.unescape(m.group(1))),
            _SUP_MAP,
            "^",
            resolved_mode,
        ),
        work,
    )
    work = _SUB_HTML_RE.sub(
        lambda m: _to_script(
            _HTML_TAG_RE.sub("", html.unescape(m.group(1))),
            _SUB_MAP,
            "_",
            resolved_mode,
        ),
        work,
    )
    plain = _HTML_TAG_RE.sub("", work)
    plain = html.unescape(plain)
    if "\\" in plain or "{" in plain or "^" in plain or "_" in plain:
        return convert_latex(plain, resolved_mode)
    return _MULTI_SPACE_RE.sub(" ", plain).strip()


def convert_html_math(html_str: str, mode: str = "unicode") -> str:
    """Replace Codeforces `.tex-span` elements and `$$$...$$$` / LaTeX delimiters in HTML or text."""
    if not html_str:
        return ""
    resolved_mode = "ascii" if (mode or "").lower() == "ascii" else "unicode"

    out = _TEX_SPAN_RE.sub(
        lambda m: html.escape(_convert_tex_span_inner(m.group("inner"), resolved_mode)),
        html_str,
    )
    out = _CF_DOLLAR_RE.sub(lambda m: convert_latex(m.group(1), resolved_mode), out)
    out = _DOUBLE_DOLLAR_RE.sub(lambda m: f"\n{convert_latex(m.group(1), resolved_mode)}\n", out)
    out = _DISPLAY_BRACKET_RE.sub(lambda m: f"\n{convert_latex(m.group(1), resolved_mode)}\n", out)
    out = _INLINE_PAREN_RE.sub(lambda m: convert_latex(m.group(1), resolved_mode), out)
    return out


def convert_text_math(text: str, mode: str = "unicode") -> str:
    """Replace `$$$...$$$`, `$$...$$`, `\\[...\\]`, `\\(...\\)` math in plain text / Markdown."""
    if not text:
        return ""
    resolved_mode = "ascii" if (mode or "").lower() == "ascii" else "unicode"
    out = _CF_DOLLAR_RE.sub(lambda m: convert_latex(m.group(1), resolved_mode), text)
    out = _DOUBLE_DOLLAR_RE.sub(lambda m: f"\n{convert_latex(m.group(1), resolved_mode)}\n", out)
    out = _DISPLAY_BRACKET_RE.sub(lambda m: f"\n{convert_latex(m.group(1), resolved_mode)}\n", out)
    out = _INLINE_PAREN_RE.sub(lambda m: convert_latex(m.group(1), resolved_mode), out)
    return out
