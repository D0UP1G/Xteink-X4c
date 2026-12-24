"""Video lecture subtitle/transcript prose converter & fallback notes generator.

Converts WebVTT (.vtt), SubRip (.srt), and JSON transcripts (YouTube json3,
youtube-transcript-api, Whisper segments, or plain transcript dicts) into clean,
readable Russian/English book prose for Xteink X4C E-Ink reading.

For video-only steps where no transcript or written theory exists, produces a
clean structured placeholder callout so no step is ever silently dropped from
the syllabus.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass
class SubtitleCue:
    """Single timed subtitle cue."""

    start_sec: float
    end_sec: float
    text: str


@dataclass
class TranscriptResult:
    """Structured result of converting video subtitles/transcript to book prose."""

    format: str
    language: str
    paragraphs: list[str] = field(default_factory=list)
    html: str = ""
    plain_text: str = ""
    cue_count: int = 0
    word_count: int = 0
    duration_sec: float | None = None


# ---------------------------------------------------------------------------
# Regexes & language / cleanup helpers
# ---------------------------------------------------------------------------

_VTT_TIMESTAMP_RE = re.compile(
    r"^\s*(?:(?P<sh>\d{1,2}):)?(?P<sm>\d{2}):(?P<ss>\d{2})[.,](?P<sms>\d{1,3})"
    r"\s*-->\s*"
    r"(?:(?P<eh>\d{1,2}):)?(?P<em>\d{2}):(?P<es>\d{2})[.,](?P<ems>\d{1,3})",
    re.MULTILINE,
)

_VTT_INLINE_TAG_RE = re.compile(
    r"</?(?:c(?:\.[^>]*)?|v(?:\s+[^>]*)?|i|b|u|ruby|rt|lang(?:\s+[^>]*)?|font(?:\s+[^>]*)?|span(?:\s+[^>]*)?)>",
    re.IGNORECASE,
)
_VTT_WORD_TIME_RE = re.compile(r"<\d{1,2}:\d{2}:\d{2}[.,]\d{1,3}>")
_ASS_TAG_RE = re.compile(r"\{\\[^}]*\}")

# Stage/sound annotations that add noise in written prose
_NOISE_BRACKET_RE = re.compile(
    r"[\[(]\s*(?:"
    r"музыка|аплодисменты|смех|тишина|шум|заставка|интро|пауза|"
    r"music|applause|laughter|silence|noise|intro|outro|inaudible|crosstalk"
    r")(?:\s+[^\]()]{0,24})?\s*[\])]",
    re.IGNORECASE,
)

# Standalone spoken hesitation fillers (conservative: never remove valid words)
_RU_FILLER_RE = re.compile(
    r"(?<!\w)(?:э+[- ]?э+|ээ+|мм+|аа+м|хм+|гм+)(?!\w)",
    re.IGNORECASE,
)
_EN_FILLER_RE = re.compile(
    r"(?<!\w)(?:uh+|um+|erm+|hmm+)(?!\w)",
    re.IGNORECASE,
)

# Immediate duplicated short filler/function word (stutter like "и и ", "the the ")
_STUTTER_RE = re.compile(
    r"\b(и|в|на|что|ну|вот|как|мы|это|the|a|an|to|of|in|and|that|we|is)\s+\1\b",
    re.IGNORECASE,
)

_CYRILLIC_RE = re.compile(r"[А-Яа-яЁё]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9]+")
_MULTI_SPACE_RE = re.compile(r"\s+")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.;:!?])")
_MISSING_SPACE_AFTER_PUNCT_RE = re.compile(r"([,;!?])([А-Яа-яЁёA-Za-z])")
_SENTENCE_END_RE = re.compile(r"[.!?…][\"'»)\]]*$")


def detect_language(text: str) -> str:
    """Detect primary language ('ru', 'en', or 'mixed') from character distribution."""
    if not text:
        return "ru"
    cyr = len(_CYRILLIC_RE.findall(text))
    lat = len(_LATIN_RE.findall(text))
    total = cyr + lat
    if total == 0:
        return "ru"
    cyr_ratio = cyr / total
    if cyr_ratio >= 0.35:
        # Russian algorithmic texts naturally contain English identifiers / O(n log n)
        return "ru"
    if cyr_ratio <= 0.08:
        return "en"
    return "mixed"


def _parse_ts(h: str | None, m: str, s: str, ms: str) -> float:
    hours = int(h) if h else 0
    minutes = int(m)
    seconds = int(s)
    millis = int(ms.ljust(3, "0")[:3])
    return hours * 3600.0 + minutes * 60.0 + seconds + millis / 1000.0


def clean_cue_text(text: str) -> str:
    """Strip subtitle formatting tags, sound markers, and spoken hesitation noise."""
    if not text:
        return ""
    cleaned = html.unescape(text)
    cleaned = cleaned.replace("\ufeff", "").replace("\u200b", "").replace("\xa0", " ")
    cleaned = _VTT_WORD_TIME_RE.sub("", cleaned)
    cleaned = _VTT_INLINE_TAG_RE.sub("", cleaned)
    cleaned = _ASS_TAG_RE.sub("", cleaned)
    # Remove any remaining simple angle-bracket formatting tags like <i>, </b>
    cleaned = re.sub(r"</?[a-zA-Z][^>]{0,30}>", "", cleaned)
    cleaned = _NOISE_BRACKET_RE.sub(" ", cleaned)
    # Remove leading speaker dash artifacts only when lone music symbol
    cleaned = cleaned.replace("♪", " ").replace("♫", " ")
    cleaned = _RU_FILLER_RE.sub("", cleaned)
    cleaned = _EN_FILLER_RE.sub("", cleaned)
    # Collapse whitespace
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
    # Fix punctuation spacing artifacts left by removed fillers
    cleaned = re.sub(r",\s*,+", ",", cleaned)
    cleaned = re.sub(r"^\s*[,;]+\s*", "", cleaned)
    cleaned = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", cleaned)
    return cleaned.strip()


def _dedupe_rolling_lines(lines: list[str]) -> list[str]:
    """Remove consecutive identical lines inside a cue block."""
    out: list[str] = []
    for raw in lines:
        line = clean_cue_text(raw)
        if not line:
            continue
        if out and out[-1].lower() == line.lower():
            continue
        out.append(line)
    return out


# ---------------------------------------------------------------------------
# Parsers: VTT, SRT, JSON transcripts
# ---------------------------------------------------------------------------


def parse_vtt(vtt_text: str) -> list[SubtitleCue]:
    """Parse WebVTT subtitle content into ordered SubtitleCue objects."""
    if not vtt_text:
        return []
    text = vtt_text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n{2,}", text.strip())
    cues: list[SubtitleCue] = []

    for block in blocks:
        raw_lines = [ln.rstrip() for ln in block.split("\n") if ln.strip() != ""]
        if not raw_lines:
            continue
        first = raw_lines[0].strip()
        upper = first.upper()
        if upper.startswith("WEBVTT") or upper.startswith("NOTE") or upper.startswith("STYLE") or upper.startswith("REGION"):
            # Skip header/comment/style block unless a timestamp appears later in the same block
            ts_idx = next((idx for idx, ln in enumerate(raw_lines) if _VTT_TIMESTAMP_RE.match(ln)), None)
            if ts_idx is None:
                continue
            raw_lines = raw_lines[ts_idx:]

        ts_idx = next((idx for idx, ln in enumerate(raw_lines) if _VTT_TIMESTAMP_RE.match(ln)), None)
        if ts_idx is None:
            continue
        m = _VTT_TIMESTAMP_RE.match(raw_lines[ts_idx])
        if not m:
            continue

        start_sec = _parse_ts(m.group("sh"), m.group("sm"), m.group("ss"), m.group("sms"))
        end_sec = _parse_ts(m.group("eh"), m.group("em"), m.group("es"), m.group("ems"))
        payload_lines = _dedupe_rolling_lines(raw_lines[ts_idx + 1 :])
        if not payload_lines:
            continue
        cue_text = " ".join(payload_lines)
        cues.append(SubtitleCue(start_sec=start_sec, end_sec=end_sec, text=cue_text))

    return cues


def parse_srt(srt_text: str) -> list[SubtitleCue]:
    """Parse SubRip (.srt) subtitle content into ordered SubtitleCue objects."""
    # Our timestamp regex accepts both ',' and '.' milliseconds, so SRT parsing shares logic cleanly.
    return parse_vtt(srt_text)


def parse_json_transcript(raw_json: str | dict[str, Any] | list[Any]) -> list[SubtitleCue]:
    """Parse JSON transcript formats (YouTube json3, youtube-transcript-api, Whisper, custom)."""
    data: Any
    if isinstance(raw_json, str):
        stripped = raw_json.strip()
        if not stripped:
            return []
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            return []
    else:
        data = raw_json

    cues: list[SubtitleCue] = []

    # Case 1: YouTube json3 format: {"events": [{"tStartMs": ..., "dDurationMs": ..., "segs": [{"utf8": "..."}]}]}
    if isinstance(data, dict) and isinstance(data.get("events"), list):
        for ev in data["events"]:
            if not isinstance(ev, dict):
                continue
            segs = ev.get("segs")
            if not isinstance(segs, list):
                continue
            raw_txt = "".join(str(seg.get("utf8") or "") for seg in segs if isinstance(seg, dict))
            cleaned = clean_cue_text(raw_txt)
            if not cleaned:
                continue
            start_ms = float(ev.get("tStartMs") or 0.0)
            dur_ms = float(ev.get("dDurationMs") or 0.0)
            cues.append(
                SubtitleCue(
                    start_sec=start_ms / 1000.0,
                    end_sec=(start_ms + dur_ms) / 1000.0,
                    text=cleaned,
                )
            )
        return cues

    # Case 2: Dict wrapping segments/cues/items/transcript
    items: list[Any] | None = None
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for key in ("segments", "cues", "items", "captions", "subtitles", "transcript"):
            val = data.get(key)
            if isinstance(val, list):
                items = val
                break
        if items is None:
            # Plain text transcript inside dict
            for key in ("text", "transcript", "content"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    for idx, para in enumerate(re.split(r"\n{2,}", val.strip())):
                        cleaned = clean_cue_text(para)
                        if cleaned:
                            cues.append(SubtitleCue(start_sec=idx * 5.0, end_sec=idx * 5.0 + 4.0, text=cleaned))
                    return cues

    if not items:
        return cues

    for idx, item in enumerate(items):
        if isinstance(item, str):
            cleaned = clean_cue_text(item)
            if cleaned:
                cues.append(SubtitleCue(start_sec=float(idx), end_sec=float(idx) + 1.0, text=cleaned))
            continue
        if not isinstance(item, dict):
            continue
        raw_txt = str(item.get("text") or item.get("utf8") or item.get("content") or "")
        cleaned = clean_cue_text(raw_txt)
        if not cleaned:
            continue
        start = float(item.get("start") if item.get("start") is not None else item.get("start_sec", item.get("offset", idx * 2.0)))
        if item.get("end") is not None:
            end = float(item["end"])
        elif item.get("end_sec") is not None:
            end = float(item["end_sec"])
        elif item.get("duration") is not None:
            end = start + float(item["duration"])
        elif item.get("dur") is not None:
            end = start + float(item["dur"])
        else:
            end = start + 2.0
        cues.append(SubtitleCue(start_sec=start, end_sec=max(start, end), text=cleaned))

    return cues


def parse_subtitles(content: str | dict[str, Any] | list[Any], fmt: str = "auto") -> tuple[str, list[SubtitleCue]]:
    """Auto-detect and parse VTT, SRT, JSON transcript, or plain text into cues."""
    norm_fmt = (fmt or "auto").strip().lower()
    if isinstance(content, (dict, list)):
        return "json", parse_json_transcript(content)

    text = str(content or "").strip()
    if not text:
        return "empty", []

    if norm_fmt in ("json", "json3") or (norm_fmt == "auto" and text[0] in ("{", "[")):
        cues = parse_json_transcript(text)
        if cues:
            return "json", cues

    if norm_fmt == "vtt" or (norm_fmt == "auto" and text.lstrip("\ufeff").upper().startswith("WEBVTT")):
        return "vtt", parse_vtt(text)

    if norm_fmt == "srt" or (norm_fmt == "auto" and _VTT_TIMESTAMP_RE.search(text)):
        detected = "srt" if "," in text.split("-->", 1)[0] else "vtt"
        return (norm_fmt if norm_fmt in ("vtt", "srt") else detected), parse_vtt(text)

    # Plain prose fallback
    cues = []
    for idx, para in enumerate(re.split(r"\n{2,}", text)):
        cleaned = clean_cue_text(para)
        if cleaned:
            cues.append(SubtitleCue(start_sec=idx * 5.0, end_sec=idx * 5.0 + 4.0, text=cleaned))
    return "text", cues


# ---------------------------------------------------------------------------
# Cue merging & prose polishing
# ---------------------------------------------------------------------------


def _strip_overlap(previous_text: str, next_text: str) -> str:
    """Remove rolling-caption prefix overlap between consecutive subtitle cues.

    YouTube auto-generated VTT subtitles frequently repeat the trailing words
    of cue N at the start of cue N+1. This checks word-boundary suffix/prefix
    overlaps and removes the duplicated prefix cleanly.
    """
    if not previous_text or not next_text:
        return next_text

    prev_norm = previous_text.strip()
    next_norm = next_text.strip()
    if prev_norm.lower() == next_norm.lower():
        return ""
    if prev_norm.lower().endswith(next_norm.lower()):
        return ""
    if next_norm.lower().startswith(prev_norm.lower()):
        remainder = next_norm[len(prev_norm) :].lstrip(" ,;:-")
        return remainder

    prev_words = prev_norm.split()
    next_words = next_norm.split()
    max_overlap = min(len(prev_words), len(next_words), 14)

    for overlap in range(max_overlap, 1, -1):
        p_tail = [w.lower().strip(".,!?;:\"'()[]") for w in prev_words[-overlap:]]
        n_head = [w.lower().strip(".,!?;:\"'()[]") for w in next_words[:overlap]]
        if p_tail == n_head:
            return " ".join(next_words[overlap:]).strip()

    return next_norm


def _polish_paragraph(text: str) -> str:
    """Polish merged subtitle text into clean book prose."""
    out = _MULTI_SPACE_RE.sub(" ", text).strip()
    if not out:
        return ""
    # Deduplicate simple stutters ("и и", "the the")
    out = _STUTTER_RE.sub(r"\1", out)
    out = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", out)
    out = _MISSING_SPACE_AFTER_PUNCT_RE.sub(r"\1 \2", out)
    out = re.sub(r"\s*—\s*", " — ", out)
    out = re.sub(r",\s*,+", ",", out)
    out = re.sub(r"\.\s*,", ".", out)
    out = _MULTI_SPACE_RE.sub(" ", out).strip()

    # Capitalize start of paragraph if first letter is lowercase (but keep identifiers like `a_i` or `n`)
    if len(out) >= 2 and out[0].isalpha() and out[0].islower() and out[1].isalpha() and out[1].islower():
        out = out[0].upper() + out[1:]

    # Ensure paragraph ends with terminal punctuation if it is a multi-word sentence
    if len(out.split()) >= 4 and not _SENTENCE_END_RE.search(out) and not out.endswith(":"):
        out = out.rstrip(",; ") + "."
    return out


def merge_cues_to_paragraphs(
    cues: list[SubtitleCue],
    *,
    pause_gap_sec: float = 2.5,
    max_paragraph_chars: int = 580,
    min_paragraph_chars: int = 180,
) -> list[str]:
    """Merge fragmented subtitle cues into clean, well-proportioned paragraphs."""
    if not cues:
        return []

    paragraphs: list[str] = []
    buf: list[str] = []
    buf_len = 0
    prev_end: float | None = None
    prev_raw_text = ""

    def _flush() -> None:
        nonlocal buf, buf_len
        if not buf:
            return
        merged = _polish_paragraph(" ".join(buf))
        if merged:
            paragraphs.append(merged)
        buf = []
        buf_len = 0

    for cue in cues:
        chunk = clean_cue_text(cue.text)
        if not chunk:
            continue

        # Remove rolling-window overlap with previous cue
        deduped = _strip_overlap(prev_raw_text, chunk)
        prev_raw_text = chunk
        if not deduped:
            prev_end = max(prev_end or 0.0, cue.end_sec)
            continue

        gap = (cue.start_sec - prev_end) if prev_end is not None else 0.0

        # Paragraph boundary on clear speaker pause after a sentence or substantial chunk
        if buf and gap >= pause_gap_sec and (buf_len >= min_paragraph_chars or _SENTENCE_END_RE.search(buf[-1])):
            _flush()

        # Also split after a completed sentence once paragraph reaches comfortable E-Ink length
        if buf and buf_len >= max_paragraph_chars and _SENTENCE_END_RE.search(buf[-1]):
            _flush()
        elif buf and buf_len >= int(max_paragraph_chars * 1.45):
            # Force clean break if subtitles completely lacked punctuation
            _flush()

        buf.append(deduped)
        buf_len += len(deduped) + 1
        prev_end = max(prev_end or 0.0, cue.end_sec)

    _flush()
    return paragraphs


def _format_duration(duration_sec: float | None) -> str:
    if duration_sec is None or duration_sec <= 0:
        return ""
    total = int(round(duration_sec))
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


# ---------------------------------------------------------------------------
# HTML Callout Builders
# ---------------------------------------------------------------------------


def build_video_notes_html(
    content: str | dict[str, Any] | list[Any],
    *,
    fmt: str = "auto",
    title: str = "",
    video_url: str = "",
    slides: list[dict[str, str]] | None = None,
    language: str | None = None,
) -> TranscriptResult:
    """Convert raw VTT/SRT/JSON subtitles into structured callout XHTML prose."""
    detected_fmt, cues = parse_subtitles(content, fmt=fmt)
    paragraphs = merge_cues_to_paragraphs(cues)
    plain_text = "\n\n".join(paragraphs)
    lang = language or detect_language(plain_text or title)
    duration_sec = max((c.end_sec for c in cues), default=None) if cues else None
    word_count = len(_WORD_RE.findall(plain_text))

    if not paragraphs:
        return TranscriptResult(
            format=detected_fmt,
            language=lang,
            paragraphs=[],
            html="",
            plain_text="",
            cue_count=len(cues),
            word_count=0,
            duration_sec=duration_sec,
        )

    is_en = lang == "en"
    heading = "Video Lecture Notes" if is_en else "Конспект видеолекции"
    if title:
        heading = f"{heading}: {title}"

    parts: list[str] = [
        '<div class="callout video-notes">',
        f"<h4>{html.escape(heading)}</h4>",
    ]
    dur_str = _format_duration(duration_sec)
    if dur_str:
        meta_label = f"Duration: {dur_str}" if is_en else f"Длительность лекции: {dur_str}"
        parts.append(f'<p class="callout-meta"><em>{html.escape(meta_label)}</em></p>')

    for para in paragraphs:
        parts.append(f"<p>{html.escape(para)}</p>")

    if slides:
        slide_heading = "Slides &amp; Materials:" if is_en else "Слайды и материалы:"
        slide_items = []
        for s in slides:
            stitle = str(s.get("title") or s.get("url") or "").strip()
            surl = str(s.get("url") or "").strip()
            if stitle and surl:
                slide_items.append(f"<li>{html.escape(stitle)} (<code>{html.escape(surl)}</code>)</li>")
            elif surl:
                slide_items.append(f"<li><code>{html.escape(surl)}</code></li>")
        if slide_items:
            parts.append(f"<p><strong>{slide_heading}</strong></p>")
            parts.append("<ul>" + "".join(slide_items) + "</ul>")

    if video_url:
        src_label = "Original video:" if is_en else "Оригинал видео:"
        parts.append(f"<p><em>{src_label}</em> <code>{html.escape(video_url)}</code></p>")

    parts.append("</div>")
    return TranscriptResult(
        format=detected_fmt,
        language=lang,
        paragraphs=paragraphs,
        html="\n".join(parts),
        plain_text=plain_text,
        cue_count=len(cues),
        word_count=word_count,
        duration_sec=duration_sec,
    )


def build_video_placeholder_html(
    *,
    title: str,
    source_url: str,
    topic_title: str = "",
    lesson_title: str = "",
    videos: list[dict[str, Any]] | None = None,
    slides: list[dict[str, str]] | None = None,
    language: str | None = None,
) -> tuple[str, str]:
    """Build a clean structured placeholder callout for video-only steps without transcripts.

    Returns ``(xhtml_fragment, plain_text)``.
    """
    sample_text = " ".join(p for p in (title, topic_title, lesson_title) if p)
    lang = language or detect_language(sample_text)
    is_en = lang == "en"

    heading = "Video Lecture" if is_en else "Видеолекция"
    context_parts = [p for p in (topic_title, lesson_title) if p and p != title]
    context_str = " — ".join(context_parts)

    parts: list[str] = [
        '<div class="callout video-placeholder">',
        f"<h4>{html.escape(heading)}</h4>",
    ]
    plain_lines: list[str] = [heading]

    if is_en:
        intro = f'This step is presented as a video lecture: "{title}". No written notes or subtitle transcript were available on the source page.'
        if context_str:
            intro = f'This step ({context_str}) is presented as a video lecture: "{title}". No written notes or subtitle transcript were available on the source page.'
        parts.append(f"<p>{html.escape(intro)}</p>")
        plain_lines.append(intro)
    else:
        if context_str:
            intro = (
                f"Этот шаг ({context_str}) представлен в формате видеолекции: «{title}». "
                "Текстовый конспект и субтитры на исходной странице отсутствуют."
            )
        else:
            intro = (
                f"Этот шаг представлен в формате видеолекции: «{title}». "
                "Текстовый конспект и субтитры на исходной странице отсутствуют."
            )
        parts.append(f"<p>{html.escape(intro)}</p>")
        plain_lines.append(intro)

    if videos:
        for vid in videos:
            dur = _format_duration(vid.get("duration_sec"))
            vtitle = str(vid.get("title") or "").strip()
            vurl = str(vid.get("url") or "").strip()
            meta_bits = []
            if vtitle and vtitle != title:
                meta_bits.append(vtitle)
            if dur:
                meta_bits.append(f"{'Duration' if is_en else 'Длительность'}: {dur}")
            if meta_bits:
                line = " · ".join(meta_bits)
                parts.append(f"<p><em>{html.escape(line)}</em></p>")
                plain_lines.append(line)
            if vurl and vurl != source_url:
                vlabel = "Video URL:" if is_en else "Ссылка на видео:"
                parts.append(f"<p>{vlabel} <code>{html.escape(vurl)}</code></p>")
                plain_lines.append(f"{vlabel} {vurl}")

    if slides:
        slide_label = "Presentation / Slides:" if is_en else "Презентация / слайды:"
        items = []
        for s in slides:
            stitle = str(s.get("title") or "").strip()
            surl = str(s.get("url") or "").strip()
            if stitle and surl:
                items.append(f"<li>{html.escape(stitle)} (<code>{html.escape(surl)}</code>)</li>")
                plain_lines.append(f"{stitle}: {surl}")
            elif surl:
                items.append(f"<li><code>{html.escape(surl)}</code></li>")
                plain_lines.append(surl)
        if items:
            parts.append(f"<p><strong>{slide_label}</strong></p>")
            parts.append("<ul>" + "".join(items) + "</ul>")

    if source_url:
        orig_label = "Original Codeforces EDU page:" if is_en else "Оригинал на Codeforces EDU:"
        parts.append(f"<p>{orig_label} <code>{html.escape(source_url)}</code></p>")
        plain_lines.append(f"{orig_label} {source_url}")

    parts.append("</div>")
    return "\n".join(parts), "\n".join(plain_lines)
