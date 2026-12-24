"""Codeforces EDU semantic HTML parser for courses, syllabi, and theory steps.

Parses:
1. Course catalog pages (/edu/courses)
2. Course syllabus pages (/edu/course/<cid>) and lesson overviews (/edu/course/<cid>/lesson/<lid>)
   -> ordered Modules/Topics, Lessons, and Theory Steps (strictly EXCLUDING practice,
   problems, contests, standings, submissions, user status, and navigation chrome).
3. Individual theory step pages (/edu/course/<cid>/lesson/<lid>/<part>[/<step>])
   -> clean semantic IR (`StepDocument`) with well-formed XHTML `body_html`,
   expanded spoilers as `<div class="callout spoiler">`, verbatim `<pre><code>`,
   normalized LaTeX math (`$$...$$` display from CF 6-dollar `$$$$$$` / MathJax display,
   `$$$...$$$` inline, plus `.tex-span`), images, videos, and slide links.
"""

from __future__ import annotations

import hashlib
import html
import re
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup, Comment, NavigableString, Tag

try:
    from . import video_notes
except ImportError:
    import video_notes

# Prefer lxml when available, fall back gracefully to stdlib html.parser
try:
    import lxml  # noqa: F401

    _BS4_PARSER = "lxml"
except ImportError:
    _BS4_PARSER = "html.parser"

# ---------------------------------------------------------------------------
# Data models (Canonical IR)
# ---------------------------------------------------------------------------


@dataclass
class ImageRef:
    """Reference to an image extracted from a theory step."""

    id: str
    original_url: str
    local_path: str = ""
    alt: str = ""
    caption: str = ""
    width: int | None = None
    height: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class VideoRef:
    """Reference to an embedded or linked video lecture."""

    url: str
    provider: str = "other"
    title: str = ""
    duration_sec: float | None = None
    subtitles: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SlideRef:
    """Reference to downloadable lecture slides / PDF notes."""

    url: str
    title: str
    file_type: str = "pdf"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StepDocument:
    """Canonical semantic IR for a single Codeforces EDU theory step."""

    id: str
    slug: str
    course_id: str
    course_title: str
    topic_id: str
    topic_title: str
    lesson_id: str
    lesson_title: str
    step_number: int
    title: str
    url: str
    content_kind: str  # written_theory | written_and_video | video_transcript | video_only
    language: str  # ru | en | mixed
    body_html: str
    summary: str = ""
    images: list[ImageRef] = field(default_factory=list)
    videos: list[VideoRef] = field(default_factory=list)
    slides: list[SlideRef] = field(default_factory=list)
    formula_count: int = 0
    inline_formula_count: int = 0
    display_formula_count: int = 0
    code_block_count: int = 0
    spoiler_count: int = 0
    table_count: int = 0
    word_count: int = 0
    order: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "slug": self.slug,
            "course_id": self.course_id,
            "course_title": self.course_title,
            "topic_id": self.topic_id,
            "topic_title": self.topic_title,
            "lesson_id": self.lesson_id,
            "lesson_title": self.lesson_title,
            "step_number": self.step_number,
            "title": self.title,
            "url": self.url,
            "content_kind": self.content_kind,
            "language": self.language,
            "body_html": self.body_html,
            "summary": self.summary,
            "images": [img.to_dict() for img in self.images],
            "videos": [vid.to_dict() for vid in self.videos],
            "slides": [sl.to_dict() for sl in self.slides],
            "formula_count": self.formula_count,
            "inline_formula_count": self.inline_formula_count,
            "display_formula_count": self.display_formula_count,
            "code_block_count": self.code_block_count,
            "spoiler_count": self.spoiler_count,
            "table_count": self.table_count,
            "word_count": self.word_count,
            "order": self.order,
        }


@dataclass
class CourseCatalogEntry:
    """Course entry parsed from /edu/courses."""

    id: str
    slug: str
    title: str
    subtitle: str
    url: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SyllabusStepRef:
    """Step reference parsed from a course or lesson syllabus page."""

    step_number: int
    title: str
    url: str
    lesson_num: str
    part_num: str | None = None
    step_num: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SyllabusLesson:
    """Lesson entry in a course syllabus."""

    id: str
    slug: str
    title: str
    url: str
    order: int
    lesson_num: str = ""
    steps: list[SyllabusStepRef] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "slug": self.slug,
            "title": self.title,
            "url": self.url,
            "order": self.order,
            "lesson_num": self.lesson_num,
            "steps": [s.to_dict() for s in self.steps],
        }


@dataclass
class SyllabusTopic:
    """Topic / Module entry in a course syllabus."""

    id: str
    slug: str
    title: str
    description: str
    url: str
    order: int
    lessons: list[SyllabusLesson] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "slug": self.slug,
            "title": self.title,
            "description": self.description,
            "url": self.url,
            "order": self.order,
            "lessons": [ls.to_dict() for ls in self.lessons],
        }


@dataclass
class CourseSyllabus:
    """Complete parsed course syllabus."""

    id: str
    slug: str
    title: str
    subtitle: str
    url: str
    topics: list[SyllabusTopic] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "slug": self.slug,
            "title": self.title,
            "subtitle": self.subtitle,
            "url": self.url,
            "topics": [t.to_dict() for t in self.topics],
        }


# ---------------------------------------------------------------------------
# Verified Live Codeforces EDU Catalog (fallback & canonical ordering)
# ---------------------------------------------------------------------------

KNOWN_EDU_COURSES: list[dict[str, Any]] = [
    {
        "id": "2",
        "title": "ITMO Academy: пилотный курс",
        "subtitle": "Алгоритмы и структуры данных (ИТМО)",
        "url": "https://codeforces.com/edu/course/2",
        "lessons": [
            {"lesson_num": "3", "title": "Z-функция", "steps": 4},
            {"lesson_num": "2", "title": "Суффиксный массив", "steps": 5},
            {"lesson_num": "4", "title": "Дерево отрезков, часть 1", "steps": 4},
            {"lesson_num": "5", "title": "Дерево отрезков, часть 2", "steps": 4},
            {"lesson_num": "6", "title": "Двоичный поиск", "steps": 5},
            {"lesson_num": "7", "title": "Система непересекающихся множеств", "steps": 3},
            {"lesson_num": "8", "title": "Введение в теорию графов", "steps": 4},
            {"lesson_num": "9", "title": "Метод двух указателей", "steps": 3},
        ],
    },
    {
        "id": "3",
        "title": "Курс от сообщества",
        "subtitle": "Дополнительные темы от сообщества Codeforces",
        "url": "https://codeforces.com/edu/course/3",
        "lessons": [
            {"lesson_num": "10", "title": "Префиксные суммы и разностные массивы", "steps": 4},
            {"lesson_num": "18", "title": "Sparse Tables", "steps": 3},
            {"lesson_num": "19", "title": "Dynamic Programming", "steps": 5},
        ],
    },
]

# Fast lookup for canonical (course_id, lesson_num) ordering and default metadata
CANONICAL_COURSE_ORDER: dict[str, int] = {
    c["id"]: idx for idx, c in enumerate(KNOWN_EDU_COURSES, start=1)
}
CANONICAL_LESSON_ORDER: dict[tuple[str, str], int] = {
    (c["id"], ls["lesson_num"]): idx
    for c in KNOWN_EDU_COURSES
    for idx, ls in enumerate(c["lessons"], start=1)
}
CANONICAL_LESSON_TITLES: dict[tuple[str, str], str] = {
    (c["id"], ls["lesson_num"]): ls["title"]
    for c in KNOWN_EDU_COURSES
    for ls in c["lessons"]
}
CANONICAL_COURSE_TITLES: dict[str, str] = {c["id"]: c["title"] for c in KNOWN_EDU_COURSES}

# ---------------------------------------------------------------------------
# Transliteration & URL / Exclusion helpers
# ---------------------------------------------------------------------------

_CYRILLIC_TRANSLIT: dict[str, str] = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}

_EXCLUDED_URL_SEGMENTS = {
    "practice",
    "problem",
    "problems",
    "problemset",
    "submit",
    "submission",
    "submissions",
    "standings",
    "status",
    "my",
    "hacks",
    "room",
    "gym",
    "profile",
    "blog",
    "enter",
    "register",
    "logout",
    "ratings",
    "top",
    "friends",
    "settings",
    "usertalk",
    "talks",
}

# Exact normalized tab/link labels that designate practice/nav tabs rather than theory steps
_EXCLUDED_EXACT_LABELS = {
    "practice",
    "problems",
    "problem",
    "tasks",
    "task",
    "standings",
    "submissions",
    "submission",
    "submit",
    "submit code",
    "status",
    "my submissions",
    "my",
    "hacks",
    "room",
    "register",
    "enroll",
    "enter",
    "login",
    "logout",
    "практика",
    "задачи",
    "задача",
    "посылки",
    "посылка",
    "положение",
    "таблица результатов",
    "отослать",
    "отправить",
    "статус",
    "мои посылки",
    "мои решения",
    "решения",
    "взломы",
    "комната",
    "войти",
    "выйти",
    "регистрация",
    "записаться",
    "участники",
    "результаты практики",
    "practice results",
}

_GENERIC_SYLLABUS_HEADINGS = {
    "уроки",
    "список уроков",
    "темы",
    "модули",
    "программа курса",
    "содержание",
    "материалы",
    "материалы курса",
    "шаги",
    "lessons",
    "topics",
    "modules",
    "course content",
    "syllabus",
    "steps",
}

_GENERIC_STEP_LABELS = {
    "теория",
    "theory",
    "описание шага",
    "step description",
}

_TEX_SECTION_CLASSES = {
    "tex-font-style-section",
    "tex-font-style-subsection",
    "tex-font-style-subsubsection",
}

_COURSE_PATH_RE = re.compile(r"^/edu/course/(\d+)/?$")
_LESSON_OVERVIEW_PATH_RE = re.compile(r"^/edu/course/(\d+)/lesson/(\d+)/?$")
_STEP_PATH_RE = re.compile(
    r"^/edu/course/(\d+)/lesson/(\d+)/(\d+)(?:/(\d+))?(?:/theory)?/?$",
    re.IGNORECASE,
)

