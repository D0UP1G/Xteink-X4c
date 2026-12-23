"""Tests for Codeforces EDU study-materials service, math conversion, offline dir, and API contract."""

from __future__ import annotations

import base64
import io
import json
import os
import stat
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from rpi_hub.api.deps import ApiError
from rpi_hub.config import CodeforcesConfig, HubConfig
from rpi_hub.main import create_app
from rpi_hub.services.cf_math import convert_html_math, convert_latex, convert_text_math
from rpi_hub.services.codeforces_service import (
    CodeforcesEduService,
    detect_cf_challenge,
    parse_cookie_header,
)


def _mock_cf_transport(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)


def _logged_in_courses_html(handle: str = "dpg") -> str:
    return f"""
    <html><body>
      <div id="header">
        <a href="/profile/{handle}">{handle}</a>
        <a href="/abc123/logout">Выйти</a>
      </div>
      <div id="pageContent">
        <div class="edu-course">
          <a href="/edu/course/2">ITMO Academy: пилотный курс</a>
          <p class="edu-course-description">Алгоритмы и структуры данных</p>
        </div>
        <div class="edu-course">
          <a href="/edu/course/5">Курс от сообщества</a>
          <p class="edu-course-description">Дополнительные лекции</p>
        </div>
        <a href="/problemset/problem/1/A">Задачи (не должны попасть)</a>
      </div>
    </body></html>
    """


def _course_lessons_html() -> str:
    return """
    <html><body>
      <div id="pageContent">
        <h1>ITMO Academy: пилотный курс</h1>
        <h2>Модуль 2. Двоичный поиск</h2>
        <div class="lesson">
          <a href="/edu/course/2/lesson/6/1/1">Как работает двоичный поиск</a>
          <a href="/edu/course/2/lesson/6/1/2">Инвариант и границы</a>
          <a href="/edu/course/2/lesson/6/1/practice">Практика (исключить)</a>
          <a href="/edu/course/2/lesson/6/1/problems">Problems (исключить)</a>
        </div>
        <a href="/contest/1234/standings">Standings (исключить)</a>
      </div>
    </body></html>
    """


def _theory_step_html() -> str:
    return """
    <html><head><title>Как работает двоичный поиск</title></head>
    <body>
      <div class="ttypography">
        <h1>Как работает двоичный поиск</h1>
        <div class="problem-statement"><p>Условие задачи — НЕ ДОЛЖНО БЫТЬ В ЛЕКЦИИ</p></div>
        <p>Пусть массив <span class="tex-span"><i>a</i><sub>0</sub> ≤ <i>a</i><sub>1</sub> ≤ ... ≤ <i>a</i><sub><i>n</i>−1</sub></span> отсортирован.</p>
        <p>Сложность: $$$O(\\log_2(n + 1)) \\le 20$$$ при $$$n \\le 10^6$$$.</p>
        <p>Если $$$\\text{ответ не найден}$$$, вернём $$$-\\infty$$$.</p>
        <pre><code>int l = -1, r = n; // a_i &lt;= x</code></pre>
        <p>""" + ("Теория двоичного поиска и проверка инварианта на каждом шаге. " * 40) + """</p>
      </div>
    </body></html>
    """


def test_math_conversion_cyrillic_unicode_and_ascii():
    # Unicode mode
    assert convert_latex(r"a_0 \le a_1 \le \dots \le a_{n-1}", "unicode") == "a₀ ≤ a₁ ≤ … ≤ aₙ₋₁"
    assert convert_latex(r"\sqrt{n} + 10^6", "unicode") == "√n + 10⁶"
    assert convert_latex(r"\frac{l + r}{2}", "unicode") == "(l + r)/2"
    assert convert_latex(r"\text{Если } a_i \ge x", "unicode") == "Если aᵢ ≥ x"
    assert convert_latex(r"-\infty \to +\infty", "unicode") == "-∞ → +∞"

    # ASCII fallback
    assert convert_latex(r"a_0 \le a_1", "ascii") == "a_0 <= a_1"
    assert convert_latex(r"\sqrt{n} + 10^6", "ascii") == "sqrt(n) + 10^6"
    assert convert_latex(r"-\infty \to +\infty", "ascii") == "-inf -> +inf"
    assert convert_latex(r"\text{Если } a_i \ge x", "ascii") == "Если a_i >= x"

    # HTML .tex-span + $$$...$$$
    html_src = '<span class="tex-span"><i>x</i><sup>2</sup></span> и $$$\\log_2 n \\le 20$$$'
    assert convert_html_math(html_src, "unicode") == "x² и log₂ n ≤ 20"
    assert convert_text_math("Формула: $$$a_i \\ne b_i$$$", "ascii") == "Формула: a_i != b_i"


