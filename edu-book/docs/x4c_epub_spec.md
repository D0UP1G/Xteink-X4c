# CrossPoint X4C EPUB Rendering & Typography Specification

Authoritative rendering, font, CSS, math, code, image, and archive contract verified directly against the CrossPoint 2.1.0 firmware source in `firmware/` for the **Xteink X4 Classic (`env:x4c`)**.

All downstream builders (`@math-renderer`, `@epub-builder`) and QA audits (`@verifier`) must conform to this specification.

---

## 1. Target Hardware & Viewport Geometry

Verified from `firmware/platformio.ini` (`[env:x4c]`), `firmware/freeink-sdk/libs/hardware/BoardConfig/include/BoardConfig.h` (`XTEINK_X4_CLASSIC`), `firmware/src/CrossPointSettings.h`, `firmware/src/components/themes/lyra/LyraTheme.h`, and `firmware/src/activities/reader/EpubReaderActivity.cpp:1812-1838`.

| Parameter | Verified Value | Source |
|---|---|---|
| MCU / Memory | ESP32-S3, 16 MB Flash, **8 MB Octal PSRAM** | `platformio.ini:557-574` (`-DBOARD_HAS_PSRAM`) |
| Vector Font Engine | **`CROSSPOINT_VECTOR_FONTS = 1`** (FreeType runtime `.ttf`/`.otf`) | `VectorFontSupport.h:12-16`, `TtfEpdFont.cpp` |
| Panel Resolution | **480 × 800 px** portrait (~218 PPI, 4.28" glass, 4-level grayscale) | `BoardConfig.h:2203-2204`, `xteink-x4c-support.md` |
| Input / Light | Buttons-only (`NO_TOUCH`, `NO_FRONTLIGHT`) | `BoardConfig.h:2235-2236` |
| Bezel Insets (`viewableInsets`) | `top=9, right=7, bottom=3, left=7` px | `BoardConfig.h:2255` |
| Default `screenMargin` | `5` px (user range `5..40`, step `5`) | `CrossPointSettings.h:328-331` |
| Default Status Bar (`LyraTheme`) | `statusBarVerticalMargin = 19` px (bottom) | `LyraTheme.h:49`, `UITheme.cpp:167-187` |
| **Default Portrait Viewport** | **`456 × 759` px** (`480 - 2×12` × `800 - 14 - 27`) | `EpubReaderActivity.cpp:1815-1834` |
| Viewport at `screenMargin=10` | `446 × 749` px | `EpubReaderActivity.cpp:1833-1834` |
| Viewport at `screenMargin=15` | `436 × 739` px | `EpubReaderActivity.cpp:1833-1834` |
| Default Reader Font Size | **`14` pt** @ `150 DPI` (`ppem = 14 × 150 / 72 = 29.17 px`) | `CrossPointSettings.h:114`, `TtfEpdFont.cpp:124` |
| Default `embeddedStyle` | **`1` (On)** | `CrossPointSettings.h:358` |
| Default `publisherFonts` | **`1` (`PublisherFonts::Accents`)** (`0=Off, 1=Accents, 2=All`) | `CrossPointSettings.h:360`, `ReaderRenderSpec.h:6` |

---

## 2. Why Embedded Fonts Are Mandatory

Verified in `firmware/lib/EpdFont/scripts/fontconvert.py:47-144`:

- Built-in firmware fonts (`NotoSans` 12/14/16/18pt) have **Greek & Coptic (`U+0370–03FF`) commented out** (line 88).
- Built-in fonts also **lack**:
  - Floor & Ceiling brackets (`U+2308–230B`: `⌈⌉⌊⌋`)
  - Mathematical angle/double brackets (`U+27E6–27EB`: `⟦⟧⟨⟩`)
  - Blackboard bold sets (`U+2100–214F`: `ℕℤℚℝℂℙℓ№`)
  - Slanted inequalities (`U+2A7D–2A7E`: `⩽⩾`) and long arrows (`U+27F5–27FF`)
  - Box Drawing (`U+2500–257F`) and QED geometric shapes (`□■`)
  - Monospace code typography (built-in reader has no monospace face).

### 2.1 Curated Embedded Font Assets (`edu-book/assets/fonts/`)

All 6 TrueType (`.ttf`) files are SIL Open Font License 1.1, quadratic `glyf` outlines, `unitsPerEm = 1000`, static (non-variable), and subsetted + symbol-merged with `fontTools`:

| File | Family / Style | Base + Symbol Donors | Size | Glyphs | Codepoints |
|---|---|---|---|---:|---:|
| `EduSerif-Regular.ttf` | `EduSerif` / Regular | Noto Serif Regular + Noto Sans Math + Adwaita Mono | 180.8 KB | 1,668 | 1,615 |
| `EduSerif-Bold.ttf` | `EduSerif` / Bold | Noto Serif Bold + Adwaita Mono Bold + Noto Sans Math | 174.9 KB | 1,668 | 1,615 |
| `EduSerif-Italic.ttf` | `EduSerif` / Italic | Noto Serif Italic + Noto Sans Math + Adwaita Mono Italic | 192.4 KB | 1,675 | 1,615 |
| `EduSerif-BoldItalic.ttf` | `EduSerif` / Bold Italic | Noto Serif BoldItalic + Adwaita Mono BoldItalic + Noto Sans Math | 189.2 KB | 1,675 | 1,615 |
| `EduMono-Regular.ttf` | `EduMono` / Regular | Adwaita Mono (Iosevka) Regular + Noto Sans Math long arrows | 186.4 KB | 2,058 | 1,600 |
| `EduMono-Bold.ttf` | `EduMono` / Bold | Adwaita Mono (Iosevka) Bold + Noto Sans Math long arrows | 185.9 KB | 2,058 | 1,600 |
| **Total** | **6 TTF files** | **All SIL OFL 1.1** | **1,109.6 KB (1.08 MB)** | — | — |

**Firmware Budget Compliance (`BookFontSystem.cpp:27-29, 133-141`)**:
- `MAX_FONT_BYTES = 4 MB` per file → largest file is `0.19 MB` (**< 5%** of per-file cap).
- `PSRAM_HEADROOM = 512 KB` out of 8 MB PSRAM → all embedded faces combined use ~1.1 MB in default `Accents` mode and ~1.8 MB in `All` mode (leaving **> 5.5 MB PSRAM free**).
- `TtfEpdFont.cpp:278-280` always rasterizes embedded TTFs with FreeType `HintingMode::Auto` + `stemDarkening = true` in 2-bit (4-level) grayscale, retaining `GPOS` kerning and `GSUB` `ff/fi/fl/ffi/ffl` ligatures.

### 2.2 Verified 100% Unicode Coverage (All 6 TTF Files)

Every single one of the 6 TTF files in `edu-book/assets/fonts/` has been programmatically verified with `fontTools` to cover 100% of:
- **Basic Latin + Latin-1 + Latin Ext-A** (`0020–007E`, `00A0–017F`, `018F`, `0218–021B`)
- **Combining Diacritical Marks** (`0300–036F`)
- **Greek & Coptic** (`0370–03FF`: full `α–ω`, `Α–Ω`, `ς`, `ϕ`, `ϑ`, `ϵ`, `ϖ`, `ϱ`)
- **Cyrillic** (`0400–045F`, `0490–0491`: full Russian `А–Я`, `а–я`, `Ёё` + Ukrainian/Belarusian)
- **General Punctuation** (`2000–206F`: `–`, `—`, `…`, `«»`, `„“”`, `‘’`, `•`, `′`, `″`, thin/no-break spaces)
- **Superscripts & Subscripts** (`2070–209F`, `1D2C–1D6A`, `2C7C–2C7D`: `⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻ⁿⁱ`, `₀₁₂₃₄₅₆₇₈₉₊₋ᵢⱼ`)
- **Letterlike & Currency** (`2100–214F`, `20AC`, `20BD`: `№`, `₽`, `€`, `ℕ`, `ℤ`, `ℚ`, `ℝ`, `ℂ`, `ℙ`, `ℓ`, `ℵ`)
- **Arrows & Long Arrows** (`2190–21FF`, `27F5–27FF`: `←→↑↓↔⇒⇐⇔↦⟶⟵⟷⟹⟺⟼`)
- **Mathematical Operators** (`2200–22FF`, `2A00–2A06`, `2A7D–2A80`: `≤≥⩽⩾≠≈∞∑∏√∈∉⊆⊂⊇⊃∪∩∅∀∃¬∧∨⊕⊗±×÷·−≡∼∝∂∇∫∣∤∥∘∙≪≫⊄⊢⊨⊤⊥⋮⋯⋱`)
- **Floor/Ceiling & Math Brackets** (`2308–230B`, `2329–232A`, `27E6–27EB`: `⌊⌋⌈⌉⟨⟩⟦⟧`)
- **Box Drawing, Blocks & Geometric Shapes** (`2500–25CF`, `25E6`, `2605–2606`, `2713–2718`: `─│┌┐└┘├┤┬┴┼■□▪▫▲△▶▸○●✓✗★☆`)
- **Latin Ligatures & Replacement** (`FB00–FB06`, `FFFD`)

### 2.3 CRITICAL: `PublisherFonts::Accents` Default Mode & Dual-Family Strategy

**Verified in `ChapterHtmlSlimParser.cpp:108-214, 450-454` and `CrossPointSettings.h:360`**:

CrossPoint ships with `publisherFonts = 1` (`PublisherFonts::Accents`) **by default**:
1. Before laying out a chapter, `BodyFontProbe` scans up to 64 KB to determine `bodyFontFamily` (from `html`/`body`'s `font-family`, or the dominant `<p>` family).
2. In `Accents` mode, `updateEffectiveInlineStyle()` forces `fontFamily = 0` (the user's built-in reader font, which **lacks Greek and floor/ceil**) whenever `fontFamily == bodyFontFamily`!
3. Any element whose declared `font-family` **differs** from `bodyFontFamily` STILL loads and renders its embedded `@font-face`!

**Required Solution (Zero Extra EPUB File Size)**:
Declare **three** `@font-face` families pointing to the same 6 embedded files in `OEBPS/fonts/`:
1. **`"EduSerif"`** (`Regular`, `Bold`, `Italic`, `BoldItalic`) → applied to `body` (used for prose when the user selects `PublisherFonts: All`).
2. **`"EduMath"`** (`Regular`, `Bold`, `Italic`, `BoldItalic` pointing to the **exact same** `../fonts/EduSerif-*.ttf` files) → applied to `.math`, `.sym`, `h1`, `h2`, `h3`, `h4`, `.callout-title`, `.breadcrumb`, `.part-title`, `.topic-title`. Because `hash("EduMath") != hash("EduSerif")`, **every inline formula, Greek symbol, floor/ceil bracket, and heading renders with our full-coverage TTF even under the default `PublisherFonts: Accents` setting!**
3. **`"EduMono"`** (`Regular`, `Bold` pointing to `../fonts/EduMono-*.ttf`) → applied to `pre`, `code`, `kbd`, `samp`, `tt`. Active in both `Accents` and `All` modes.

> **Requirement for `@math-renderer`**: Wrap **all** inline math expressions in `<span class="math">...</span>`, and wrap any stray Unicode Greek (`0370–03FF`), floor/ceil (`2308–230B`), angle brackets (`27E6–27EB`), blackboard bold (`ℕℤℚℝℂ`), or slanted inequalities (`⩽⩾`) appearing in running prose outside math blocks in `<span class="sym">...</span>` so they NEVER fall back to the built-in NotoSans reader font in `Accents` mode.

### 2.4 `@font-face` & Per-Line Font Slot Rules

Verified in `CssParser.cpp:255-265, 1427-1477`, `BookFontSystem.h:53`, `TextBlock.h:133`:

- `CssParser::parseFontFace` parses `font-family`, `font-weight` (`bold`/`>=700` vs `normal`), `font-style` (`normal` vs anything else = italic), and `src: url(...)`.
- `url(...)` is resolved relative to the stylesheet directory (e.g., CSS at `OEBPS/styles/x4c.css` uses `url("../fonts/EduSerif-Regular.ttf")`).
- `.woff`, `.woff2`, `.svg`, and `data:` URLs are skipped. Always embed `.ttf` with `media-type="font/ttf"` in `content.opf`.
- `firstFontFamily()` hashes ONLY the **first** name in `font-family: A, B;` and returns `0` if the first name is a generic keyword (`serif`, `sans-serif`, `monospace`). Always put the custom family name FIRST (`font-family: "EduMono", monospace;`).
- `MAX_FONT_FACES = 32` per book (we use 10 `@font-face` rules: 4 `EduSerif` + 4 `EduMath` + 2 `EduMono`).
- **`TextBlock::MAX_WORD_FONTS = 3`**: A single paragraph/line supports at most **1 block font + 3 distinct inline `(family, scale)` overrides**. Keep inline spans inside `<p>` to at most `.math` (`1rem`, `EduMath`), `code` (`0.85rem`, `EduMono`), and `.badge`/`.small` (`0.85rem`, `EduMath`).
- **`BookFontSystem::MAX_LOADED = 5`**: LRU cache holds 5 active `(family, pointSize)` rasterizers simultaneously. Keep distinct `font-size` tiers concise (see canonical CSS below) to avoid cache thrashing.

---

## 3. Verified CrossPoint CSS Engine Contract

Verified in `firmware/lib/Epub/Epub/css/CssParser.h`, `CssParser.cpp`, `CssStyle.h`, `BlockStyle.h`, and `ChapterHtmlSlimParser.cpp`.

### 3.1 Supported Selectors & Limits

- **Supported**: Element (`p`), class (`.callout`), compound (`div.callout.spoiler`, up to 4 classes), `#id`, descendant (`pre code`, `.callout p`), direct child (`blockquote > p`), grouped (`h1, h2, h3`), and `::first-letter` / `::first-line`.
- **Ignored**: Sibling combinators (`+`, `~`), attribute selectors (`[attr]`), pseudo-classes (`:first-child`, `:nth-child`, `:hover`), `::before` / `::after`, `@media`, `@import`.
- **Hard caps**: `MAX_RULES = 1500`, `MAX_UNIQUE_STYLES = 256`, `MAX_CSS_FILE_SIZE = 128 KB`, `MAX_SELECTOR_LENGTH = 256`, `MAX_CSS_ANCESTORS = 16`, `MAX_BOX_SCOPES = 8`. Keep our stylesheet single-file (`OEBPS/styles/x4c.css`), `< 10 KB`, `< 80` rules.

### 3.2 Exact Supported CSS Properties

Only these 33 properties are parsed and stored (`CssStyle.h:92-125`, `CssParser.cpp:915-1136`):

1. **Typography**: `font-family`, `font-size` (`rem`, `em`, `%`, `px`÷16, `pt`÷12; clamped `[0.5, 3.0]`), `font-weight` (`normal`, `bold`, `inherit`, `>=700`→bold), `font-style` (`normal`, `italic`, `oblique`, `inherit`), `font-variant` / `font-variant-caps` (`small-caps`, `normal`), `text-transform` (`uppercase`, `lowercase`, `capitalize`, `none`), `text-decoration` / `text-decoration-line` (`underline`, `line-through`, `none`).
2. **Text Flow**: `text-align` (`left`/`start`, `right`/`end`, `center`, `justify`), `text-indent` (**caveat below**), `white-space` (`pre`, `pre-wrap`, `break-spaces`, `normal`), `vertical-align` (`super`, `sub`), `direction` (`ltr`, `rtl`), `list-style-type` (`disc`, `none`).
3. **Box Spacing**: `margin`, `margin-top/right/bottom/left`, `padding`, `padding-top/right/bottom/left` (units: `px`, `em`, `rem`, `pt`, `%`).
   - **Horizontal inset cap**: `BlockStyle::MAX_HORIZONTAL_INSET_EM = 2.0f` per side (`BlockStyle.h:16, 134`).
4. **Borders & Shading (`PageBorderBox`)**:
   - `border`, `border-top/right/bottom/left`, `border-width`, `border-style`, `border-<side>-width`, `border-<side>-style`.
   - Styles: `solid`, `double` (requires width `>= 3px`), `dotted`, `dashed`, `none`/`hidden`. Colors are ignored (always drawn solid black).
   - `background-color` / `background`: **CRITICAL LUMINANCE RULE (`CssParser.cpp:426-429`)** — sets `shaded = true` (renders `LightGray` dithered fill) **ONLY when `128 <= luminance < 240`!**
     - `#f5f5f5` (245) and `#f0f0f0` (240) are **NOT shaded**!
     - Use **`#e8e8e8` (luminance 232)** or **`#e0e0e0` (luminance 224)** to trigger crisp light-gray shading!
   - `PageBorderBox` opens ONLY on block/header tags (`div`, `p`, `blockquote`, `pre`, `figure`, `ul`, `ol`, `li`, `h1..h6`) outside tables (`tableDepth == 0`), and automatically pads content by `max(padding, 4px) + border.width`.
5. **Images, Visibility & Pagination**: `width`, `height` (**for `<img>` only!**), `display` (`none` or `block`), `page-break-before` / `break-before` (`always`/`page`), `page-break-after` / `break-after` (`always`/`page`), `float: left`, `initial-letter`.

**Silently Ignored Properties (DO NOT rely on these)**: `color`, `line-height`, `border-radius`, `box-shadow`, `max-width`, `min-width`, `border-collapse`, `letter-spacing`, `word-spacing`, `overflow`, `position`, `flex`, `grid`, `opacity`, `background-image`.

### 3.3 Subtle Engine Behaviors to Respect

- **`text-indent` (`ParsedText.cpp:759-766`)**: Only *negative* `text-indent` overrides the user's `paragraphIndentSpaces` setting; `text-indent: 0` does not suppress it on left/justified `<p>`. Centered blocks, headings, and `<pre>` (`white-space: pre`) suppress first-line indent automatically.
- **Heading defaults (`ChapterHtmlSlimParser.cpp:2297-2321, 3302-3306`)**: `h1..h6` automatically set `keepWithNext = true`, `bold`, disable hyphenation, and default to `text-align: center` unless CSS explicitly sets `text-align: left`. Always override `h1..h4` sizes explicitly with `rem` (browser default `h1 = 2.0em` is too wide for long Russian titles on 480px portrait).
- **`<figcaption>` (`ChapterHtmlSlimParser.cpp:58`)**: Not in `BLOCK_TAGS`. Set `text-align: center` on `<figure>` (which IS a block tag) and put `font-size: 0.85rem; font-style: italic;` on `figcaption` (or use `<p class="caption">`).
- **Use `rem` (not `em`) for `font-size`**: Prevents multiplicative compounding when elements nest (e.g. `<code>` inside `<pre>`, or `<span class="math">` inside `<div class="callout">`).
- **Inline `<a>` links**: External `http(s)://` links render as plain text without underline; internal EPUB links render underlined and register as page footnotes/links. Avoid internal `<a href>` inside table cells (triggers stacked table fallback).

### 3.4 Canonical Reference Stylesheet (`OEBPS/styles/x4c.css`)

`@epub-builder` should embed this exact stylesheet at `OEBPS/styles/x4c.css` (referencing `OEBPS/fonts/*.ttf`):

```css
/* === Embedded Fonts (Xteink X4C / CrossPoint 2.1.0) === */
@font-face {
  font-family: "EduSerif";
  font-weight: normal;
  font-style: normal;
  src: url("../fonts/EduSerif-Regular.ttf") format("truetype");
}
@font-face {
  font-family: "EduSerif";
  font-weight: bold;
  font-style: normal;
  src: url("../fonts/EduSerif-Bold.ttf") format("truetype");
}
@font-face {
  font-family: "EduSerif";
  font-weight: normal;
  font-style: italic;
  src: url("../fonts/EduSerif-Italic.ttf") format("truetype");
}
@font-face {
  font-family: "EduSerif";
  font-weight: bold;
  font-style: italic;
  src: url("../fonts/EduSerif-BoldItalic.ttf") format("truetype");
}

/* Alias family so inline math, Greek, floor/ceil, and headings ALWAYS use
   full-coverage TTF even under default PublisherFonts::Accents mode. */
@font-face {
  font-family: "EduMath";
  font-weight: normal;
  font-style: normal;
  src: url("../fonts/EduSerif-Regular.ttf") format("truetype");
}
@font-face {
  font-family: "EduMath";
  font-weight: bold;
  font-style: normal;
  src: url("../fonts/EduSerif-Bold.ttf") format("truetype");
}
@font-face {
  font-family: "EduMath";
  font-weight: normal;
  font-style: italic;
  src: url("../fonts/EduSerif-Italic.ttf") format("truetype");
}
@font-face {
  font-family: "EduMath";
  font-weight: bold;
  font-style: italic;
  src: url("../fonts/EduSerif-BoldItalic.ttf") format("truetype");
}

@font-face {
  font-family: "EduMono";
  font-weight: normal;
  font-style: normal;
  src: url("../fonts/EduMono-Regular.ttf") format("truetype");
}
@font-face {
  font-family: "EduMono";
  font-weight: bold;
  font-style: normal;
  src: url("../fonts/EduMono-Bold.ttf") format("truetype");
}

/* === Base Body & Prose === */
body {
  font-family: "EduSerif", serif;
  margin: 0;
  padding: 0;
}

p {
  margin-top: 0.25em;
  margin-bottom: 0.45em;
  text-align: justify;
}

/* === Breadcrumb & Chapter Hierarchy === */
.breadcrumb {
  font-family: "EduMono", monospace;
  font-size: 0.72rem;
  text-align: left;
  margin-top: 0;
  margin-bottom: 0.4em;
  padding-bottom: 4px;
  border-bottom: 1px solid #000000;
}

h1 {
  font-family: "EduMath", serif;
  font-size: 1.4rem;
  font-weight: bold;
  text-align: left;
  margin-top: 0.35em;
  margin-bottom: 0.6em;
  padding-bottom: 4px;
  border-bottom: 2px solid #000000;
}

h2 {
  font-family: "EduMath", serif;
  font-size: 1.2rem;
  font-weight: bold;
  text-align: left;
  margin-top: 0.9em;
  margin-bottom: 0.4em;
  padding-bottom: 2px;
  border-bottom: 1px solid #000000;
}

h3 {
  font-family: "EduMath", serif;
  font-size: 1.05rem;
  font-weight: bold;
  text-align: left;
  margin-top: 0.75em;
  margin-bottom: 0.3em;
}

h4 {
  font-family: "EduMath", serif;
  font-size: 1rem;
  font-weight: bold;
  text-align: left;
  margin-top: 0.6em;
  margin-bottom: 0.25em;
}

/* === Inline Math & Symbols (Active in Accents + All Modes) === */
.math,
.sym {
  font-family: "EduMath", serif;
  font-size: 1rem;
}

.math-var {
  font-family: "EduMath", serif;
  font-style: italic;
}

/* === Display Formula & Diagram Figures === */
figure {
  text-align: center;
  margin-top: 0.6em;
  margin-bottom: 0.6em;
  margin-left: 0;
  margin-right: 0;
}

figure.formula {
  margin-top: 0.5em;
  margin-bottom: 0.5em;
  padding: 4px 2px;
}

figcaption,
p.caption {
  font-family: "EduMath", serif;
  font-size: 0.85rem;
  font-style: italic;
  text-align: center;
  margin-top: 0.25em;
  margin-bottom: 0.4em;
}

/* === Code Blocks & Inline Code === */
code,
kbd,
samp,
tt {
  font-family: "EduMono", monospace;
  font-size: 0.85rem;
}

pre {
  font-family: "EduMono", monospace;
  font-size: 0.58rem;
  white-space: pre;
  text-align: left;
  border: 1px solid #000000;
  background-color: #e8e8e8;
  padding: 5px 6px;
  margin-top: 0.5em;
  margin-bottom: 0.65em;
}

pre code {
  font-family: "EduMono", monospace;
  font-size: 0.58rem;
}

/* === Callout Boxes (Definitions, Theorems, Proofs/Spoilers, Video Notes) === */
div.callout {
  border-left: 3px solid #000000;
  border-top: 1px solid #000000;
  border-right: 1px solid #000000;
  border-bottom: 1px solid #000000;
  background-color: #e8e8e8;
  padding: 6px 8px;
  margin-top: 0.6em;
  margin-bottom: 0.7em;
}

div.callout.spoiler {
  border-left: 3px solid #000000;
  border-top: 1px dashed #000000;
  border-right: 1px dashed #000000;
  border-bottom: 1px dashed #000000;
  background-color: #e8e8e8;
}

div.callout.video-notes,
div.callout.video-placeholder {
  border-left: 3px double #000000;
  border-top: 1px solid #000000;
  border-right: 1px solid #000000;
  border-bottom: 1px solid #000000;
  background-color: #ffffff;
}

div.callout h4,
.callout-title {
  font-family: "EduMath", serif;
  font-size: 0.95rem;
  font-weight: bold;
  text-align: left;
  margin-top: 0;
  margin-bottom: 0.3em;
}

blockquote {
  border-left: 3px solid #000000;
  padding: 4px 8px;
  margin-top: 0.5em;
  margin-bottom: 0.6em;
  margin-left: 0.3em;
  margin-right: 0;
  font-style: italic;
}

/* === Lists === */
ul,
ol {
  margin-top: 0.3em;
  margin-bottom: 0.5em;
  padding-left: 1.1em;
}

li {
  margin-top: 0.15em;
  margin-bottom: 0.25em;
}

/* === Tables (CrossPoint Grid Engine: <= 4 columns, inline cells only) === */
table {
  border: 1px solid #000000;
  margin-top: 0.5em;
  margin-bottom: 0.6em;
}

th,
td {
  border: 1px solid #000000;
  padding: 3px 4px;
  font-size: 0.85rem;
  text-align: left;
}

th {
  font-weight: bold;
}

/* === Structural Front Matter & Dividers === */
div.divider-page {
  margin-top: 1.2em;
  padding: 10px 10px;
  border-top: 3px double #000000;
  border-bottom: 3px double #000000;
  text-align: center;
}

.part-kicker,
.topic-kicker {
  font-family: "EduMono", monospace;
  font-size: 0.8rem;
  text-transform: uppercase;
  text-align: center;
  margin-bottom: 0.4em;
}

.part-title,
.topic-title {
  font-family: "EduMath", serif;
  font-size: 1.5rem;
  font-weight: bold;
  text-align: center;
  border-bottom: none;
  margin-top: 0.2em;
  margin-bottom: 0.5em;
}

.toc-list {
  list-style-type: none;
  padding-left: 0;
}

.toc-list ol,
.toc-list ul {
  list-style-type: none;
  padding-left: 0.9em;
}

.page-break {
  page-break-before: always;
}
```

---

## 4. HTML, Math, Code & Table Contracts

### 4.1 Strict Expat XML Rules (`ChapterHtmlSlimParser.cpp`)
- CrossPoint parses every XHTML chapter, `content.opf`, `toc.ncx`, `nav.xhtml`, and `container.xml` with **libexpat** (`-DXML_GE=0`).
- Every document MUST be valid UTF-8 (NFC-normalized) XML 1.0:
  - Self-close empty tags: `<br/>`, `<hr/>`, `<img src="..." alt="..."/>`.
  - Escape `&`, `<`, `>` in text (`&amp;`, `&lt;`, `&gt;`), and `"` in attributes.
  - Prefer direct UTF-8 characters over HTML named entities (CrossPoint's `htmlEntities.cpp` covers ~200 common entities, NOT all HTML5 entities; literal UTF-8 never fails).
- **Chapter Size & Anchor Limits**:
  - `MAX_ANCHORS_PER_CHAPTER = 1024` (`ChapterHtmlSlimParser.cpp:49`). One XHTML file per Theory Step keeps chapters fast (`5–40 KB`, `< 50` anchors).
  - `TEXT_BLOCK_SOFT_FLUSH_WORDS_WITH_CSS = 320` words (`ChapterHtmlSlimParser.cpp:42`).
  - `MAX_WORD_SIZE = 200` bytes (`ChapterHtmlSlimParser.h:26`) — avoid unbroken 200+ byte tokens.

### 4.2 Math Rendering Contract (for `@math-renderer`)

**Tier 1 — Native Inline Unicode + HTML (`<span class="math">...</span>`)**:
- Use for inline variables, inequalities, sets, complexities, Greek letters, floor/ceil, simple superscripts/subscripts (`a<sub>i</sub>`, `2<sup>k</sup>`, `O(n log<sup>2</sup> n)`, `⌊(l + r) / 2⌋`, `x ∈ [0, n)`, `α(n)`).
- CrossPoint's `<sup>` / `<sub>` (`TextBlock.cpp:392-401`, `GfxRenderer.cpp:891-896`) scale glyphs by 50% and shift baseline `-40%` ascender (`sup`) / `+25%` ascender (`sub`).
- **CRITICAL**: `<sup>` and `<sub>` are mutually exclusive and do NOT stack (`ChapterHtmlSlimParser.cpp:441-448`). Never emit `<sup><sup>` or simultaneous `x<sub>i</sub><sup>2</sup>` when stacked alignment is needed — either serialize cleanly (`a<sub>i</sub>²`) or promote to Tier 2 PNG.
- Wrap all inline math runs in `<span class="math">...</span>` (and italicize single Latin variables with `<i>` inside `.math`) so `EduMath` renders in both `Accents` and `All` modes.

**Tier 2 — Pre-Rendered Display / Complex Math PNG (`<figure class="formula">`)**:
- Promote to PNG whenever an expression is display math (`$$...$$`) OR contains stacked fractions (`\frac`), `\sum`/`\prod`/`\int`/`\lim` with limits, `\binom`, matrices/arrays, `\begin{cases}`, nested super/subscripts (`2^{2^n}`), roots over multi-token expressions (`\sqrt{a+b}`), `\overline`/`\widehat`/`\underbrace`/`\overrightarrow`, or complex alignments.
- Render specifications:
  - **Max width**: **`<= 440` px** (`<= 400` px if placed inside a `.callout` box).
  - **Max height**: **`<= 680` px** (split tall multi-line derivations if needed).
  - **Format**: 8-bit grayscale (`mode="L"`), **non-interlaced PNG, NO alpha channel**, pure white (`255`) background, crisp black (`0`) ink, quantized to 4-level `{0, 85, 170, 255}`.
  - **Optical Scale**: Match CrossPoint's `150 DPI` native body text (`28–30 px` body em height; ~150–170 DPI matplotlib/LaTeX rasterization with tight `6–8 px` white margin).
  - **HTML**: `<figure class="formula"><img src="../images/eq_xxxx.png" alt="plain-text fallback"/></figure>` — **NEVER** set CSS `width` or `height` on formula `<img>` tags! CrossPoint renders images at native 1:1 pixels when unstyled and downscales only if wider than `containerWidth`; setting CSS `width: 100%` forces ugly upscaling (`ChapterHtmlSlimParser.cpp:2016-2033`).

### 4.3 Code Block Width Contract (for `@math-renderer` & `@epub-builder`)

Measured directly from `EduMono-Regular.ttf` (`advance = 0.600 em`) and CrossPoint's exact `TtfEpdFont` + `BoxScope` math:

- Framed `<pre>` uses `font-size: 0.58rem;` (`border: 1px solid #000000; padding: 5px 6px;`).
- `BoxScope` horizontal inset: `leftInset = 6 + 1 = 7 px`, `rightInset = 7 px` → total inset `14 px`.
- At default `screenMargin = 5` (`viewportWidth = 456 px`), inner `<pre>` width = **`442 px`** (`432 px` at `screenMargin = 10`).
- At default `fontPointSize = 14 pt`: `round(14 × 0.58) = 8 pt` → `ppem = 8 × 150 / 72 = 16.67 px` → char advance = **`10.0 px`** (verified empirically on Pillow specimen: **43 chars** fit in `442 px`, **42 chars** in `432 px`).
- **Required Code Formatting Rules**:
  - **Target line length: `<= 42` characters** (hard wrap ceiling **`<= 44` chars**).
  - Re-indent C++ code to **2 spaces per level** (avoid tabs; CrossPoint expands `\t` to 4 spaces).
  - Never emit `<br/>` inside `<pre>` when newlines `\n` are present (both invoke `breakTextLine`, causing double blank lines).
  - Keep `<pre><code>...</code></pre>` strictly XML-escaped (`&lt;`, `&gt;`, `&amp;`).

### 4.4 Table Contract (`ChapterHtmlSlimParser.cpp:1188-1554`)

CrossPoint renders `<table>` as a true multi-column grid ONLY when ALL of the following hold (otherwise rows fall back to vertical stacked paragraphs):
- **Columns `<= 4`** (`MAX_GRID_TABLE_COLUMNS = 4`).
- **Row budget**: `<= 160` words (`MAX_GRID_TABLE_ROW_WORDS`) and `<= 2048` bytes (`MAX_GRID_TABLE_ROW_BYTES`).
- **No `colspan > 1` or `rowspan > 1`**.
- **Inline cell content only**: `<td>`/`<th>` must contain ONLY text, `<b>`/`<i>`/`<code>`/`<sup>`/`<sub>`/`<span class="math">` — NO nested `<p>`, `<div>`, `<ul>`, `<pre>`, `<img>`, `<hr>`, or `<a href>`.
- Set `border: 1px solid #000000;` on `table`/`th`/`td` for shared 1px grid borders (capped at 3px by firmware).

---

## 5. Image & Cover Pipeline Contract

Verified in `ImageToFramebufferDecoder.h/cpp`, `PngToFramebufferConverter.cpp`, `ImageBlock.cpp`, `CoverToBmpConverter.cpp`, `PngToBmpConverter.cpp`, and `platformio.ini:72`.

| Constraint | Verified Firmware Limit | Required Book Spec |
|---|---|---|
| Formats Supported | `.png`, `.jpg`/`.jpeg`, `.gif` (**NO `.svg`, NO `.webp`**) | **Opaque 8-bit grayscale `.png`** |
| Scanline Buffer (`PNG_MAX_BUFFERED_PIXELS`) | `16,416` bytes (`2×(pitch+1)+32`) | Always well below cap (`440px` gray = `914 B`) |
| Max Pixels | `8,388,608` px (`2048 × 3072` for covers) | Content **`<= 440 × 680` px**; Cover **`480 × 800` px** |
| Interlacing | Rejected by `PngToBmpConverter` (`interlace != 0`) | **Non-interlaced (`interlace = 0`) ONLY** |
| Alpha Channel | `PngToBmpConverter` **ignores alpha on covers** (turns transparent black if pixel RGB=0!); alpha disables fast portrait batching in `PngToFramebufferConverter` | **Composite on pure white (`255`) and strip alpha (`mode="L"`) for ALL PNGs** |
| Grayscale Levels | 4-level E-Ink (`0, 85, 170, 255`) | Quantize covers, diagrams, and formulas to `{0, 85, 170, 255}` |

### 5.1 Cover Generator API (`edu-book/src/cover_gen.py`)

`edu-book/src/cover_gen.py` generates verified `480 × 800` opaque 4-level grayscale (`mode="L"`, `{0, 85, 170, 255}`) PNG covers using our bundled `EduSerif` and `EduMono` fonts:

```python
from cover_gen import generate_master_cover, generate_topic_cover

# Master complete compendium cover:
generate_master_cover(
    "OEBPS/images/cover.png",
    title="CODEFORCES EDU",
    subtitle="Полный курс теории алгоритмов и структур данных",
    edition_note="ITMO Academy · Курс от сообщества",
    stats_line="2 курса · 10 тем · 45 уроков · X4C E-Ink",
)

# Optional per-topic pocket book cover:
generate_topic_cover(
    "OEBPS/images/cover.png",
    topic_title="Дерево отрезков, часть 1",
    course_title="ITMO Academy: пилотный курс",
    volume_number=3,
    lesson_count=4,
    step_count=12,
    topic_slug="segment-tree-part-1",
)
```

Register covers in `OEBPS/content.opf` for BOTH EPUB 2 and EPUB 3 (`ContentOpfParser.cpp:297, 343-352, 376-382`):
```xml
<meta name="cover" content="cover-image"/>
...
<item id="cover-image" href="images/cover.png" media-type="image/png" properties="cover-image"/>
```

---

## 6. EPUB Archive & Nested TOC Contract

Verified in `Epub.cpp:658-688`, `ContentOpfParser.cpp`, `TocNavParser.cpp`, `TocNcxParser.cpp`, `BookMetadataCache.cpp`, and `EpubReaderChapterSelectionActivity.cpp:61`.

1. **ZIP Packaging**:
   - Entry #0 MUST be `mimetype` stored **uncompressed** (`zipfile.ZIP_STORED`) containing exact ASCII bytes `application/epub+zip` (no trailing newline).
   - `META-INF/container.xml` pointing to `OEBPS/content.opf`.
2. **Hybrid EPUB 2 + EPUB 3 Navigation**:
   - CrossPoint prefers **EPUB 3 `OEBPS/nav.xhtml`** (`<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>`) and falls back to **EPUB 2 `OEBPS/toc.ncx`** (`media-type="application/x-dtbncx+xml"`). Emit **BOTH** identically structured!
3. **Strict `TocNavParser` Structure (`TocNavParser.cpp:72-170`)**:
   - Must contain `<nav epub:type="toc">` inside `<body>`.
   - Every `<li>` MUST contain a direct `<a href="...">Label</a>` **before** any nested `<ol>`. (Label-only `<span>` parents without `<a>` are silently ignored by `TocNavParser`!)
   - Plain NFC text inside `<a>` (no soft hyphens `U+00AD`).
4. **Strict `TocNcxParser` Structure (`TocNcxParser.cpp:57-166`)**:
   - Inside every `<navPoint>`, `<navLabel><text>...</text></navLabel>` MUST appear before `<content src="..."/>`, which MUST appear before any nested `<navPoint>`.
5. **Hierarchy Depth**:
   - CrossPoint indents each TOC level by `2 × (level - 1)` spaces (`EpubReaderChapterSelectionActivity.cpp:61`).
   - Use **3–4 levels maximum**:
     - Level 1: Course / Part Divider (`0` spaces)
     - Level 2: Topic Divider (`2` spaces)
     - Level 3: Lesson / Theory Step (`4` spaces; or Level 3 Lesson + Level 4 Step = `6` spaces)
   - Link each TOC item to its dedicated spine XHTML file (`chapters/...xhtml`) rather than mid-chapter `#anchors` (TOC `#anchors` force extra page breaks and anchor-table overhead).
6. **OPF Language Metadata**:
   - Set `<dc:language>ru</dc:language>` so CrossPoint selects Russian Liang hyphenation (`hyph-ru.trie.h`) when user enables hyphenation.