_UI_IMAGE_SUBSTRINGS = (
    "/static/images/icons/",
    "/images/icons/",
    "/favicon",
    "vote-for",
    "vote-against",
    "star_yellow",
    "star_gray",
    "spinner",
    "ajax-loader",
    "loading.gif",
    "userpic",
    "no-avatar",
    "flags/",
    "flag-",
    "vk.png",
    "facebook.png",
    "twitter.png",
    "telegram.png",
    "share-",
    "badge-",
)

_SLIDE_EXTS = {".pdf", ".pptx", ".ppt", ".key", ".odp"}
_SLIDE_KEYWORDS_RE = re.compile(
    r"(?:слайд|презентац|конспект|pdf|slides?|presentation|handout|lecture\s*notes)",
    re.IGNORECASE,
)

_MULTI_WS_RE = re.compile(r"\s+")
_WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9]+")
_TRAILING_COUNTER_RE = re.compile(r"\s*[\[(]\s*\d+(?:\s+[a-zа-яё]+)?\s*[\])]\s*$", re.IGNORECASE)
_CF_TITLE_SUFFIX_RE = re.compile(r"\s*[-–—|]\s*Codeforces(?:\s+EDU)?\s*$", re.IGNORECASE)


def transliterate_slug(text: str, fallback: str = "item", max_len: int = 48) -> str:
    """Create a clean ASCII slug with Russian Cyrillic transliteration."""
    raw = (text or "").strip().lower()
    mapped = "".join(_CYRILLIC_TRANSLIT.get(ch, ch) for ch in raw)
    slug = re.sub(r"[^a-z0-9]+", "-", mapped).strip("-")
    if slug:
        return slug[:max_len].rstrip("-") or fallback
    digest = hashlib.sha256((text or fallback).encode("utf-8")).hexdigest()[:10]
    return f"{fallback}-{digest}"


def _clean_single_line(text: str, max_len: int = 240) -> str:
    cleaned = _MULTI_WS_RE.sub(" ", html.unescape(text or "")).strip()
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1].rstrip() + "…"
    return cleaned


def normalize_cf_url(href: str, base_url: str = "https://codeforces.com", *, keep_locale: bool = False) -> str:
    """Resolve and canonicalize a Codeforces URL (stripping fragments and locale noise)."""
    raw = (href or "").strip()
    if not raw:
        return ""
    joined = urljoin(base_url.rstrip("/") + "/", raw)
    parsed = urlparse(joined)
    path = parsed.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    # Canonicalize trailing /theory on Codeforces EDU step URLs to avoid duplicates
    if _STEP_PATH_RE.match(path) and path.lower().endswith("/theory"):
        path = path[: -len("/theory")]
    query_pairs = parse_qsl(parsed.query, keep_blank_values=False)
    if not keep_locale:
        query_pairs = [(k, v) for k, v in query_pairs if k.lower() != "locale"]
    clean_query = urlencode(query_pairs)
    return urlunparse((parsed.scheme or "https", parsed.netloc, path, "", clean_query, ""))


def extract_codeforces_ids_from_url(url: str) -> dict[str, str]:
    """Extract course_id, lesson_num, part_num, step_num from a Codeforces EDU URL."""
    parsed = urlparse(url or "")
    path = parsed.path.rstrip("/") or "/"
    m = _STEP_PATH_RE.match(path)
    if m:
        res = {"course_id": m.group(1), "lesson_num": m.group(2), "part_num": m.group(3)}
        if m.group(4):
            res["step_num"] = m.group(4)
        return res
    m = _LESSON_OVERVIEW_PATH_RE.match(path)
    if m:
        return {"course_id": m.group(1), "lesson_num": m.group(2)}
    m = _COURSE_PATH_RE.match(path)
    if m:
        return {"course_id": m.group(1)}
    return {}


def is_excluded_url(url: str) -> bool:
    """Return True if URL points to practice, problems, standings, submissions, or non-EDU chrome."""
    if not url:
        return True
    raw = url.strip()
    if raw.startswith(("#", "javascript:", "mailto:", "tel:")):
        return True
    parsed = urlparse(raw)
    path_lower = parsed.path.lower()
    parts = [p for p in path_lower.split("/") if p]
    if not parts:
        return True
    if any(p in _EXCLUDED_URL_SEGMENTS for p in parts):
        return True
    if "contest" in parts:
        # Both /contest/... and /edu/course/.../practice/contest/... are excluded
        return True
    if "contests" in parts:
        return True
    return False


def is_excluded_tab_title(title: str) -> bool:
    """Return True ONLY when a link/tab label represents practice/problems/standings chrome.

    Preserves legitimate theory titles like 'Применение к задачам' or 'Решение задачи RMQ'.
    """
    norm = _clean_single_line(title).lower()
    if not norm:
        return True
    norm_no_cnt = _TRAILING_COUNTER_RE.sub("", norm).strip(" :·-–—")
    if norm in _EXCLUDED_EXACT_LABELS or norm_no_cnt in _EXCLUDED_EXACT_LABELS:
        return True
    # E.g. "Step 1: Practice" or "Практика к уроку" / "Practice problems"
    if re.match(r"^(?:практика|practice|задачи|problems|посылки|submissions|положение|standings)\b(?:\s*[:\-–—(]|$)", norm_no_cnt):
        if not re.search(r"(?:теори|лекц|разбор|алгоритм|метод|поиск|дерев|массив|граф|функц|theory|lecture|algorithm)", norm_no_cnt):
            return True
    return False


def is_practice_or_problem_page(url: str, html_text: str) -> bool:
    """Detect whether an entire HTML page is a practice/problem/standings page that must be excluded."""
    if url and is_excluded_url(url):
        return True
    if not html_text:
        return False
    soup = BeautifulSoup(html_text, _BS4_PARSER)
    page = soup.select_one("#pageContent") or soup.body or soup
    has_problem = page.select_one(".problem-statement") is not None
    has_limits = (
        page.select_one(".time-limit") is not None
        or page.select_one(".memory-limit") is not None
    )
    has_theory = (
        page.select_one(".edu-theory") is not None
        or page.select_one(".eduTheory") is not None
        or page.select_one(".edu-step-content") is not None
    )
    if has_problem and has_limits and not has_theory:
        return True
    if page.select_one(".standings") is not None and not has_theory and page.select_one(".ttypography") is None:
        return True
    return False


# ---------------------------------------------------------------------------
# Course Catalog & Syllabus Parsers
# ---------------------------------------------------------------------------


def _strip_page_chrome(root: Tag) -> None:
    """Remove Codeforces global navigation, sidebars, footers, comments, and practice blocks."""
    for comment in root.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()
    selectors = (
        "#header",
        "#footer",
        "#sidebar",
        ".sidebox",
        ".menu-box",
        ".second-level-menu",
        ".comments",
        "#comments",
        ".comment-table",
        ".new-comments-box",
        ".comments-container",
        ".eduBreadcrumb",
        ".edu-breadcrumb",
        ".vjs-playlist",
        ".problem-statement",
        ".sample-tests",
        ".input-output-copier",
        ".time-limit",
        ".memory-limit",
        ".input-file",
        ".output-file",
        ".property-title",
        ".edu-practice",
        ".eduPractice",
        ".edu-problems",
        ".edu-practice-problems",
        ".standings",
        ".edu-navigation",
        ".edu-step-nav",
        ".edu-step-navigation",
        ".edu-lesson-nav",
        ".edu-tabs",
        ".edu-sidebar",
        ".pagination",
        ".userbox",
        ".lang-chooser",
        ".alert",
        ".cookie-banner",
    )
    for sel in selectors:
        for tag in list(root.select(sel)):
            tag.decompose()
    for tag_name in ("nav", "aside", "footer", "form"):
        for tag in list(root.find_all(tag_name)):
            tag.decompose()


def parse_courses_catalog(html_text: str, base_url: str = "https://codeforces.com") -> list[CourseCatalogEntry]:
    """Parse /edu/courses HTML into ordered CourseCatalogEntry objects."""
    soup = BeautifulSoup(html_text or "", _BS4_PARSER)
    root = soup.select_one("#pageContent") or soup.body or soup
    _strip_page_chrome(root)

    seen: dict[str, CourseCatalogEntry] = {}
    for link in root.find_all("a", href=True):
        href = str(link.get("href") or "").strip()
        if "#comment" in href.lower():
            continue
        if is_excluded_url(href):
            continue
        full_url = normalize_cf_url(href, base_url)
        parsed = urlparse(full_url)
        m = _COURSE_PATH_RE.match(parsed.path)
        if not m:
            continue
        cid = m.group(1)
        title = _clean_single_line(link.get_text(" "), 160)
        if not title or len(title) < 2 or is_excluded_tab_title(title):
            continue
        if cid in seen:
            continue

        subtitle = ""
        card = link.find_parent(["div", "tr", "li", "article"])
        if card is not None:
            desc_el = card.select_one(".edu-course-description, .eduCourseDescription, .course-description, p")
            if desc_el is not None:
                cand = _clean_single_line(desc_el.get_text(" "), 260)
                if cand and cand != title:
                    subtitle = cand

        seen[cid] = CourseCatalogEntry(
            id=cid,
            slug=transliterate_slug(title, fallback=f"course-{cid}"),
            title=title,
            subtitle=subtitle,
            url=full_url,
        )

    return list(seen.values())