def test_cookie_header_parsing_and_challenge_detection():
    parsed = parse_cookie_header('JSESSIONID=abc123; 39ce7="xyz="; ; empty=')
    assert parsed == {"JSESSIONID": "abc123", "39ce7": "xyz=", "empty": ""}

    with pytest.raises(ApiError) as bad:
        parse_cookie_header("JSESSIONID=bad\r\nInjected: 1")
    assert bad.value.code == "BAD_REQUEST"

    assert detect_cf_challenge(403, {"cf-mitigated": "challenge"}, "") is True
    assert detect_cf_challenge(200, {}, "<title>Just a moment...</title>") is True
    assert detect_cf_challenge(200, {}, '<div class="g-recaptcha"></div>') is True
    assert detect_cf_challenge(200, {}, '<div class="cf-turnstile"></div>') is True
    assert detect_cf_challenge(200, {}, '<input name="captcha" />') is True
    assert detect_cf_challenge(200, {}, "<html><body>Normal page</body></html>") is False


async def test_cf_auth_cookies_password_challenge_and_logout(tmp_path: Path):
    session_file = tmp_path / "cf_session.json"
    cfg = CodeforcesConfig(session_path=str(session_file), base_url="https://cf.test")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/edu/courses":
            if "JSESSIONID=valid" in request.headers.get("cookie", ""):
                return httpx.Response(200, text=_logged_in_courses_html("dpg"), headers={"Set-Cookie": "39ce7=ok"})
            return httpx.Response(200, text="<html><body><a href='/enter'>Enter</a></body></html>")
        if request.url.path == "/enter" and request.method == "GET":
            return httpx.Response(
                200,
                text='<meta name="X-Csrf-Token" content="csrf123"/><input name="_tta" value="99"/>',
                headers={"Set-Cookie": "JSESSIONID=pre"},
            )
        if request.url.path == "/enter" and request.method == "POST":
            body = request.content.decode("utf-8")
            if "password=secret" in body and "csrf_token=csrf123" in body:
                return httpx.Response(200, text=_logged_in_courses_html("dpg"), headers={"Set-Cookie": "JSESSIONID=post"})
            return httpx.Response(200, text="<div>Invalid handle/email or password</div>")
        return httpx.Response(404, text="not found")

    svc = CodeforcesEduService(cfg, client=_mock_cf_transport(handler))

    # Initially logged out
    st0 = await svc.get_auth_status()
    assert st0 == {"ok": True, "logged_in": False, "handle": "", "mode": "none", "message": "Требуется вход в Codeforces"}

    # Login via invalid cookie fails
    with pytest.raises(ApiError) as bad_ck:
        await svc.login(cookies={"JSESSIONID": "expired"})
    assert bad_ck.value.status_code == 401
    assert bad_ck.value.code == "CF_UNAUTHORIZED"

    # Login via cookie_header succeeds and persists with mode 0600
    st1 = await svc.login(cookie_header="JSESSIONID=valid; 39ce7=seed")
    assert st1["ok"] is True
    assert st1["logged_in"] is True
    assert st1["handle"] == "dpg"
    assert st1["mode"] == "cookies"
    assert "valid" not in json.dumps(st1)
    assert session_file.is_file()
    assert stat.S_IMODE(os.stat(session_file).st_mode) == 0o600

    # Logout clears memory and deletes file
    lo = await svc.logout()
    assert lo["logged_in"] is False
    assert lo["mode"] == "none"
    assert not session_file.exists()

    # Password login invalid credentials
    with pytest.raises(ApiError) as bad_pw:
        await svc.login(handle="dpg", password="wrong")
    assert bad_pw.value.code == "CF_UNAUTHORIZED"

    # Password login valid credentials
    st2 = await svc.login(handle="dpg", password="secret")
    assert st2["logged_in"] is True
    assert st2["handle"] == "dpg"
    assert st2["mode"] == "password"

    # Cloudflare challenge returns CF_CHALLENGE without saving session
    await svc.logout()

    def chal_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="<title>Just a moment...</title>", headers={"cf-mitigated": "challenge"})

    chal_svc = CodeforcesEduService(cfg, client=_mock_cf_transport(chal_handler))
    with pytest.raises(ApiError) as chal_exc:
        await chal_svc.login(handle="dpg", password="secret")
    assert chal_exc.value.status_code == 403
    assert chal_exc.value.code == "CF_CHALLENGE"
    assert not session_file.exists()


