"""Comprehensive pytest suite for math_pipeline, code_formatter, and image_processor.

Covers real Codeforces EDU competitive programming formulas across all major topics
(Suffix Array, Segment Tree, DSU, Binary Search, Two Pointers, Z-function, Prefix Sums,
Graph Theory, Dynamic Programming), CrossPoint 2.1.0 X4C XML/glyph/PNG invariants,
C++/Python narrow-screen code wrapping, and E-Ink image processing.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import xml.parsers.expat
from pathlib import Path

import pytest

_SRC_DIR = Path(__file__).resolve().parent.parent / "src"
_FONTS_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from code_formatter import (  # noqa: E402
    DEFAULT_CONTINUATION_MARKER,
    DEFAULT_MAX_COLS,
    format_code_block,
    format_code_blocks_in_xhtml,
    normalize_code_text,
    wrap_code,
    wrap_code_line,
)
from image_processor import (  # noqa: E402
    DEFAULT_MAX_HEIGHT_PX,
    DEFAULT_MAX_WIDTH_PX,
    get_unique_gray_levels,
    process_image,
    process_image_to_eink_png,
    read_png_info,
)
from math_pipeline import (  # noqa: E402
    DEFAULT_MAX_WIDTH_PX as MATH_MAX_WIDTH_PX,
    _TtfMetrics,
    is_complex_display_math,
    process_xhtml_fragment_math,
    render_display_math,
    render_inline_math_xhtml,
    render_math_alt_text,
)

_RAW_LATEX_CMD_RE = re.compile(r"\\[a-zA-Z]+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_NESTED_SCRIPT_RE = re.compile(r"<(sup|sub)\b[^>]*>(?:(?!</\1>).)*?<(sup|sub)\b", re.DOTALL)


def _assert_valid_expat_fragment(xhtml: str) -> None:
    """Parse an XHTML fragment with libexpat (the exact XML parser CrossPoint uses)."""
    wrapped = f"<root>{xhtml}</root>".encode("utf-8")
    parser = xml.parsers.expat.ParserCreate()
    parser.Parse(wrapped, True)


def _strip_tags(xhtml: str) -> str:
    return _HTML_TAG_RE.sub("", xhtml)


def _assert_no_latex_leaks(text: str, *, allow_set_braces: bool = False) -> None:
    assert "$$" not in text, f"Raw dollar delimiter leaked: {text!r}"
    assert not _RAW_LATEX_CMD_RE.search(text), f"Raw LaTeX command leaked: {text!r}"
    if not allow_set_braces:
        assert "{" not in text and "}" not in text, f"Stray curly brace leaked: {text!r}"


# ===========================================================================
# 1. Inline Math XHTML Rendering across Codeforces EDU Topics
# ===========================================================================


@pytest.mark.parametrize(
    "topic,latex,expected_substrings,allow_set_braces",
    [
        # Suffix Array
        (
            "suffix_array_pair",
            r"(c[p[i]], c[(p[i] + 2^k) \bmod n])",
            ["<i>c</i>", "<i>p</i>", "2<sup><i>k</i></sup>", " mod ", "<i>n</i>"],
            False,
        ),
        (
            "suffix_array_complexity",
            r"O(n \log^2 n)",
            ["<i>O</i>", "log<sup>2</sup>", "<i>n</i>"],
            False,
        ),
        (
            "suffix_array_substring",
            r"s[i \dots i + 2^k - 1]",
            ["<i>s</i>", "…", "2<sup><i>k</i></sup>", "− 1"],
            False,
        ),
        # Segment Tree
        (
            "segtree_mid",
            r"m = \lfloor \frac{l + r}{2} \rfloor",
            ["<i>m</i>", "⌊", "(<i>l</i> + <i>r</i>)/2", "⌋"],
            False,
        ),
        (
            "segtree_size_nested_script",
            r"T = 2^{\lceil \log_2 n \rceil}",
            ["<i>T</i>", "2<sup>", "⌈", "log₂", "⌉", "</sup>"],
            False,
        ),
        (
            "segtree_op",
            r"a \odot b = \operatorname{op}(x, y)",
            ["⊙", "op(", "<i>x</i>", "<i>y</i>"],
            False,
        ),
        # DSU
        (
            "dsu_alpha",
            r"O(\alpha(n))",
            ["<i>O</i>", "<i>α</i>", "<i>n</i>"],
            False,
        ),
        (
            "dsu_get",
            r"p[v] = \text{get}(p[v])",
            ["<i>p</i>", "<i>v</i>", "get("],
            False,
        ),
        # Binary Search
        (
            "binsearch_bounds",
            r"a_i \le x < a_{i+1}",
            ["<i>a</i><sub><i>i</i></sub>", "≤", "&lt;", "<i>a</i><sub><i>i</i>+1</sub>"],
            False,
        ),
        (
            "binsearch_eps",
            r"\varepsilon = 10^{-7}",
            ["<i>ε</i>", "10<sup>−7</sup>"],
            False,
        ),
        # Two Pointers
        (
            "two_pointers_sum",
            r"\sum_{k=l}^{r} a_k \le s",
            ["∑", "<sub>", "<sup>", "<i>a</i><sub><i>k</i></sub>", "≤", "<i>s</i>"],
            False,
        ),
        # Z-function
        (
            "zfunc_def",
            r"z[i] = \max \{ k \mid s[0 \dots k-1] = s[i \dots i+k-1] \}",
            ["<i>z</i>", "max", "{", "∣", "…", "}"],
            True,
        ),
        (
            "zfunc_ineq",
            r"z[i] \ge \min(r - i + 1, z[i - l])",
            ["<i>z</i>", "≥", "min("],
            False,
        ),
        # Prefix Sums
        (
            "prefix_2d",
            r"b_{i,j} = a_{i,j} + b_{i-1,j} + b_{i,j-1} - b_{i-1,j-1}",
            ["<i>b</i><sub><i>i</i>,<i>j</i></sub>", "<i>a</i><sub><i>i</i>,<i>j</i></sub>", "−"],
            False,
        ),
        # Graph Theory
        (
            "graph_flow",
            r"\forall u \in V \setminus \{s, t\}, \; f(u, v) \le c(u, v)",
            ["∀", "∈", "∖", "{", "}", "≤"],
            True,
        ),
        (
            "graph_edge_arrow",
            r"u \to v \iff (u, v) \in E",
            ["→", "⇔", "∈", "<i>E</i>"],
            False,
        ),
        (
            "graph_sets",
            r"w \in \mathbb{R}, \; n \in \mathbb{N}, \; k \in \mathbb{Z}",
            ["ℝ", "ℕ", "ℤ"],
            False,
        ),
        # Dynamic Programming & Combinatorics
        (
            "dp_binom",
            r"\binom{n}{k} \equiv 1 \pmod{10^9 + 7}",
            ["<i>C</i>(<i>n</i>, <i>k</i>)", "≡", "(mod ", "10<sup>9</sup>"],
            False,
        ),
        (
            "dp_sqrt_and_nth_root",
            r"\sqrt{a^2 + b^2} + \sqrt[3]{n}",
            ["√(<i>a</i><sup>2</sup> + <i>b</i><sup>2</sup>)", "<sup>3</sup>√<i>n</i>"],
            False,
        ),
        (
            "dp_scripts_and_log",
            r"O(n \log_2 n) + 2^{k-1}",
            ["<i>O</i>(<i>n</i> log<sub>2</sub> <i>n</i>)", "2<sup><i>k</i>−1</sup>"],
            False,
        ),
        (
            "accents_and_fonts",
            r"\mathbf{A} + \mathrm{dist}(u, v) + \overline{x} + \hat{p} + \vec{v}",
            ["<b>A</b>", "dist(", "bar(", "hat(", "<b><i>v</i></b>"],
            False,
        ),
        (
            "greek_upper_and_lower",
            r"\Gamma, \Delta, \Theta, \Lambda, \Pi, \Sigma, \Phi, \Omega, \lambda, \mu, \pi, \sigma, \varphi, \omega",
            ["Γ", "Δ", "Θ", "Λ", "Π", "Σ", "Φ", "Ω", "<i>λ</i>", "<i>μ</i>", "<i>π</i>", "<i>σ</i>", "<i>φ</i>", "<i>ω</i>"],
            False,
        ),
        (
            "negations_and_discarded_commands",
            r"x \not\in S \land y \ne z + \color{red}{w} \hspace{2mm} \text{иначе}",
            ["∉", "∧", "≠", "<i>w</i>", "иначе"],
            False,
        ),
    ],
)
def test_inline_math_topics(
    topic: str,
    latex: str,
    expected_substrings: list[str],
    allow_set_braces: bool,
) -> None:
    out = render_inline_math_xhtml(latex)
    assert out.startswith('<span class="math math-inline">')
    assert out.endswith("</span>")
    _assert_valid_expat_fragment(out)
    assert not _NESTED_SCRIPT_RE.search(out), f"[{topic}] Nested <sup>/<sub> not allowed on CrossPoint: {out}"
    plain = _strip_tags(out)
    _assert_no_latex_leaks(plain, allow_set_braces=allow_set_braces)
    for sub in expected_substrings:
        assert sub in out, f"[{topic}] Expected {sub!r} in {out!r}"


def test_inline_math_uses_native_sup_sub_not_lossy_ascii() -> None:
    out1 = render_inline_math_xhtml(r"a_{i+1}")
    assert "<i>a</i><sub><i>i</i>+1</sub>" in out1
    assert "_" not in _strip_tags(out1)

    out2 = render_inline_math_xhtml(r"2^{k-1}")
    assert "2<sup><i>k</i>−1</sup>" in out2
    assert "^" not in _strip_tags(out2)

    out3 = render_inline_math_xhtml(r"O(n \log_2 n)")
    assert "<i>O</i>(<i>n</i> log<sub>2</sub> <i>n</i>)" in out3


def test_inline_math_never_leaks_unknown_commands_or_braces() -> None:
    out = render_inline_math_xhtml(r"\unknowncmd{x} + \left( \frac{a+b}{c} \right) + \textcolor{blue}{y}")
    _assert_valid_expat_fragment(out)
    plain = _strip_tags(out)
    _assert_no_latex_leaks(plain)
    assert "x" in plain and "y" in plain and "(a + b)/c" in plain


def test_embedded_fonts_cover_all_emitted_inline_math_and_code_glyphs() -> None:
    """Verify 100% glyph coverage in EduSerif & EduMono for every symbol emitted."""
    if not _FONTS_DIR.is_dir():
        pytest.skip("Embedded fonts directory not present")

    serif_reg = _TtfMetrics(_FONTS_DIR / "EduSerif-Regular.ttf")
    serif_ital = _TtfMetrics(_FONTS_DIR / "EduSerif-Italic.ttf")
    mono_reg = _TtfMetrics(_FONTS_DIR / "EduMono-Regular.ttf")

    samples = [
        r"\alpha \beta \gamma \delta \varepsilon \zeta \eta \theta \iota \kappa \lambda \mu \nu \xi \pi \rho \sigma \tau \upsilon \varphi \chi \psi \omega",
        r"\Gamma \Delta \Theta \Lambda \Xi \Pi \Sigma \Phi \Psi \Omega",
        r"\le \ge \ne \approx \equiv \infty \sum \prod \sqrt{x} \in \notin \subset \subseteq \supset \supseteq \cup \cap \emptyset \forall \exists",
        r"\to \leftarrow \leftrightarrow \implies \iff \mapsto \uparrow \downarrow \lfloor x \rfloor \lceil y \rceil \langle u, v \rangle",
        r"\cdot \times \pm \mp \div \oplus \otimes \odot \circ \setminus \land \lor \neg \mid \dots \ldots \cdots",
        r"\mathbb{N} \mathbb{Z} \mathbb{Q} \mathbb{R} \mathbb{C} \mathbb{P} T = 2^{\lceil \log_2 n \rceil} f'(x) f''(x)",
    ]
    missing_reg: set[str] = set()
    missing_ital: set[str] = set()
    for expr in samples:
        xhtml = render_inline_math_xhtml(expr)
        for ch in _strip_tags(xhtml):
            if ord(ch) <= 0x20:
                continue
            if serif_reg.advance_em(ch) is None:
                missing_reg.add(f"U+{ord(ch):04X}({ch})")
            if serif_ital.advance_em(ch) is None:
                missing_ital.add(f"U+{ord(ch):04X}({ch})")

    assert not missing_reg, f"Missing glyphs in EduSerif-Regular.ttf: {sorted(missing_reg)}"
    assert not missing_ital, f"Missing glyphs in EduSerif-Italic.ttf: {sorted(missing_ital)}"

    for ch in DEFAULT_CONTINUATION_MARKER:
        assert mono_reg.advance_em(ch) is not None, f"Missing code marker glyph U+{ord(ch):04X} in EduMono-Regular.ttf"


# ===========================================================================
# 2. Display Math Classification & 4-Level Grayscale E-Ink PNG Rendering
# ===========================================================================


@pytest.mark.parametrize(
    "latex,expected_complex",
    [
        (r"O(n \log n)", False),
        (r"z[i] \ge \min(r - i + 1, z[i - l])", False),
        (r"dp[i] = dp[i-1] + dp[i-2]", False),
        (r"a_i \le b_i + c_i", False),
        (r"\frac{l + r}{2}", True),
        (r"\sum_{i=l}^{r-1} a_i", True),
        (r"\prod_{i=1}^{k} \frac{n - i + 1}{i}", True),
        (r"\binom{n}{k} = \frac{n!}{k!(n-k)!}", True),
        (r"2^{2^n}", True),
        (r"\sqrt{a^2 + b^2}", True),
        (r"\overline{s[i \dots j]}", True),
        (r"dp[i] = \begin{cases} 0, & \text{если } i = 0 \\ dp[i-1] + a_i, & i \ge 1 \end{cases}", True),
        (r"\begin{aligned} a &= b + c \\ d &= e + f \end{aligned}", True),
        (r"\begin{pmatrix} 1 & 1 \\ 1 & 0 \end{pmatrix}^n", True),
    ],
)
def test_display_math_complexity_classifier(latex: str, expected_complex: bool) -> None:
    assert is_complex_display_math(latex) is expected_complex


def test_simple_display_math_renders_as_centered_xhtml_without_png(tmp_path: Path) -> None:
    xhtml, png_path = render_display_math(r"z[i] \ge \min(r - i + 1, z[i - l])", tmp_path)
    assert png_path is None
    assert xhtml.startswith('<div class="math-display"><span class="math">')
    assert xhtml.endswith("</span></div>")
    assert "≥" in xhtml
    assert "min(" in xhtml
    _assert_valid_expat_fragment(xhtml)
    assert list(tmp_path.glob("*.png")) == []


@pytest.mark.parametrize(
    "name,latex",
    [
        (
            "dp_cases_russian",
            r"dp[i] = \begin{cases} 0, & \text{если } i = 0, \\ \min(dp[i-1], dp[i-2]) + a_i, & \text{если } i \ge 1. \end{cases}",
        ),
        (
            "segtree_sum_floor",
            r"\text{sum}(l, r) = \sum_{i=l}^{r-1} a_i, \quad m = \left\lfloor \frac{l + r}{2} \right\rfloor",
        ),
        (
            "suffix_array_aligned",
            r"\begin{aligned} c_{k+1}[p_k[i]] &= c_{k+1}[p_k[i-1]] + \delta_i, \\ \text{lcp}(i, j) &= \min_{k=i}^{j-1} \text{lcp}[k] \end{aligned}",
        ),
        (
            "fib_pmatrix",
            r"\begin{pmatrix} F_{n+1} \\ F_n \end{pmatrix} = \begin{pmatrix} 1 & 1 \\ 1 & 0 \end{pmatrix}^n \begin{pmatrix} 1 \\ 0 \end{pmatrix}",
        ),
        (
            "binom_and_product",
            r"\binom{n}{k} = \frac{n!}{k!(n-k)!} = \prod_{i=1}^{k} \frac{n - i + 1}{i}",
        ),
        (
            "prefix_double_sum_sqrt",
            r"S = \sum_{i=x_1}^{x_2} \sum_{j=y_1}^{y_2} a_{i,j} + \sqrt{\frac{n(n+1)}{2}}",
        ),
        (
            "very_wide_equation_clamped",
            r"\text{ans}(l, r) = \sum_{i=l}^{r} \frac{a_i \cdot b_i + c_i \cdot d_i}{i + 1} + \sum_{j=l}^{r} \frac{e_j \cdot f_j + g_j \cdot h_j}{j + 2} + \binom{n}{k}",
        ),
    ],
)
def test_complex_display_math_renders_crisp_eink_png(tmp_path: Path, name: str, latex: str) -> None:
    xhtml, png_path = render_display_math(latex, tmp_path, max_width_px=MATH_MAX_WIDTH_PX)
    assert png_path is not None and png_path.is_file(), f"[{name}] Expected PNG file"
    assert xhtml.startswith('<figure class="formula math-block"><img ')
    assert xhtml.endswith("</figure>")
    assert "width=" not in xhtml and "height=" not in xhtml, "Formula <img> must not set CSS/HTML width/height"
    _assert_valid_expat_fragment(xhtml)

    # Alt attribute must be clean readable Unicode with zero LaTeX commands
    alt = render_math_alt_text(latex)
    assert alt
    _assert_no_latex_leaks(alt, allow_set_braces=True)

    # PNG binary verification for CrossPoint 2.1.0
    info = read_png_info(png_path)
    assert info.is_crosspoint_optimal, f"[{name}] PNG not optimal 8-bit opaque grayscale: {info}"
    assert not info.has_alpha
    assert 16 <= info.width <= MATH_MAX_WIDTH_PX, f"[{name}] Width {info.width} exceeds {MATH_MAX_WIDTH_PX}"
    assert 16 <= info.height <= 640

    levels = get_unique_gray_levels(png_path)
    assert set(levels).issubset({0, 85, 170, 255}), f"[{name}] Unexpected gray levels: {levels}"
    assert 255 in levels, f"[{name}] Expected pure white #FFFFFF background"
    assert 0 in levels, f"[{name}] Expected pure black #000000 ink"

    # Deterministic caching: second render returns identical filename without re-creating
    mtime_before = png_path.stat().st_mtime_ns
    xhtml2, png_path2 = render_display_math(latex, tmp_path, max_width_px=MATH_MAX_WIDTH_PX)
    assert png_path2 == png_path
    assert xhtml2 == xhtml
    assert png_path2.stat().st_mtime_ns == mtime_before


# ===========================================================================
# 3. XHTML Fragment Math Processing & Code Protection
# ===========================================================================


def test_process_xhtml_fragment_all_delimiters_and_code_protection(tmp_path: Path) -> None:
    fragment = """