def parse_course_syllabus(
    course_id: str,
    html_text: str,
    *,
    base_url: str = "https://codeforces.com",
    course_url: str = "",
) -> CourseSyllabus:
    """Parse /edu/course/<id> HTML into ordered Topics/Modules, Lessons, and Theory Steps."""
    soup = BeautifulSoup(html_text or "", _BS4_PARSER)
    page_title = ""
    if soup.title is not None:
        page_title = _CF_TITLE_SUFFIX_RE.sub("", _clean_single_line(soup.title.get_text(" "), 160)).strip()

    root = soup.select_one("#pageContent") or soup.select_one("main") or soup.body or soup
    _strip_page_chrome(root)

    course_title = f"Курс #{course_id}"
    for sel in (".edu-course-title", ".eduCourseTitle", "h1"):
        el = root.select_one(sel)
        if el is not None:
            cand = _clean_single_line(el.get_text(" "), 160)
            if cand:
                course_title = cand
                break
    else:
        if page_title:
            course_title = page_title

    subtitle = ""
    for sel in (".edu-course-description", ".eduCourseDescription", ".course-description"):
        el = root.select_one(sel)
        if el is not None:
            cand = _clean_single_line(el.get_text(" "), 300)
            if cand and cand != course_title:
                subtitle = cand
                break

    canonical_course_url = normalize_cf_url(course_url or f"/edu/course/{course_id}", base_url)

    topics_by_key: dict[str, SyllabusTopic] = {}
    topics_order: list[str] = []
    lessons_by_key: dict[str, SyllabusLesson] = {}
    seen_step_urls: set[str] = set()

    current_module_title = ""
    topic_counter = 0
    lesson_counter = 0

    def _get_or_create_topic(key: str, title: str, url: str = "", description: str = "") -> SyllabusTopic:
        nonlocal topic_counter
        if key in topics_by_key:
            topic = topics_by_key[key]
            if description and not topic.description:
                topic.description = description
            if url and not topic.url:
                topic.url = url
            return topic
        topic_counter += 1
        topic_id = f"c{course_id}-t{topic_counter}"
        topic = SyllabusTopic(
            id=topic_id,
            slug=transliterate_slug(title, fallback=f"topic-{topic_counter}"),
            title=title,
            description=description,
            url=url or canonical_course_url,
            order=topic_counter,
        )
        topics_by_key[key] = topic
        topics_order.append(key)
        return topic

    def _get_or_create_lesson(
        topic: SyllabusTopic,
        key: str,
        title: str,
        url: str,
        lesson_num: str,
    ) -> SyllabusLesson:
        nonlocal lesson_counter
        if key in lessons_by_key:
            return lessons_by_key[key]
        lesson_counter += 1
        lesson_id = f"c{course_id}-l{lesson_num}" if lesson_num else f"c{course_id}-l{lesson_counter}"
        if any(ls.id == lesson_id for t in topics_by_key.values() for ls in t.lessons):
            lesson_id = f"{lesson_id}-{lesson_counter}"
        lesson = SyllabusLesson(
            id=lesson_id,
            slug=transliterate_slug(title, fallback=f"lesson-{lesson_counter}"),
            title=title,
            url=url,
            order=len(topic.lessons) + 1,
            lesson_num=lesson_num,
        )
        topic.lessons.append(lesson)
        lessons_by_key[key] = lesson
        return lesson

    for el in root.find_all(["h2", "h3", "div", "a"]):
        if el.name in ("h2", "h3"):
            heading = _clean_single_line(el.get_text(" "), 160)
            if (
                heading
                and heading != course_title
                and not is_excluded_tab_title(heading)
                and heading.lower() not in _GENERIC_SYLLABUS_HEADINGS
            ):
                current_module_title = heading
            continue

        if el.name == "div":
            classes = set(el.get("class") or [])
            if classes & {"edu-topic-title", "edu-module-title", "eduTopicTitle", "eduModuleTitle"}:
                heading = _clean_single_line(el.get_text(" "), 160)
                if (
                    heading
                    and not is_excluded_tab_title(heading)
                    and heading.lower() not in _GENERIC_SYLLABUS_HEADINGS
                ):
                    current_module_title = heading
            continue

        if el.name != "a" or not el.has_attr("href"):
            continue

        href = str(el.get("href") or "").strip()
        if "#comment" in href.lower():
            continue
        if is_excluded_url(href):
            continue
        full_url = normalize_cf_url(href, base_url)
        parsed = urlparse(full_url)

        link_title = _clean_single_line(el.get_text(" "), 180)
        if not link_title or is_excluded_tab_title(link_title):
            continue

        # Pattern 1: Lesson/Topic overview link `/edu/course/<cid>/lesson/<lid>`
        m_lesson = _LESSON_OVERVIEW_PATH_RE.match(parsed.path)
        if m_lesson:
            link_cid, lesson_num = m_lesson.groups()
            if link_cid != str(course_id):
                continue
            desc = ""
            row = el.find_parent(["div", "tr", "li"])
            if row is not None:
                desc_el = row.select_one(".edu-lesson-description, .eduLessonDescription, p")
                if desc_el is not None:
                    cand = _clean_single_line(desc_el.get_text(" "), 260)
                    if cand and cand != link_title:
                        desc = cand
            if current_module_title:
                topic = _get_or_create_topic(f"mod:{current_module_title}", current_module_title)
                _get_or_create_lesson(topic, f"lesson:{lesson_num}", link_title, full_url, lesson_num)
            else:
                topic = _get_or_create_topic(f"lesson-topic:{lesson_num}", link_title, url=full_url, description=desc)
                _get_or_create_lesson(topic, f"lesson:{lesson_num}", link_title, full_url, lesson_num)
            continue

        # Pattern 2: Theory step link `/edu/course/<cid>/lesson/<lid>/<part>[/<step>]`
        m_step = _STEP_PATH_RE.match(parsed.path)
        if m_step:
            link_cid, lesson_num, part_num, step_num = m_step.groups()
            if link_cid != str(course_id):
                continue
            if full_url in seen_step_urls:
                continue
            seen_step_urls.add(full_url)

            if current_module_title:
                topic = _get_or_create_topic(f"mod:{current_module_title}", current_module_title)
            else:
                topic = _get_or_create_topic(
                    f"lesson-topic:{lesson_num}",
                    f"Урок {lesson_num}",
                    url=normalize_cf_url(f"/edu/course/{course_id}/lesson/{lesson_num}", base_url),
                )

            if step_num is not None:
                lesson_key = f"lesson:{lesson_num}:{part_num}"
                lesson_default_title = current_module_title or f"Урок {lesson_num}.{part_num}"
                lesson_url = normalize_cf_url(f"/edu/course/{course_id}/lesson/{lesson_num}/{part_num}", base_url)
                step_int = int(step_num)
            else:
                lesson_key = f"lesson:{lesson_num}"
                lesson_default_title = topic.title
                lesson_url = normalize_cf_url(f"/edu/course/{course_id}/lesson/{lesson_num}", base_url)
                step_int = int(part_num)

            lesson = _get_or_create_lesson(topic, lesson_key, lesson_default_title, lesson_url, lesson_num)
            clean_step_title = (
                f"Шаг {step_int}" if link_title.lower() in ("теория", "theory") else link_title
            )
            lesson.steps.append(
                SyllabusStepRef(
                    step_number=step_int,
                    title=clean_step_title,
                    url=full_url,
                    lesson_num=lesson_num,
                    part_num=part_num,
                    step_num=step_num,
                )
            )

    topics = [topics_by_key[k] for k in topics_order]
    return CourseSyllabus(
        id=str(course_id),
        slug=transliterate_slug(course_title, fallback=f"course-{course_id}"),
        title=course_title,
        subtitle=subtitle,
        url=canonical_course_url,
        topics=topics,
    )


def parse_lesson_overview(
    course_id: str,
    lesson_num: str,
    html_text: str,
    *,
    base_url: str = "https://codeforces.com",
    lesson_url: str = "",
) -> tuple[str, str, list[SyllabusStepRef]]:
    """Parse /edu/course/<cid>/lesson/<lid> HTML to extract title, description, and ordered theory steps."""
    soup = BeautifulSoup(html_text or "", _BS4_PARSER)
    root = soup.select_one("#pageContent") or soup.select_one("main") or soup.body or soup
    _strip_page_chrome(root)

    title = f"Урок {lesson_num}"
    for sel in (".edu-lesson-title", ".eduLessonTitle", "h1", "h2"):
        el = root.select_one(sel)
        if el is not None:
            cand = _clean_single_line(el.get_text(" "), 180)
            if cand and not is_excluded_tab_title(cand):
                title = cand
                break

    description = ""
    desc_el = root.select_one(".edu-lesson-description, .eduLessonDescription, .ttypography p")
    if desc_el is not None:
        cand = _clean_single_line(desc_el.get_text(" "), 300)
        if cand and cand != title:
            description = cand

    steps: list[SyllabusStepRef] = []
    seen_urls: set[str] = set()
    for link in root.find_all("a", href=True):
        href = str(link.get("href") or "").strip()
        if "#comment" in href.lower():
            continue
        if is_excluded_url(href):
            continue
        full_url = normalize_cf_url(href, base_url)
        if full_url in seen_urls:
            continue
        parsed = urlparse(full_url)
        m = _STEP_PATH_RE.match(parsed.path)
        if not m:
            continue
        link_cid, link_lid, part_num, step_num = m.groups()
        if link_cid != str(course_id) or link_lid != str(lesson_num):
            continue
        step_title = _clean_single_line(link.get_text(" "), 180)
        if not step_title or is_excluded_tab_title(step_title):
            continue
        seen_urls.add(full_url)
        steps.append(
            SyllabusStepRef(
                step_number=int(step_num or part_num),
                title=step_title,
                url=full_url,
                lesson_num=link_lid,
                part_num=part_num,
                step_num=step_num,
            )
        )

    return title, description, steps


# ---------------------------------------------------------------------------
# Phase A: Raw LaTeX Pre-Protection (before BS4 parsing!)
# ---------------------------------------------------------------------------

_RAW_SKIP_OPEN_RE = re.compile(r"<(script|style|pre|code)\b[^>]*>", re.IGNORECASE)
_BLOCK_CLOSE_RE = re.compile(
    r"</(?:p|div|td|th|li|h[1-6]|table|section|article|blockquote|pre|script|style|body|html)\b",
    re.IGNORECASE,
)
_MATH_TOKEN_RE = re.compile(r"@@X4C_(D|I)MATH_(\d+)@@")
_HTML_TAG_START_RE = re.compile(r"<(?:[A-Za-z][A-Za-z0-9:-]*|/[A-Za-z][A-Za-z0-9:-]*|![A-Za-z-])")


def _skip_html_tag(s: str, start: int) -> int:
    """Advance past an HTML tag starting at `start`, respecting quoted attributes."""
    n = len(s)
    i = start + 1
    quote: str | None = None
    while i < n:
        ch = s[i]
        if quote:
            if ch == quote:
                quote = None
        else:
            if ch in ('"', "'"):
                quote = ch
            elif ch == ">":
                return i + 1
        i += 1
    return n