async def test_cf_online_courses_lessons_reader_and_epub_export(tmp_path: Path):
    cfg = CodeforcesConfig(
        session_path=str(tmp_path / "cf_session.json"),
        base_url="https://cf.test",
        cookies={"JSESSIONID": "valid"},
        math_mode="unicode",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/edu/courses":
            return httpx.Response(200, text=_logged_in_courses_html())
        if path == "/edu/course/2":
            return httpx.Response(200, text=_course_lessons_html())
        if path == "/edu/course/2/lesson/6/1/1":
            return httpx.Response(200, text=_theory_step_html())
        return httpx.Response(404, text="not found")

    svc = CodeforcesEduService(cfg, client=_mock_cf_transport(handler))

    courses = await svc.list_courses()
    assert courses["ok"] is True
    assert [c["id"] for c in courses["items"]] == ["2", "5"]
    assert all("задачи" not in c["title"].lower() for c in courses["items"])

    lessons = await svc.list_lessons("2")
    assert lessons["ok"] is True
    assert lessons["course_id"] == "2"
    assert lessons["course_title"] == "ITMO Academy: пилотный курс"
    assert len(lessons["items"]) == 1
    lesson = lessons["items"][0]
    assert lesson["module"] == "Модуль 2. Двоичный поиск"
    # Practice & problems excluded!
    assert [m["id"] for m in lesson["materials"]] == ["c2-l6-1-s1", "c2-l6-1-s2"]
    assert all(m["download_formats"] == ["epub", "txt"] for m in lesson["materials"])

    # Pagination + math conversion + code preserved + problem-statement stripped
    p0 = await svc.get_material_page("c2-l6-1-s1", page=0, page_chars=600)
    assert p0["ok"] is True
    assert p0["total_pages"] >= 3
    assert p0["cached_on_rpi"] is True
    assert "Условие задачи" not in p0["text"]
    assert "a₀ ≤ a₁" in p0["text"]
    assert "O(log₂(n + 1)) ≤ 20" in p0["text"]
    assert "10⁶" in p0["text"]
    assert "ответ не найден" in p0["text"]
    assert "-∞" in p0["text"]
    assert "int l = -1, r = n; // a_i <= x" in p0["text"]

    # EPUB export
    fname, ctype, epub_bytes = await svc.export_material("c2-l6-1-s1", fmt="epub")
    assert fname == "cf_c2-l6-1-s1.epub"
    assert ctype == "application/epub+zip"
    with zipfile.ZipFile(io.BytesIO(epub_bytes), "r") as zf:
        names = zf.namelist()
        assert names[0] == "mimetype"
        assert zf.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
        assert zf.read("mimetype") == b"application/epub+zip"
        assert "META-INF/container.xml" in names
        assert "OEBPS/content.opf" in names
        assert "OEBPS/toc.ncx" in names
        ch = zf.read("OEBPS/chapter_001.xhtml").decode("utf-8")
        assert "Как работает двоичный поиск" in ch
        assert "a₀ ≤ a₁" in ch

    # TXT export
    txt_name, txt_type, txt_bytes = await svc.export_material("c2-l6-1-s1", fmt="txt")
    assert txt_name == "cf_c2-l6-1-s1.txt"
    assert "text/plain" in txt_type
    assert "a₀ ≤ a₁" in txt_bytes.decode("utf-8")

    # Unsupported format
    with pytest.raises(ApiError) as bad_fmt:
        await svc.export_material("c2-l6-1-s1", fmt="pdf")
    assert bad_fmt.value.status_code == 415
    assert bad_fmt.value.code == "UNSUPPORTED_FORMAT"


async def test_cf_local_offline_edu_dir_and_sandbox_safety(tmp_path: Path):
    edu_root = tmp_path / "edu_offline"
    course_dir = edu_root / "itmo-binsearch"
    lesson_dir = course_dir / "lesson-01"
    lesson_dir.mkdir(parents=True)

    (course_dir / "course.json").write_text(
        json.dumps({"title": "Офлайн Бинарный Поиск", "subtitle": "Локальные конспекты"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (lesson_dir / "lesson.json").write_text(
        json.dumps({"title": "Введение", "module": "Модуль 1"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (lesson_dir / "01_theory.md").write_text(
        "# Теория поиска\n\nСложность: $$$O(\\log_2 n)$$$ и $$$a_i \\le x$$$.\n\n```cpp\nint mid = (l + r) / 2; // a_i\n```\n",
        encoding="utf-8",
    )
    # Practice file MUST be skipped
    (lesson_dir / "02_practice.md").write_text("# Задачи\n\nНе должно отображаться", encoding="utf-8")
    # Symlink escaping outside local_edu_dir MUST be skipped
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("TOP SECRET", encoding="utf-8")
    os.symlink(secret_file, lesson_dir / "03_escape.txt")

    cfg = CodeforcesConfig(
        session_path=str(tmp_path / "cf_session.json"),
        local_edu_dir=str(edu_root),
        math_mode="unicode",
    )
    svc = CodeforcesEduService(cfg)

    courses = await svc.list_courses()
    assert courses["ok"] is True
    assert len(courses["items"]) == 1
    assert courses["items"][0]["id"] == "itmo-binsearch"
    assert courses["items"][0]["title"] == "Офлайн Бинарный Поиск"
    assert courses["items"][0]["source"] == "local"
    assert courses["items"][0]["cached_on_rpi"] is True
    assert courses["items"][0]["materials_count"] == 1

    lessons = await svc.list_lessons("itmo-binsearch")
    assert lessons["course_title"] == "Офлайн Бинарный Поиск"
    mats = lessons["items"][0]["materials"]
    assert len(mats) == 1
    mat_id = mats[0]["id"]
    assert "practice" not in mat_id and "escape" not in mat_id

    page = await svc.get_material_page(mat_id, page=0, page_chars=1800)
    assert page["title"] == "Теория поиска"
    assert "O(log₂ n)" in page["text"]
    assert "aᵢ ≤ x" in page["text"]
    assert "int mid = (l + r) / 2; // a_i" in page["text"]

    # Path traversal rejected
    with pytest.raises(ApiError) as bad_id:
        await svc.get_material_page("../../etc/passwd")
    assert bad_id.value.status_code == 400
    assert bad_id.value.code == "BAD_REQUEST"

    with pytest.raises(ApiError) as bad_cid:
        await svc.list_lessons("../secret")
    assert bad_cid.value.status_code == 400


def test_cf_http_routes_and_chunked_ble_download(
    test_config: HubConfig,
    fake_net,
    auth_headers: dict[str, str],
    tmp_path: Path,
):
    edu_root = tmp_path / "edu_http"
    course_dir = edu_root / "demo-course"
    course_dir.mkdir(parents=True)
    (course_dir / "01_notes.md").write_text(
        "# Конспект лекции\n\n" + ("Формула: $$$a_i \\le b_i$$$ и кириллица. " * 120),
        encoding="utf-8",
    )
    cfg = CodeforcesConfig(
        session_path=str(tmp_path / "cf_session.json"),
        local_edu_dir=str(edu_root),
    )
    cf_svc = CodeforcesEduService(cfg)
    app = create_app(
        test_config,
        net_manager=fake_net,
        cf_service=cf_svc,
        enable_background_transports=False,
    )

    with TestClient(app) as client:
        assert client.get("/api/v1/cf/auth/status").status_code == 401
        st = client.get("/api/v1/cf/auth/status", headers=auth_headers)
        assert st.status_code == 200
        assert set(st.json().keys()) == {"ok", "logged_in", "handle", "mode", "message"}

        cs = client.get("/api/v1/cf/courses", headers=auth_headers).json()
        assert cs["ok"] is True
        cid = cs["items"][0]["id"]

        ls = client.get(f"/api/v1/cf/courses/{cid}/lessons", headers=auth_headers).json()
        mid = ls["items"][0]["materials"][0]["id"]

        dl = client.get(f"/api/v1/cf/materials/{mid}/download?format=epub", headers=auth_headers)
        assert dl.status_code == 200
        assert dl.headers["content-type"] == "application/epub+zip"
        assert "X-Suggested-Filename" in dl.headers
        full_bytes = dl.content

        # Chunked download reassembles identically
        assembled = bytearray()
        offset = 0
        while True:
            ch = client.get(
                f"/api/v1/cf/materials/{mid}/chunk?format=epub&offset={offset}&length=1024",
                headers=auth_headers,
            ).json()
            assert ch["ok"] is True
            assert ch["total_bytes"] == len(full_bytes)
            part = base64.b64decode(ch["data_b64"])
            assembled.extend(part)
            offset += ch["length"]
            if ch["eof"]:
                break
        assert bytes(assembled) == full_bytes

        # BLE /api/v1/rpc envelope works for CF endpoints
        rpc = client.post(
            "/api/v1/rpc",
            headers=auth_headers,
            json={"m": "GET", "p": f"/api/v1/cf/materials/{mid}", "q": {"page": 0, "page_chars": 800}},
        )
        assert rpc.status_code == 200
        assert rpc.json()["s"] == 200
        assert rpc.json()["d"]["ok"] is True
        assert rpc.json()["d"]["title"] == "Конспект лекции"