<h2>Суффиксный массив и Z-функция</h2>
<p>Для каждого $$$i \\in [0, n)$$$ выполняется $$$a_{i+1} &lt; 10^9$$$ и \\(O(n \\log_2 n)\\).</p>
<p>Свободные символы в тексте: α, β и ⌊n/2⌋, а также множество ℝ.</p>
<p>Также поддерживается <span class="tex-span"><i>z</i>[<i>i</i>] &ge; 0</span> и <span class="tex-span">$$$2^{k-1}$$$</span>.</p>
<p>$$$$$$\\binom{n}{k} = \\frac{n!}{k!(n-k)!}$$$$$$</p>
<p>Формула перехода: $$dp[i] = \\begin{cases} 0, &amp; \\text{если } i = 0, \\\\ dp[i-1] + a_i, &amp; i \\ge 1 \\end{cases}$$ конец абзаца.</p>
<p>Простое равенство: \\[z[i] \\ge \\min(r - i + 1, z[i - l])\\]</p>
<pre class="code-block"><code>// Must NEVER be touched: $$$a_{i+1}$$$ and \\frac{1}{2} and $$x^2$$
for (int i = 0; i &lt; n; ++i) a_i = b_i + $$$1$$$;</code></pre>
<p>Inline code <code>$$$a_i$$$ \\le \\frac{1}{2}</code> must also remain verbatim.</p>
<p><a href="https://codeforces.com/edu?x=$$$1$$$" title="$$$raw$$$">Ссылка</a></p>
"""
    processed, pngs = process_xhtml_fragment_math(fragment, tmp_path, img_src_prefix="../images/")
    _assert_valid_expat_fragment(processed)

    # Two complex display formulas generated PNGs
    assert len(pngs) == 2
    for p in pngs:
        assert p.is_file()
        assert f"../images/{p.name}" in processed

    # Inline math rendered properly
    assert "<i>a</i><sub><i>i</i>+1</sub> &lt; 10<sup>9</sup>" in processed
    assert "<i>O</i>(<i>n</i> log<sub>2</sub> <i>n</i>)" in processed
    assert "2<sup><i>k</i>−1</sup>" in processed
    assert "<i>z</i>[<i>i</i>]" in processed

    # Stray prose symbols wrapped in <span class="sym"> for Accents mode
    assert '<span class="sym">α</span>' in processed
    assert '<span class="sym">⌊</span>' in processed
    assert '<span class="sym">ℝ</span>' in processed

    # Simple display math rendered as centered XHTML (no PNG)
    assert '<div class="math-display"><span class="math">' in processed

    # <figure> and <div class="math-display"> must NEVER be nested inside <p>
    assert not re.search(r"<p\b[^>]*>(?:(?!</p>).)*<(?:figure|div)\b", processed, re.DOTALL)

    # <pre> and <code> content is 100% UNTOUCHED verbatim
    assert "// Must NEVER be touched: $$$a_{i+1}$$$ and \\frac{1}{2} and $$x^2$$" in processed
    assert "a_i = b_i + $$$1$$$;" in processed
    assert "<code>$$$a_i$$$ \\le \\frac{1}{2}</code>" in processed
    # Attribute values are untouched
    assert 'href="https://codeforces.com/edu?x=$$$1$$$"' in processed


# ===========================================================================
# 4. Code Formatter Tests (X4C Portrait Width Contract <= 42 cols)
# ===========================================================================


def test_code_normalize_tabs_and_blank_lines() -> None:
    raw = "\r\n\r\n\tint main() {   \r\n\t\treturn 0;\t\r\n\r\n\r\n\r\n\t}\r\n\r\n"
    norm = normalize_code_text(raw, tab_width=2)
    assert "\t" not in norm
    assert "\r" not in norm
    lines = norm.split("\n")
    assert lines[0] == "  int main() {"
    assert lines[1] == "    return 0;"
    assert lines[-1] == "  }"
    # 3+ blank lines collapsed to at most 2
    assert "\n\n\n\n" not in norm


def test_code_formatter_wraps_cpp_within_x4c_limit() -> None:
    cpp = """