def _protect_raw_latex_in_html(raw_html: str) -> tuple[str, dict[str, tuple[str, str]]]:
    """Replace raw LaTeX delimiters outside <script>/<style>/<pre>/<code>/tags with safe tokens.

    Handles Codeforces' exact conventions:
    - 6-dollar display math: `$$$$$$...$$$$$$` -> display token
    - 3-dollar inline math:  `$$$...$$$`       -> inline token
    - 2-dollar display math: `$$...$$`         -> display token
    - LaTeX display brackets: `\\[...\\]`      -> display token
    - LaTeX inline parens:   `\\(...\\)`       -> inline token

    Because raw `<` (like `$$$i<n$$$`) is captured BEFORE BeautifulSoup runs,
    HTML parsers never swallow `<n$$$ ... >` as a bogus HTML tag!
    """
    if not raw_html:
        return "", {}

    math_store: dict[str, tuple[str, str]] = {}
    out: list[str] = []
    i = 0
    n = len(raw_html)
    counter = 0

    def _register(kind: str, expr: str) -> str:
        nonlocal counter
        token = f"@@X4C_{kind}MATH_{counter}@@"
        counter += 1
        math_store[token] = (kind, html.unescape(expr).strip())
        return token

    while i < n:
        ch = raw_html[i]

        # 1. HTML comments: copy verbatim
        if ch == "<" and raw_html.startswith("<!--", i):
            end = raw_html.find("-->", i + 4)
            end = (end + 3) if end != -1 else n
            out.append(raw_html[i:end])
            i = end
            continue

        # 2. Raw-text / code containers (<script>, <style>, <pre>, <code>): copy verbatim!
        if ch == "<":
            m_skip = _RAW_SKIP_OPEN_RE.match(raw_html, i)
            if m_skip:
                tag_name = m_skip.group(1).lower()
                # Check self-closing
                if m_skip.group(0).rstrip().endswith("/>"):
                    out.append(m_skip.group(0))
                    i = m_skip.end()
                    continue
                close_re = re.compile(rf"</{tag_name}\s*>", re.IGNORECASE)
                m_close = close_re.search(raw_html, m_skip.end())
                end = m_close.end() if m_close else n
                out.append(raw_html[i:end])
                i = end
                continue

            # Regular HTML tag: skip without touching attributes
            if _HTML_TAG_START_RE.match(raw_html, i):
                end = _skip_html_tag(raw_html, i)
                out.append(raw_html[i:end])
                i = end
                continue

        # 3. Dollar-delimited LaTeX: 6-dollar (CF display), 3-dollar (CF inline), 2-dollar (display)
        if ch == "$":
            j = i
            while j < n and raw_html[j] == "$":
                j += 1
            run_len = j - i

            # Ignore escaped dollar `\$`
            if i > 0 and raw_html[i - 1] == "\\":
                out.append(raw_html[i:j])
                i = j
                continue

            delim: str | None = None
            kind = "I"
            if run_len == 6:
                delim = "$$$$$$"
                kind = "D"
            elif run_len == 3:
                delim = "$$$"
                kind = "I"
            elif run_len == 2:
                delim = "$$"
                kind = "D"

            if delim is not None:
                search_start = i + len(delim)
                search_limit = min(n, search_start + 8000)
                close_pos = raw_html.find(delim, search_start, search_limit)
                # For `$$`, make sure we didn't match the prefix of `$$$`
                while close_pos != -1 and delim == "$$" and close_pos + 2 < n and raw_html[close_pos + 2] == "$":
                    close_pos = raw_html.find(delim, close_pos + 3, search_limit)
                if close_pos != -1:
                    inner = raw_html[search_start:close_pos]
                    if inner.strip() and not _BLOCK_CLOSE_RE.search(inner):
                        out.append(_register(kind, inner))
                        i = close_pos + len(delim)
                        continue

            out.append(raw_html[i:j])
            i = j
            continue

        # 4. Standard LaTeX `\[...\]` and `\(...\)`
        if ch == "\\" and i + 1 < n and raw_html[i + 1] in ("[", "("):
            opener = raw_html[i : i + 2]
            closer = r"\]" if opener == r"\[" else r"\)"
            kind = "D" if opener == r"\[" else "I"
            search_start = i + 2
            search_limit = min(n, search_start + 8000)
            close_pos = raw_html.find(closer, search_start, search_limit)
            if close_pos != -1:
                inner = raw_html[search_start:close_pos]
                if inner.strip() and not _BLOCK_CLOSE_RE.search(inner):
                    out.append(_register(kind, inner))
                    i = close_pos + 2
                    continue

        out.append(ch)
        i += 1

    return "".join(out), math_store


# ---------------------------------------------------------------------------
# Phase B: MathJax / KaTeX DOM recovery & Video/Slide Extraction
# ---------------------------------------------------------------------------


def _recover_dom_math(soup: BeautifulSoup, math_store: dict[str, tuple[str, str]]) -> None:
    """Recover raw LaTeX from live-browser MathJax v2/v3 and KaTeX DOM nodes."""
    next_id = len(math_store)

    def _add(kind: str, expr: str) -> str:
        nonlocal next_id
        token = f"@@X4C_{kind}MATH_{next_id}@@"
        next_id += 1
        math_store[token] = (kind, html.unescape(expr).strip())
        return token

    # 1. MathJax v2: <script type="math/tex"> and <script type="math/tex; mode=display">
    for script in list(soup.find_all("script")):
        stype = str(script.get("type") or "").strip().lower()
        if not stype.startswith("math/tex"):
            continue
        expr = script.string if script.string is not None else script.get_text("")
        expr = (expr or "").strip()
        if not expr:
            script.decompose()
            continue
        kind = "D" if "mode=display" in stype else "I"
        token = _add(kind, expr)
        # If script is inside a MathJax_Display wrapper, place token OUTSIDE so removing
        # .MathJax_Display won't wipe out the recovered token!
        display_parent = script.find_parent(class_="MathJax_Display")
        if display_parent is not None:
            display_parent.insert_after(NavigableString(token))
            script.decompose()
        else:
            script.replace_with(NavigableString(token))

    # 2. KaTeX & MathJax v3: <annotation encoding="application/x-tex">
    for container in list(soup.select(".katex-display, .katex, mjx-container")):
        if container.parent is None:
            continue
        ann = container.find("annotation", attrs={"encoding": re.compile(r"x-tex", re.IGNORECASE)})
        if ann is None:
            continue
        expr = (ann.get_text("") or "").strip()
        if not expr:
            continue
        classes = set(container.get("class") or [])
        is_display = (
            "katex-display" in classes
            or str(container.get("display") or "").lower() == "true"
            or container.find_parent(class_="katex-display") is not None
        )
        token = _add("D" if is_display else "I", expr)
        container.replace_with(NavigableString(token))

    # 3. Strip MathJax rendered visual spans now that raw TeX has been restored
    for sel in (
        ".MathJax",
        ".MathJax_Display",
        ".MathJax_Preview",
        ".MathJax_CHTML",
        ".MathJax_SVG",
        ".MathJax_SVG_Display",
        ".MJX_Assistive_MathML",
        "#MathJax_Message",
        "#MathJax_Font_Test",
        "mjx-assistive-mml",
    ):
        for el in list(soup.select(sel)):
            el.decompose()


def _classify_video_provider(url: str) -> str:
    low = (url or "").lower()
    if "youtube.com" in low or "youtu.be" in low or "youtube-nocookie.com" in low:
        return "youtube"
    if "vimeo.com" in low:
        return "vimeo"
    if "codeforces.com" in low or "codeforces.org" in low or "espresso.codeforces" in low:
        return "codeforces"
    if any(low.endswith(ext) or f"{ext}?" in low for ext in (".mp4", ".webm", ".m3u8", ".ogv")):
        return "html5"
    return "iframe"


def _extract_videos_and_slides(root: Tag, base_url: str) -> tuple[list[VideoRef], list[SlideRef]]:
    """Extract videos, subtitle tracks, and downloadable slide links from a step container."""
    videos: list[VideoRef] = []
    seen_video_urls: set[str] = set()

    def _add_video(
        url: str,
        *,
        provider: str | None = None,
        title: str = "",
        duration_sec: float | None = None,
        subtitles: list[dict[str, str]] | None = None,
    ) -> None:
        norm = normalize_cf_url(url, base_url, keep_locale=True)
        if not norm or norm in seen_video_urls:
            if norm in seen_video_urls and subtitles:
                for v in videos:
                    if v.url == norm:
                        existing = {s["url"] for s in v.subtitles}
                        for sub in subtitles:
                            if sub["url"] not in existing:
                                v.subtitles.append(sub)
            return
        seen_video_urls.add(norm)
        videos.append(
            VideoRef(
                url=norm,
                provider=provider or _classify_video_provider(norm),
                title=_clean_single_line(title, 180),
                duration_sec=duration_sec,
                subtitles=list(subtitles or []),
            )
        )

    # 1. HTML5 <video> elements with <source> and <track>
    for vtag in root.find_all("video"):
        tracks: list[dict[str, str]] = []
        for track in vtag.find_all("track"):
            tsrc = str(track.get("src") or "").strip()
            if not tsrc:
                continue
            full_t = normalize_cf_url(tsrc, base_url, keep_locale=True)
            fmt = "srt" if ".srt" in full_t.lower() else "vtt"
            tracks.append(
                {
                    "url": full_t,
                    "lang": str(track.get("srclang") or track.get("lang") or "").strip(),
                    "label": str(track.get("label") or "").strip(),
                    "format": fmt,
                }
            )

        vtitle = str(vtag.get("title") or vtag.get("aria-label") or "").strip()
        dur_raw = vtag.get("data-duration")
        dur_sec = float(dur_raw) if dur_raw and str(dur_raw).replace(".", "", 1).isdigit() else None

        srcs: list[str] = []
        if vtag.get("src"):
            srcs.append(str(vtag.get("src")))
        for src_tag in vtag.find_all("source"):
            if src_tag.get("src"):
                srcs.append(str(src_tag.get("src")))
        if srcs:
            _add_video(srcs[0], title=vtitle, duration_sec=dur_sec, subtitles=tracks)
        elif tracks:
            _add_video(tracks[0]["url"], provider="html5", title=vtitle, duration_sec=dur_sec, subtitles=tracks)

    # 2. Embedded video <iframe> (YouTube, Vimeo, Codeforces, Rutube, VK, etc.)
    for iframe in root.find_all("iframe"):
        src = str(iframe.get("src") or iframe.get("data-src") or "").strip()
        if not src:
            continue
        low = src.lower()
        if any(
            host in low
            for host in (
                "youtube.com",
                "youtu.be",
                "youtube-nocookie.com",
                "vimeo.com",
                "rutube.ru",
                "vk.com/video",
                "video",
                "player",
                "embed",
            )
        ):
            _add_video(src, title=str(iframe.get("title") or ""))

    # 3. Data attributes on video containers (e.g. data-video-url / data-hls-url)
    for div in root.find_all(attrs={"data-video-url": True}):
        vurl = str(div.get("data-video-url") or "").strip()
        if vurl:
            _add_video(vurl, title=str(div.get("data-video-title") or ""))

    # 4. Inline scripts inside step container referencing direct .mp4/.m3u8/.vtt/.srt URLs
    script_subtitles: list[dict[str, str]] = []
    for script in root.find_all("script"):
        stype = str(script.get("type") or "").lower()
        if stype.startswith("math/tex"):
            continue
        body = script.string or script.get_text("") or ""
        if not body:
            continue
        for m in re.finditer(r'["\']((?:https?:)?//[^"\'\s<>]+\.(?:vtt|srt)(?:\?[^"\'\s<>]*)?)["\']', body, re.IGNORECASE):
            surl = normalize_cf_url(m.group(1), base_url, keep_locale=True)
            script_subtitles.append(
                {
                    "url": surl,
                    "lang": "",
                    "label": "",
                    "format": "srt" if ".srt" in surl.lower() else "vtt",
                }
            )
        for m in re.finditer(r'["\']((?:https?:)?//[^"\'\s<>]+\.(?:mp4|m3u8|webm)(?:\?[^"\'\s<>]*)?)["\']', body, re.IGNORECASE):
            _add_video(m.group(1), subtitles=script_subtitles)
        for m in re.finditer(
            r'["\'](https?://(?:www\.)?(?:youtube\.com/embed/|youtu\.be/|player\.vimeo\.com/video/)[^"\'\s<>]+)["\']',
            body,
            re.IGNORECASE,
        ):
            _add_video(m.group(1), subtitles=script_subtitles)

    if script_subtitles and videos:
        existing = {s["url"] for s in videos[0].subtitles}
        for sub in script_subtitles:
            if sub["url"] not in existing:
                videos[0].subtitles.append(sub)

    # 5. Slides / PDF / Presentation links (including Codeforces EDU `._EduFiles_file a`)
    slides: list[SlideRef] = []
    seen_slide_urls: set[str] = set()
    for link in root.find_all("a", href=True):
        href = str(link.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        full_url = normalize_cf_url(href, base_url, keep_locale=True)
        path_lower = urlparse(full_url).path.lower()
        link_text = _clean_single_line(link.get_text(" "), 160)
        text_lower = link_text.lower()
        in_edu_files = link.find_parent(class_=re.compile(r"_EduFiles_file")) is not None

        ext = ""
        for cand_ext in _SLIDE_EXTS:
            if path_lower.endswith(cand_ext) or text_lower.endswith(cand_ext):
                ext = cand_ext
                break

        is_slide_link = in_edu_files or bool(ext) or (
            bool(_SLIDE_KEYWORDS_RE.search(link_text))
            and (
                "slides" in path_lower
                or "pdf" in path_lower
                or "presentation" in path_lower
                or "file" in path_lower
                or "drive.google" in full_url.lower()
                or "docs.google.com/presentation" in full_url.lower()
            )
        )
        if not is_slide_link or full_url in seen_slide_urls:
            continue
        seen_slide_urls.add(full_url)
        slides.append(
            SlideRef(
                url=full_url,
                title=link_text or "Презентация",
                file_type=ext.lstrip(".") if ext else "pdf",
            )
        )

    return videos, slides


# ---------------------------------------------------------------------------
# Phase D: Semantic XHTML Serializer
# ---------------------------------------------------------------------------


def _xml_escape(text: str) -> str:
    """XML-escape text content cleanly (&, <, >)."""
    return html.escape(text or "", quote=False)


def _xml_attr(text: str) -> str:
    """XML-escape an attribute value cleanly (&, <, >, ")."""
    return html.escape(text or "", quote=True)


def _is_ui_icon_image(url: str, img_tag: Tag) -> bool:
    raw_classes = set(str(c).lower() for c in (img_tag.get("class") or []))
    # Codeforces Polygon/TeX diagrams (`img.tex-graphics`) are ALWAYS genuine content images
    if "tex-graphics" in raw_classes:
        return False
    low = (url or "").lower()
    if not low or low.startswith("data:image/gif;base64,r0lgodlhaqab"):
        return True
    if any(sub in low for sub in _UI_IMAGE_SUBSTRINGS):
        return True
    classes = " ".join(raw_classes)
    if any(tok in classes for tok in ("avatar", "userpic", "icon", "emoji", "flag", "rating")):
        return True
    # Filter explicit 1x1 / tiny tracking pixels
    w_raw = str(img_tag.get("width") or "").rstrip("px").strip()
    h_raw = str(img_tag.get("height") or "").rstrip("px").strip()
    if w_raw.isdigit() and h_raw.isdigit():
        if int(w_raw) <= 16 and int(h_raw) <= 16:
            return True
    return False


def _detect_code_language(pre_tag: Tag, code_tag: Tag | None) -> str:
    classes: list[str] = []
    for tag in (pre_tag, code_tag):
        if tag is not None:
            classes.extend(str(c) for c in (tag.get("class") or []))
    joined = " ".join(classes).lower()
    for pattern, lang in (
        (r"\b(?:lang-|language-)?(?:cpp|c\+\+|cxx)\b", "cpp"),
        (r"\b(?:lang-|language-)?(?:python|py)\b", "python"),
        (r"\b(?:lang-|language-)?java\b", "java"),
        (r"\b(?:lang-|language-)?(?:c)\b", "c"),
        (r"\b(?:lang-|language-)?(?:bash|sh|shell)\b", "bash"),
        (r"\b(?:lang-|language-)?(?:pascal|pas)\b", "pascal"),
        (r"\b(?:lang-|language-)?(?:rust|rs)\b", "rust"),
        (r"\b(?:lang-|language-)?(?:go|golang)\b", "go"),
    ):
        if re.search(pattern, joined):
            return lang
    return ""


def _extract_pre_code_text(pre_tag: Tag) -> str:
    """Extract verbatim code from <pre>, preserving lines inside Google Prettify <ol class='linenums'>."""
    # Handle Google Code Prettify <ol class="linenums"><li>...</li></ol>
    list_el = pre_tag.find(["ol", "ul"])
    if list_el is not None:
        items = list_el.find_all("li", recursive=False)
        if items:
            lines = []
            for li in items:
                line_txt = li.get_text("").replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
                lines.append(line_txt.rstrip("\n"))
            return "\n".join(lines).strip("\n")

    # Work on a cloned-like traversal replacing <br> with \n
    parts: list[str] = []

    def _collect(node: Tag | NavigableString) -> None:
        if isinstance(node, NavigableString):
            parts.append(str(node))
            return
        if not isinstance(node, Tag):
            return
        if node.name.lower() == "br":
            parts.append("\n")
            return
        for child in node.children:
            _collect(child)

    _collect(pre_tag)
    raw = "".join(parts).replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    # Strip completely blank leading/trailing lines while preserving indentation on first line!
    lines = raw.split("\n")
    while lines and lines[0].strip() == "":
        lines.pop(0)
    while lines and lines[-1].strip() == "":
        lines.pop()
    return "\n".join(lines)


class _StepSerializer:
    """Recursive DOM-to-clean-XHTML serializer for a Codeforces EDU theory step."""

    def __init__(
        self,
        *,
        step_title: str,
        base_url: str,
        math_store: dict[str, tuple[str, str]],
        image_map: dict[str, str],
        language_hint: str = "ru",
    ) -> None:
        self.step_title_norm = _clean_single_line(step_title).lower()
        self.base_url = base_url
        self.math_store = math_store
        self.image_map = image_map
        self.language_hint = language_hint

        self.images: list[ImageRef] = []
        self._images_by_url: dict[str, ImageRef] = {}
        self.inline_formula_count = 0
        self.display_formula_count = 0
        self.code_block_count = 0
        self.spoiler_count = 0
        self.table_count = 0
        self._seen_tokens: set[str] = set()

    def _restore_tokens_in_text(self, text: str) -> str:
        """XML-escape text and restore inline math tokens cleanly."""
        escaped = _xml_escape(text)

        def _repl(m: re.Match[str]) -> str:
            token = m.group(0)
            entry = self.math_store.get(token)
            if not entry:
                return ""
            kind, latex = entry
            if token not in self._seen_tokens:
                self._seen_tokens.add(token)
                if kind == "D":
                    self.display_formula_count += 1
                else:
                    self.inline_formula_count += 1
            safe_latex = _xml_escape(latex)
            if kind == "D":
                return f"$${safe_latex}$$"
            return f"$$${safe_latex}$$$"

        return _MATH_TOKEN_RE.sub(_repl, escaped)

    def _register_image(self, img_tag: Tag, caption: str = "") -> ImageRef | None:
        raw_src = str(
            img_tag.get("src") or img_tag.get("data-src") or img_tag.get("data-original") or ""
        ).strip()
        if not raw_src:
            return None
        full_url = normalize_cf_url(raw_src, self.base_url, keep_locale=True)
        if _is_ui_icon_image(full_url, img_tag):
            return None

        alt = _clean_single_line(str(img_tag.get("alt") or img_tag.get("title") or ""), 200)
        cap = _clean_single_line(caption, 300)
        w_raw = str(img_tag.get("width") or "").rstrip("px").strip()
        h_raw = str(img_tag.get("height") or "").rstrip("px").strip()
        width = int(w_raw) if w_raw.isdigit() else None
        height = int(h_raw) if h_raw.isdigit() else None

        local_path = self.image_map.get(full_url) or self.image_map.get(raw_src) or ""
        digest = hashlib.sha256(full_url.encode("utf-8")).hexdigest()[:12]
        img_id = f"img_{digest}"

        if full_url in self._images_by_url:
            existing = self._images_by_url[full_url]
            if cap and not existing.caption:
                existing.caption = cap
            if alt and not existing.alt:
                existing.alt = alt
            return existing

        ref = ImageRef(
            id=img_id,
            original_url=full_url,
            local_path=local_path,
            alt=alt,
            caption=cap,
            width=width,
            height=height,
        )
        self._images_by_url[full_url] = ref
        self.images.append(ref)
        return ref

    def _render_img_tag(self, ref: ImageRef) -> str:
        src = ref.local_path or ref.original_url
        return f'<img src="{_xml_attr(src)}" alt="{_xml_attr(ref.alt)}" />'

    def _render_tex_span_inner(self, node: Tag) -> str:
        """Preserve `.tex-span` inner markup (`<i>`, `<sup>`, `<sub>`, `<b>`) cleanly."""
        parts: list[str] = []
        for child in node.children:
            if isinstance(child, NavigableString):
                parts.append(self._restore_tokens_in_text(str(child)))
            elif isinstance(child, Tag):
                cname = child.name.lower()
                inner = self._render_tex_span_inner(child)
                if cname in ("i", "em"):
                    parts.append(f"<i>{inner}</i>")
                elif cname in ("b", "strong"):
                    parts.append(f"<b>{inner}</b>")
                elif cname in ("sup", "sub"):
                    parts.append(f"<{cname}>{inner}</{cname}>")
                elif cname == "span":
                    parts.append(inner)
                else:
                    parts.append(inner)
        return "".join(parts)

    def _render_inline(self, node: Tag | NavigableString) -> str:
        """Serialize inline content cleanly."""
        if isinstance(node, NavigableString):
            return self._restore_tokens_in_text(str(node))
        if not isinstance(node, Tag):
            return ""
        name = node.name.lower()
        classes = set(node.get("class") or [])

        if name in ("script", "style", "noscript", "button", "input", "form", "svg", "iframe", "video", "audio"):
            return ""

        if classes & {"tex-span", "tex-formula", "math-tex"}:
            inner = self._render_tex_span_inner(node).strip()
            if not inner:
                return ""
            self.inline_formula_count += 1
            return f'<span class="tex-span">{inner}</span>'

        # Codeforces Polygon / TeX formatting spans (`.tex-font-style-*`, `.tex-font-size-*`)
        if "tex-font-style-tt" in classes:
            raw_code = node.get_text("")
            return f"<code>{_xml_escape(raw_code)}</code>" if raw_code else ""
        if "tex-font-style-bf" in classes:
            inner = self._render_inline_children(node)
            return f"<strong>{inner}</strong>" if inner.strip() else ""
        if classes & {"tex-font-style-it", "tex-font-style-sl"}:
            inner = self._render_inline_children(node)
            return f"<em>{inner}</em>" if inner.strip() else ""
        if "tex-font-style-underline" in classes:
            inner = self._render_inline_children(node)
            return f"<u>{inner}</u>" if inner.strip() else ""
        if classes & {"tex-font-style-striked", "tex-font-style-sout"}:
            inner = self._render_inline_children(node)
            return f"<s>{inner}</s>" if inner.strip() else ""
        if "tex-font-style-sc" in classes:
            inner = self._render_inline_children(node)
            return f'<span class="small-caps">{inner}</span>' if inner.strip() else ""
        if classes & {
            "tex-font-size-large",
            "tex-font-size-Large",
            "tex-font-size-LARGE",
            "tex-font-size-huge",
            "tex-font-size-Huge",
        }:
            inner = self._render_inline_children(node)
            return f"<strong>{inner}</strong>" if inner.strip() else ""
        if classes & _TEX_SECTION_CLASSES:
            inner = self._render_inline_children(node)
            return f"<strong>{inner}</strong>" if inner.strip() else ""

        if name == "br":
            return "<br />"

        if name in ("code", "tt", "kbd", "samp"):
            raw_code = node.get_text("")
            if not raw_code:
                return ""
            return f"<code>{_xml_escape(raw_code)}</code>"

        if name == "img":
            ref = self._register_image(node)
            return self._render_img_tag(ref) if ref else ""

        if name in ("strong", "b"):
            inner = self._render_inline_children(node)
            return f"<strong>{inner}</strong>" if inner.strip() else ""

        if name in ("em", "i", "cite", "var"):
            inner = self._render_inline_children(node)
            return f"<em>{inner}</em>" if inner.strip() else ""

        if name == "u":
            inner = self._render_inline_children(node)
            return f"<u>{inner}</u>" if inner.strip() else ""

        if name in ("s", "del", "strike"):
            inner = self._render_inline_children(node)
            return f"<s>{inner}</s>" if inner.strip() else ""

        if name in ("sup", "sub"):
            inner = self._render_inline_children(node)
            return f"<{name}>{inner}</{name}>" if inner.strip() else ""

        if name == "a":
            href = str(node.get("href") or "").strip()
            inner = self._render_inline_children(node)
            # Strip practice/nav link text if it was an explicit practice button
            if href and is_excluded_url(href) and is_excluded_tab_title(node.get_text(" ")):
                return ""
            # Unwrap links to avoid dead external anchors / CrossPoint anchor bloat
            return inner

        return self._render_inline_children(node)

    def _render_inline_children(self, tag: Tag) -> str:
        return "".join(self._render_inline(child) for child in tag.children)

    def _split_display_math_paragraph(self, rendered_inline: str) -> list[str]:
        """Split a paragraph containing display math `$$...$$` into valid sibling blocks."""
        # Display math is encoded as `$$...$$` (not `$$$...$$$`)
        pattern = re.compile(r"(?<!\$)\$\$(?!\$)(.+?)(?<!\$)\$\$(?!\$)", re.DOTALL)
        if not pattern.search(rendered_inline):
            cleaned = rendered_inline.strip()
            return [f"<p>{cleaned}</p>"] if cleaned else []

        blocks: list[str] = []
        pos = 0
        for m in pattern.finditer(rendered_inline):
            before = rendered_inline[pos : m.start()].strip()
            if before:
                blocks.append(f"<p>{before}</p>")
            blocks.append(f"<p>$${m.group(1)}$$</p>")
            pos = m.end()
        after = rendered_inline[pos:].strip()
        if after:
            blocks.append(f"<p>{after}</p>")
        return blocks

    def _render_spoiler(self, tag: Tag) -> list[str]:
        """Convert Codeforces `.spoiler` or `<details>` into an expanded `<div class="callout spoiler">`."""
        title_el = (
            tag.select_one(":scope > .spoiler-title, :scope > summary, :scope > .edu-spoiler-title")
            or tag.find(class_="spoiler-title")
            or tag.find("summary")
        )
        title_txt = _clean_single_line(title_el.get_text(" "), 180) if title_el is not None else ""
        if not title_txt:
            title_txt = "Details" if self.language_hint == "en" else "Подробности"

        content_el = tag.select_one(":scope > .spoiler-content, :scope > .edu-spoiler-content")
        body_blocks: list[str] = []
        if content_el is not None:
            body_blocks = self._render_children_as_blocks(content_el)
        else:
            for child in tag.children:
                if child is title_el:
                    continue
                body_blocks.extend(self._render_node_as_blocks(child))

        if not body_blocks:
            return []
        self.spoiler_count += 1
        inner = "\n".join(body_blocks)
        return [f'<div class="callout spoiler">\n<h4>{_xml_escape(title_txt)}</h4>\n{inner}\n</div>']

    def _render_table(self, table_tag: Tag) -> list[str]:
        """Serialize a clean semantic XHTML table."""
        rows_out: list[str] = []

        def _render_row(tr: Tag) -> str:
            cells_out: list[str] = []
            for cell in tr.find_all(["th", "td"], recursive=False):
                cname = cell.name.lower()
                attrs = ""
                for attr in ("colspan", "rowspan"):
                    val = str(cell.get(attr) or "").strip()
                    if val.isdigit() and int(val) > 1:
                        attrs += f' {attr}="{val}"'
                # Check if cell has block children vs inline
                inner = self._render_inline_children(cell).strip()
                cells_out.append(f"<{cname}{attrs}>{inner}</{cname}>")
            return "<tr>" + "".join(cells_out) + "</tr>" if cells_out else ""

        thead = table_tag.find("thead", recursive=False)
        tbody = table_tag.find("tbody", recursive=False)

        if thead is not None:
            hrows = [r for tr in thead.find_all("tr", recursive=False) if (r := _render_row(tr))]
            if hrows:
                rows_out.append("<thead>\n" + "\n".join(hrows) + "\n</thead>")

        body_rows: list[str] = []
        if tbody is not None:
            body_rows = [r for tr in tbody.find_all("tr", recursive=False) if (r := _render_row(tr))]
        else:
            for tr in table_tag.find_all("tr", recursive=False):
                r = _render_row(tr)
                if r:
                    body_rows.append(r)

        if body_rows:
            rows_out.append("<tbody>\n" + "\n".join(body_rows) + "\n</tbody>")

        if not rows_out:
            return []
        self.table_count += 1
        return ["<table>\n" + "\n".join(rows_out) + "\n</table>"]

    def _render_list(self, list_tag: Tag) -> list[str]:
        lname = list_tag.name.lower()
        items_out: list[str] = []
        for li in list_tag.find_all("li", recursive=False):
            # Preserve nested lists or block children inside <li>
            has_block = any(
                isinstance(ch, Tag) and ch.name.lower() in ("ul", "ol", "pre", "blockquote", "div", "table", "p")
                for ch in li.children
            )
            if has_block:
                parts: list[str] = []
                inline_buf: list[str] = []

                def _flush_inline() -> None:
                    nonlocal inline_buf
                    txt = "".join(inline_buf).strip()
                    if txt:
                        parts.append(txt)
                    inline_buf = []

                for ch in li.children:
                    if isinstance(ch, Tag) and ch.name.lower() in ("ul", "ol", "pre", "blockquote", "div", "table", "p"):
                        _flush_inline()
                        parts.extend(self._render_node_as_blocks(ch))
                    else:
                        inline_buf.append(self._render_inline(ch))
                _flush_inline()
                if parts:
                    items_out.append("<li>" + "\n".join(parts) + "</li>")
            else:
                inner = self._render_inline_children(li).strip()
                if inner:
                    items_out.append(f"<li>{inner}</li>")
        if not items_out:
            return []
        return [f"<{lname}>\n" + "\n".join(items_out) + f"\n</{lname}>"]

    def _render_figure(self, fig_tag: Tag) -> list[str]:
        img_tag = fig_tag.find("img")
        if img_tag is None:
            return self._render_children_as_blocks(fig_tag)
        cap_el = fig_tag.find("figcaption")
        caption = _clean_single_line(cap_el.get_text(" "), 300) if cap_el is not None else ""
        ref = self._register_image(img_tag, caption=caption)
        if ref is None:
            return []
        img_html = self._render_img_tag(ref)
        if ref.caption:
            return [f"<figure>\n{img_html}\n<figcaption>{_xml_escape(ref.caption)}</figcaption>\n</figure>"]
        return [f"<figure>\n{img_html}\n</figure>"]

    def _render_node_as_blocks(self, node: Tag | NavigableString) -> list[str]:
        if isinstance(node, NavigableString):
            txt = self._restore_tokens_in_text(str(node)).strip()
            if not txt:
                return []
            return self._split_display_math_paragraph(txt)

        if not isinstance(node, Tag):
            return []

        name = node.name.lower()
        classes = set(node.get("class") or [])

        if name in ("script", "style", "noscript", "button", "input", "form", "svg", "iframe", "video", "audio", "nav", "aside", "footer"):
            return []

        # Codeforces EDU text study frame: title -> <h2>, content -> blocks
        if "_EduResourceTextStudyFrame_text" in classes:
            frame_blocks: list[str] = []
            title_el = node.select_one(":scope > ._EduResourceTextStudyFrame_title") or node.find(
                class_="_EduResourceTextStudyFrame_title"
            )
            if title_el is not None:
                ftitle = self._render_inline_children(title_el).strip()
                if ftitle:
                    frame_blocks.append(f"<h2>{ftitle}</h2>")
            content_el = node.select_one(":scope > ._EduResourceTextStudyFrame_content") or node.find(
                class_="_EduResourceTextStudyFrame_content"
            )
            if content_el is not None:
                frame_blocks.extend(self._render_children_as_blocks(content_el))
            else:
                for ch in node.children:
                    if ch is title_el:
                        continue
                    frame_blocks.extend(self._render_node_as_blocks(ch))
            return frame_blocks

        if "_EduResourceTextStudyFrame_title" in classes:
            ftitle = self._render_inline_children(node).strip()
            return [f"<h2>{ftitle}</h2>"] if ftitle else []

        # Codeforces Polygon/TeX section headings at block level
        if "tex-font-style-section" in classes:
            heading_html = self._render_inline_children(node).strip()
            return [f"<h3>{heading_html}</h3>"] if heading_html else []
        if classes & {"tex-font-style-subsection", "tex-font-style-subsubsection"}:
            heading_html = self._render_inline_children(node).strip()
            return [f"<h4>{heading_html}</h4>"] if heading_html else []

        # Spoilers & HTML5 details -> expanded callout
        if name == "details" or (classes & {"spoiler", "edu-spoiler"}):
            return self._render_spoiler(node)

        # Callout / theorem / definition / note boxes
        if name == "div" and (classes & {"callout", "note", "theorem", "definition", "lemma", "proof", "warning", "hint", "tip", "edu-note"}):
            inner_blocks = self._render_children_as_blocks(node)
            if not inner_blocks:
                return []
            return ['<div class="callout">\n' + "\n".join(inner_blocks) + "\n</div>"]

        # Headings
        if name in ("h1", "h2", "h3", "h4", "h5", "h6"):
            heading_html = self._render_inline_children(node).strip()
            heading_plain = _clean_single_line(node.get_text(" "), 200).lower()
            if not heading_html:
                return []
            if name == "h1" and heading_plain == self.step_title_norm:
                return []
            out_tag = "h2" if name in ("h1", "h2") else ("h3" if name == "h3" else "h4")
            return [f"<{out_tag}>{heading_html}</{out_tag}>"]

        # Code blocks (<pre>)
        if name == "pre":
            code_child = node.find("code")
            code_text = _extract_pre_code_text(node)
            if not code_text:
                return []
            lang = _detect_code_language(node, code_child)
            self.code_block_count += 1
            cls = f' class="language-{lang}"' if lang else ""
            return [f"<pre><code{cls}>{_xml_escape(code_text)}</code></pre>"]

        # Lists
        if name in ("ul", "ol"):
            return self._render_list(node)

        # Tables
        if name == "table":
            return self._render_table(node)

        # Figures
        if name == "figure":
            return self._render_figure(node)

        # Blockquotes
        if name == "blockquote":
            inner_blocks = self._render_children_as_blocks(node)
            if not inner_blocks:
                return []
            return ["<blockquote>\n" + "\n".join(inner_blocks) + "\n</blockquote>"]

        # Horizontal rule
        if name == "hr":
            return ["<hr />"]

        # Standalone image
        if name == "img":
            ref = self._register_image(node)
            if ref is None:
                return []
            return [f"<figure>\n{self._render_img_tag(ref)}\n</figure>"]

        # Paragraphs (and <center> containing image + optional caption)
        if name in ("p", "center"):
            # Unwrap `<p><span class="tex-font-style-section|subsection">...</span></p>` cleanly into <h3>/<h4>
            if any(
                isinstance(ch, Tag) and bool(set(ch.get("class") or []) & _TEX_SECTION_CLASSES)
                for ch in node.children
            ):
                return self._render_children_as_blocks(node)
            # Check if <center> or <p> wraps a single standalone image (+ optional caption text)
            imgs = node.find_all("img")
            if len(imgs) == 1 and not node.find(["pre", "table", "ul", "ol"]):
                plain_txt = _clean_single_line(node.get_text(" "), 300)
                if not plain_txt or (name == "center" and len(plain_txt) <= 180):
                    ref = self._register_image(imgs[0], caption=plain_txt if name == "center" else "")
                    if ref is not None:
                        img_html = self._render_img_tag(ref)
                        if ref.caption:
                            return [f"<figure>\n{img_html}\n<figcaption>{_xml_escape(ref.caption)}</figcaption>\n</figure>"]
                        return [f"<figure>\n{img_html}\n</figure>"]
                    if not plain_txt:
                        return []
            # If <p> mistakenly nests block elements (common in messy HTML), delegate to block walker
            if any(
                isinstance(ch, Tag) and ch.name.lower() in ("div", "pre", "table", "ul", "ol", "blockquote", "figure")
                for ch in node.children
            ):
                return self._render_children_as_blocks(node)
            rendered = self._render_inline_children(node).strip()
            if not rendered:
                return []
            return self._split_display_math_paragraph(rendered)

        # Generic containers (div, section, article, main, span at block level)
        if name in ("div", "section", "article", "main", "header"):
            return self._render_children_as_blocks(node)

        # Inline element appearing directly at block level
        rendered = self._render_inline(node).strip()
        if not rendered:
            return []
        return self._split_display_math_paragraph(rendered)

    def _render_children_as_blocks(self, parent: Tag) -> list[str]:
        blocks: list[str] = []
        inline_buf: list[str] = []

        block_tags = {
            "p", "div", "section", "article", "main", "header", "center",
            "h1", "h2", "h3", "h4", "h5", "h6",
            "ul", "ol", "pre", "table", "blockquote", "figure", "details", "hr",
        }

        def _flush_inline() -> None:
            nonlocal inline_buf
            joined = "".join(inline_buf).strip()
            if joined:
                blocks.extend(self._split_display_math_paragraph(joined))
            inline_buf = []

        for child in parent.children:
            child_classes = set(child.get("class") or []) if isinstance(child, Tag) else set()
            if isinstance(child, Tag) and (
                child.name.lower() in block_tags
                or bool(
                    child_classes
                    & (
                        {"spoiler", "edu-spoiler", "_EduResourceTextStudyFrame_text", "_EduResourceTextStudyFrame_title"}
                        | _TEX_SECTION_CLASSES
                    )
                )
            ):
                _flush_inline()
                blocks.extend(self._render_node_as_blocks(child))
            else:
                inline_buf.append(self._render_inline(child))

        _flush_inline()
        return blocks

    def serialize_roots(self, roots: list[Tag]) -> str:
        blocks: list[str] = []
        for root in roots:
            root_classes = set(root.get("class") or [])
            if "_EduResourceTextStudyFrame_text" in root_classes:
                blocks.extend(self._render_node_as_blocks(root))
            else:
                blocks.extend(self._render_children_as_blocks(root))
        return "\n".join(b for b in blocks if b.strip())


# ---------------------------------------------------------------------------
# Public Step Parser
# ---------------------------------------------------------------------------


def _extract_breadcrumbs(soup: BeautifulSoup) -> list[str]:
    crumbs: list[str] = []
    for sel in (".eduBreadcrumb", ".edu-breadcrumb", ".breadcrumb", "ol.breadcrumb"):
        bc = soup.select_one(sel)
        if bc is None:
            continue
        raw_txt = _clean_single_line(bc.get_text(" "), 360)
        if any(sep in raw_txt for sep in ("»", "›", "→")):
            for piece in re.split(r"[»›→]+", raw_txt):
                txt = _clean_single_line(piece, 140)
                if txt and txt not in ("/", ">", "EDU") and (not crumbs or crumbs[-1] != txt):
                    crumbs.append(txt)
            if crumbs:
                break
        for item in bc.find_all(["a", "span", "li"]):
            txt = _clean_single_line(item.get_text(" "), 140)
            if txt and txt not in ("/", ">", "»", "→", "EDU") and (not crumbs or crumbs[-1] != txt):
                crumbs.append(txt)
        if crumbs:
            break
    return crumbs


def _select_theory_containers(page: Tag) -> list[Tag]:
    """Select the primary theory content root(s) without duplicating nested containers."""
    # Priority 1: Live Codeforces EDU multi-frame theory blocks (`._EduResourceTextStudyFrame_text`)
    edu_frames = page.select("._EduResourceTextStudyFrame_text")
    if edu_frames:
        return [el for el in edu_frames if not any(p in edu_frames for p in el.parents)]

    for sel in (".edu-theory", ".eduTheory", ".edu-step-content", ".eduStepContent", ".edu-lesson-step-content"):
        found = page.select(sel)
        if found:
            # Keep only outermost matches
            return [el for el in found if not any(p in found for p in el.parents)]

    ttyp = page.select(".ttypography")
    if ttyp:
        outer = [el for el in ttyp if not any(p in ttyp for p in el.parents)]
        if outer:
            return outer

    for sel in ("article", "main"):
        el = page.select_one(sel)
        if el is not None:
            return [el]

    return [page]


def _extract_plain_text_and_summary(body_html: str) -> tuple[str, int, str]:
    """Extract clean plain text, word count, and concise 1-2 sentence summary from body_html."""
    if not body_html:
        return "", 0, ""
    soup = BeautifulSoup(body_html, _BS4_PARSER)
    plain = _MULTI_WS_RE.sub(" ", soup.get_text(" ")).strip()
    words = len(_WORD_RE.findall(plain))
    # Build summary from first narrative paragraph (skip code blocks & placeholder boilerplate)
    summary = ""
    for p in soup.find_all("p"):
        if p.find_parent("pre"):
            continue
        txt = _MULTI_WS_RE.sub(" ", p.get_text(" ")).strip()
        if len(txt) >= 20:
            summary = txt[:220].rstrip() + ("…" if len(txt) > 220 else "")
            break
    if not summary and plain:
        summary = plain[:220].rstrip() + ("…" if len(plain) > 220 else "")
    return plain, words, summary


def parse_step_page(
    html_text: str,
    *,
    url: str = "",
    course_id: str = "",
    course_title: str = "",
    topic_id: str = "",
    topic_title: str = "",
    lesson_id: str = "",
    lesson_title: str = "",
    step_number: int = 1,
    title_hint: str = "",
    base_url: str = "https://codeforces.com",
    image_map: dict[str, str] | None = None,
    subtitles_content: str | dict[str, Any] | list[Any] | None = None,
    subtitles_format: str = "auto",
    order: int | None = None,
) -> StepDocument:
    """Parse a single Codeforces EDU theory step HTML page into a clean StepDocument."""
    canonical_url = normalize_cf_url(url, base_url) if url else ""
    url_ids = extract_codeforces_ids_from_url(canonical_url)

    cid = str(course_id or url_ids.get("course_id") or "0")
    lnum = url_ids.get("lesson_num") or "1"
    pnum = url_ids.get("part_num")
    snum = url_ids.get("step_num")

    if step_number <= 0:
        step_number = int(snum or pnum or 1)

    # Phase A: protect raw LaTeX before BS4 parses HTML
    protected_html, math_store = _protect_raw_latex_in_html(html_text or "")
    soup = BeautifulSoup(protected_html, _BS4_PARSER)

    # Extract page <title> and breadcrumbs before stripping chrome
    doc_title = ""
    if soup.title is not None:
        doc_title = _CF_TITLE_SUFFIX_RE.sub("", _clean_single_line(soup.title.get_text(" "), 180)).strip()
    crumbs = _extract_breadcrumbs(soup)

    # Phase B: recover MathJax/KaTeX DOM math, scope to #pageContent, extract videos & slides
    _recover_dom_math(soup, math_store)
    page = soup.select_one("#pageContent") or soup.select_one("main") or soup.body or soup
    _strip_page_chrome(page)
    videos, slides = _extract_videos_and_slides(page, base_url=canonical_url or base_url)

    # Remove video players & file-attachment containers after extracting structured metadata
    for sel in (".video-js", "._EduFiles_files", "._EduFiles_file"):
        for tag in list(page.select(sel)):
            tag.decompose()
    for tag in list(page.find_all(["script", "style", "noscript", "iframe", "video", "audio"])):
        tag.decompose()

    # Phase C: determine clean titles & hierarchy
    canonical_course = CANONICAL_COURSE_TITLES.get(cid, "")
    canonical_topic = CANONICAL_LESSON_TITLES.get((cid, lnum), "")
    final_course_title = course_title or (crumbs[0] if len(crumbs) >= 1 else (canonical_course or f"Курс #{cid}"))
    final_topic_title = topic_title or (crumbs[1] if len(crumbs) >= 2 else (lesson_title or canonical_topic or f"Тема {lnum}"))
    final_lesson_title = lesson_title or (
        crumbs[1] if len(crumbs) >= 2 and (len(crumbs) < 3 or re.match(r"^(?:шаг|step)\s+\d+$", crumbs[2].lower())) else (crumbs[2] if len(crumbs) >= 3 else final_topic_title)
    )

    def _is_generic_step_title(txt: str) -> bool:
        low = _clean_single_line(txt).lower()
        if not low:
            return True
        if low in _GENERIC_STEP_LABELS:
            return True
        if re.match(r"^(?:шаг|step)\s+\d+$", low):
            return True
        return False

    def _is_bogus_code_heading(txt: str) -> bool:
        low = _clean_single_line(txt).lower()
        return low.startswith(("include <", "#include", "using namespace", "int main"))

    dom_step_title = ""
    for sel in (
        ".edu-step-title",
        ".eduStepTitle",
        "._EduResourceTextStudyFrame_title",
        ".edu-theory h1",
        ".ttypography h1",
        "h1",
    ):
        el = page.select_one(sel)
        if el is not None:
            cand = _clean_single_line(el.get_text(" "), 180)
            if cand and not is_excluded_tab_title(cand) and not _is_bogus_code_heading(cand):
                if not _is_generic_step_title(cand):
                    dom_step_title = cand
                    break

    clean_hint = _clean_single_line(title_hint, 180)
    if _is_generic_step_title(clean_hint):
        clean_hint = ""

    clean_doc_title = "" if (_is_generic_step_title(doc_title) or doc_title == final_course_title) else doc_title

    if dom_step_title:
        final_title = dom_step_title
    elif clean_hint:
        final_title = clean_hint
    elif clean_doc_title:
        final_title = clean_doc_title
    else:
        lang_tmp = video_notes.detect_language(" ".join((final_topic_title, final_course_title)))
        if final_topic_title and not re.match(r"^тема\s+\d+$", final_topic_title.lower()):
            final_title = (
                f"{final_topic_title} — Step {step_number}"
                if lang_tmp == "en"
                else f"{final_topic_title}. Шаг {step_number}"
            )
        else:
            final_title = f"Step {step_number}" if lang_tmp == "en" else f"Шаг {step_number}"

    # Deterministic safe IDs
    if snum is not None and pnum is not None:
        step_id = f"c{cid}-l{lnum}-p{pnum}-s{snum}"
    elif pnum is not None:
        step_id = f"c{cid}-l{lnum}-s{pnum}"
    else:
        step_id = f"c{cid}-l{lnum}-s{step_number}"

    final_topic_id = topic_id or f"c{cid}-t{lnum}"
    final_lesson_id = lesson_id or (f"c{cid}-l{lnum}-{pnum}" if (snum is not None and pnum is not None) else f"c{cid}-l{lnum}")

    # Phase D: serialize clean semantic XHTML
    lang_hint = video_notes.detect_language(" ".join((final_course_title, final_topic_title, final_title)))
    roots = _select_theory_containers(page)
    serializer = _StepSerializer(
        step_title=final_title,
        base_url=canonical_url or base_url,
        math_store=math_store,
        image_map=image_map or {},
        language_hint=lang_hint,
    )
    body_html = serializer.serialize_roots(roots)

    written_plain, written_words, summary = _extract_plain_text_and_summary(body_html)
    has_written_theory = (
        written_words >= 8
        or serializer.inline_formula_count > 0
        or serializer.display_formula_count > 0
        or serializer.code_block_count > 0
        or serializer.table_count > 0
        or len(serializer.images) > 0
    )

    language = video_notes.detect_language(written_plain or " ".join((final_title, final_topic_title, final_course_title)))
    slide_dicts = [s.to_dict() for s in slides]
    video_dicts = [v.to_dict() for v in videos]

    # Phase E: integrate video subtitles/transcript or clean video-only placeholder
    content_kind = "written_theory"
    if subtitles_content:
        primary_video_url = videos[0].url if videos else ""
        tr = video_notes.build_video_notes_html(
            subtitles_content,
            fmt=subtitles_format,
            title=final_title,
            video_url=primary_video_url,
            slides=slide_dicts if not has_written_theory else None,
            language=language,
        )
        if tr.html:
            if has_written_theory:
                body_html = f"{body_html}\n{tr.html}" if body_html else tr.html
                content_kind = "written_and_video"
            else:
                body_html = f"{body_html}\n{tr.html}" if body_html else tr.html
                content_kind = "video_transcript"
            if tr.language:
                language = tr.language
    elif not has_written_theory and (videos or slides):
        ph_html, _ = video_notes.build_video_placeholder_html(
            title=final_title,
            source_url=canonical_url,
            topic_title=final_topic_title,
            lesson_title=final_lesson_title,
            videos=video_dicts,
            slides=slide_dicts,
            language=language,
        )
        body_html = ph_html
        content_kind = "video_only"
    elif has_written_theory and videos:
        content_kind = "written_and_video"
        # Append slides reference note if downloadable slides are attached outside main prose
        if slides and all(s.url not in body_html for s in slides):
            is_en = language == "en"
            heading = "Lecture Slides & Materials" if is_en else "Материалы к лекции"
            items = "".join(
                f"<li>{_xml_escape(s.title)} (<code>{_xml_escape(s.url)}</code>)</li>"
                for s in slides
            )
            body_html += f'\n<div class="callout">\n<h4>{heading}</h4>\n<ul>{items}</ul>\n</div>'
    elif not has_written_theory:
        # Step has neither written prose nor detected video tag (e.g., JS-injected video player)
        ph_html, _ = video_notes.build_video_placeholder_html(
            title=final_title,
            source_url=canonical_url,
            topic_title=final_topic_title,
            lesson_title=final_lesson_title,
            videos=video_dicts,
            slides=slide_dicts,
            language=language,
        )
        body_html = ph_html
        content_kind = "video_only"

    final_plain, final_words, final_summary = _extract_plain_text_and_summary(body_html)
    total_formulas = serializer.inline_formula_count + serializer.display_formula_count

    return StepDocument(
        id=step_id,
        slug=transliterate_slug(final_title, fallback=step_id),
        course_id=cid,
        course_title=final_course_title,
        topic_id=final_topic_id,
        topic_title=final_topic_title,
        lesson_id=final_lesson_id,
        lesson_title=final_lesson_title,
        step_number=step_number,
        title=final_title,
        url=canonical_url,
        content_kind=content_kind,
        language=language,
        body_html=body_html,
        summary=final_summary,
        images=serializer.images,
        videos=videos,
        slides=slides,
        formula_count=total_formulas,
        inline_formula_count=serializer.inline_formula_count,
        display_formula_count=serializer.display_formula_count,
        code_block_count=serializer.code_block_count,
        spoiler_count=serializer.spoiler_count,
        table_count=serializer.table_count,
        word_count=final_words,
        order=order if order is not None else step_number,
    )