struct SegTree {
\tint size;
\tvector<long long> tree;
\tvoid build(const vector<int>& a, int x, int lx, int rx) {
\t\tif (rx - lx == 1) {
\t\t\tif (lx < (int)a.size()) tree[x] = a[lx];
\t\t\treturn;
\t\t}
\t\tint m = (lx + rx) / 2;
\t\tbuild(a, 2 * x + 1, lx, m);
\t\tbuild(a, 2 * x + 2, m, rx);
\t\ttree[x] = tree[2 * x + 1] + tree[2 * x + 2];
\t}
\tlong long sum(int l, int r, int x, int lx, int rx) {
\t\tif (lx >= r || l >= rx) return 0LL;
\t\tif (lx >= l && rx <= r) return tree[x];
\t\tint m = (lx + rx) / 2;
\t\treturn sum(l, r, 2 * x + 1, lx, m) + sum(l, r, 2 * x + 2, m, rx);
\t}
};
"""
    wrapped = wrap_code(cpp, max_cols=DEFAULT_MAX_COLS)
    lines = wrapped.split("\n")
    assert DEFAULT_MAX_COLS == 42
    assert any(DEFAULT_CONTINUATION_MARKER in ln for ln in lines)
    for ln in lines:
        assert len(ln) <= DEFAULT_MAX_COLS, f"Line exceeds {DEFAULT_MAX_COLS} cols ({len(ln)}): {ln!r}"

    # Verify XHTML formatting
    xhtml = format_code_block(cpp, language="c++", max_cols=DEFAULT_MAX_COLS)
    assert xhtml.startswith('<pre class="code-block lang-cpp">')
    assert xhtml.endswith("</pre>")
    assert "<br" not in xhtml
    assert "&lt;" in xhtml and "&amp;&amp;" in xhtml
    _assert_valid_expat_fragment(xhtml)


def test_code_formatter_never_splits_multi_char_operators() -> None:
    # Construct lines where a 2-char operator sits right at the boundary
    for op in ("<=", ">=", "==", "!=", "&&", "||", "<<", ">>", "->", "::"):
        line = "if (very_long_variable_name_alpha " + op + " very_long_variable_name_beta)"
        wrapped = wrap_code_line(line, max_cols=36)
        for seg in wrapped:
            assert len(seg) <= 36
        # Verify the operator stayed intact on one of the lines
        assert any(op in seg for seg in wrapped), f"Operator {op!r} was split across lines: {wrapped}"


def test_code_formatter_handles_unbreakable_long_token() -> None:
    token = "a" * 100
    wrapped = wrap_code_line(token, max_cols=42)
    assert len(wrapped) >= 3
    for seg in wrapped:
        assert len(seg) <= 42


def test_format_code_blocks_in_xhtml_handles_pre_and_pre_code() -> None:
    html_in = (
        '<p>Код:</p>'
        '<pre><code class="language-cpp">if (a &lt;= b &amp;&amp; c &gt;= d &amp;&amp; e == f) return min(a, b) + max(c, d);</code></pre>'
        '<p>Далее</p>'
        '<pre><span class="kw">def</span> solve(n):<br/>    return n * (n - 1) // 2</pre>'
    )
    out = format_code_blocks_in_xhtml(html_in, max_cols=42)
    _assert_valid_expat_fragment(out)
    assert "<p>Код:</p>" in out and "<p>Далее</p>" in out
    assert '<pre class="code-block lang-cpp">' in out
    assert '<pre class="code-block">' in out
    assert "<br" not in out
    # Every line inside each <pre> fits <= 42 cols
    for pre_inner in re.findall(r"<pre[^>]*>(.*?)</pre>", out, re.DOTALL):
        import html as _html

        plain = _html.unescape(pre_inner)
        for ln in plain.split("\n"):
            assert len(ln) <= 42, f"Wrapped XHTML code line too wide ({len(ln)}): {ln!r}"


# ===========================================================================
# 5. Image Processor Tests (PNG/JPG/GIF/SVG -> 4-Level Grayscale E-Ink PNG)
# ===========================================================================


def _make_test_raster(path: Path, args: list[str]) -> Path:
    magick = shutil.which("magick") or shutil.which("convert")
    assert magick is not None
    subprocess.run([magick, *args, str(path)], check=True)
    return path


def test_image_processor_transparent_png_composited_on_white(tmp_path: Path) -> None:
    src = _make_test_raster(
        tmp_path / "transparent_diagram.png",
        [
            "-size",
            "300x160",
            "xc:none",
            "-fill",
            "black",
            "-stroke",
            "black",
            "-strokewidth",
            "3",
            "-draw",
            "circle 150,80 150,40",
        ],
    )
    out_dir = tmp_path / "out"
    res = process_image(src, out_dir)
    assert not res.was_cached
    assert res.source_format == "png"
    assert res.path.is_file()

    info = read_png_info(res.path)
    assert info.is_crosspoint_optimal
    assert not info.has_alpha
    assert info.width <= DEFAULT_MAX_WIDTH_PX
    assert info.height <= DEFAULT_MAX_HEIGHT_PX
    # Trimmed circle (~80x80) + 8px padding on each side should be much smaller than 300x160
    assert info.width < 140 and info.height < 140

    levels = get_unique_gray_levels(res.path)
    assert set(levels).issubset({0, 85, 170, 255})
    assert 255 in levels and 0 in levels

    # Verify top-left corner pixel is pure white (255), NOT black from transparent alpha!
    magick = shutil.which("magick") or shutil.which("convert")
    corner = subprocess.run(
        [magick, str(res.path), "-format", "%[pixel:p{0,0}]", "info:"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert "255" in corner or "white" in corner.lower(), f"Corner pixel was not white: {corner}"


def test_image_processor_scales_down_large_jpg_and_deduplicates(tmp_path: Path) -> None:
    src = _make_test_raster(
        tmp_path / "wide_graph.jpg",
        [
            "-size",
            "1000x500",
            "xc:white",
            "-fill",
            "#336699",
            "-draw",
            "rectangle 50,50 950,450",
            "-fill",
            "white",
            "-draw",
            "rectangle 120,120 880,380",
        ],
    )
    out_dir = tmp_path / "out"
    res1 = process_image(src, out_dir, max_width_px=440)
    assert not res1.was_cached
    assert res1.source_format == "jpg"
    assert res1.width <= 440
    assert res1.height <= 440  # ~2:1 aspect ratio preserved
    assert 180 <= res1.height <= 260

    info = read_png_info(res1.path)
    assert info.is_crosspoint_optimal
    assert set(get_unique_gray_levels(res1.path)).issubset({0, 85, 170, 255})

    # Second call with same bytes deduplicates & hits cache
    res2 = process_image(src.read_bytes(), out_dir, max_width_px=440)
    assert res2.was_cached
    assert res2.path == res1.path
    assert res2.sha256 == res1.sha256


def test_image_processor_does_not_upscale_tiny_icon(tmp_path: Path) -> None:
    src = _make_test_raster(
        tmp_path / "tiny_icon.png",
        [
            "-size",
            "24x24",
            "xc:white",
            "-fill",
            "black",
            "-draw",
            "rectangle 4,4 20,20",
        ],
    )
    res = process_image(src, tmp_path / "out", max_width_px=440, padding_px=8)
    # 17px trimmed square + 2*8px padding = ~33px (never upscaled to 440px!)
    assert res.width <= 45 and res.height <= 45
    assert read_png_info(res.path).is_crosspoint_optimal


def test_image_processor_handles_animated_gif_and_svg_and_blank_white(tmp_path: Path) -> None:
    # Animated 2-frame GIF
    gif_src = tmp_path / "anim.gif"
    magick = shutil.which("magick") or shutil.which("convert")
    subprocess.run(
        [
            magick,
            "-delay",
            "10",
            "(",
            "-size",
            "200x100",
            "xc:white",
            "-fill",
            "black",
            "-draw",
            "rectangle 20,20 180,80",
            ")",
            "(",
            "-size",
            "200x100",
            "xc:white",
            "-fill",
            "black",
            "-draw",
            "circle 100,50 100,20",
            ")",
            str(gif_src),
        ],
        check=True,
    )
    gif_out = process_image_to_eink_png(gif_src, tmp_path / "out")
    gif_info = read_png_info(gif_out)
    assert gif_info.is_crosspoint_optimal
    assert gif_info.width <= 440

    # Vector SVG diagram
    svg_src = tmp_path / "tree.svg"
    svg_src.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="600" height="220">'
        '<line x1="300" y1="30" x2="150" y2="170" stroke="#000" stroke-width="3"/>'
        '<line x1="300" y1="30" x2="450" y2="170" stroke="#000" stroke-width="3"/>'
        '<circle cx="300" cy="30" r="22" fill="#fff" stroke="#000" stroke-width="3"/>'
        '<circle cx="150" cy="170" r="22" fill="#fff" stroke="#000" stroke-width="3"/>'
        '<circle cx="450" cy="170" r="22" fill="#fff" stroke="#000" stroke-width="3"/>'
        "</svg>",
        encoding="utf-8",
    )
    svg_res = process_image(svg_src, tmp_path / "out")
    assert svg_res.source_format == "svg"
    svg_info = read_png_info(svg_res.path)
    assert svg_info.is_crosspoint_optimal
    assert svg_info.width <= 440
    assert set(get_unique_gray_levels(svg_res.path)).issubset({0, 85, 170, 255})

    # Edge case: completely blank solid-white image does not crash or collapse to 1x1
    blank_src = _make_test_raster(tmp_path / "blank.png", ["-size", "120x60", "xc:white"])
    blank_res = process_image(blank_src, tmp_path / "out")
    assert blank_res.width >= 100 and blank_res.height >= 50
    assert read_png_info(blank_res.path).is_crosspoint_optimal
