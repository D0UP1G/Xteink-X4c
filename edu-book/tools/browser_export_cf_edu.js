/**
 * Codeforces EDU Theory Exporter (Browser DevTools Console Script)
 * ================================================================
 * Exports all theory steps (NO practice problems, standings, or submissions),
 * attached slide PDFs, and same-origin/CORS diagrams from your already
 * logged-in Codeforces browser session into `cf_edu_raw_dump.json`.
 *
 * HOW TO RUN:
 * 1. Log in to https://codeforces.com and open:
 *      https://codeforces.com/edu/courses?locale=ru
 * 2. Open DevTools (F12 or Ctrl+Shift+I) -> Console tab.
 * 3. Paste this entire script and press Enter.
 * 4. Wait ~25-40 seconds (polite 400ms delay between requests).
 * 5. `cf_edu_raw_dump.json` will download automatically (and is also
 *    available at `window.__CF_EDU_DUMP__`).
 * 6. If any cross-origin CDN images (e.g. espresso.codeforces.com) are
 *    listed in `missing_image_urls`, run:
 *      rpi-hub/.venv/bin/python edu-book/tools/fetch_cf_edu.py --fill-images cf_edu_raw_dump.json
 * 7. Build the canonical corpus:
 *      rpi-hub/.venv/bin/python edu-book/src/corpus_builder.py -i cf_edu_raw_dump.json -o edu-book/data
 *
 * NOTE: Strictly respects Codeforces & Cloudflare — stops immediately if
 * HTTP 403/429 or any security challenge is encountered.
 */
(async () => {
  "use strict";

  const LOCALE = "ru";
  const DELAY_MS = 400;
  const BASE_ORIGIN = "https://codeforces.com";

  // Verified fallback catalog (2 courses, 11 lessons/modules, 44 theory steps)
  const FALLBACK_CATALOG = [
    {
      id: "2",
      title: "ITMO Academy: пилотный курс",
      url: `${BASE_ORIGIN}/edu/course/2`,
      lessons: [
        { lesson_num: "3", title: "Z-функция", steps: 4 },
        { lesson_num: "2", title: "Суффиксный массив", steps: 5 },
        { lesson_num: "4", title: "Дерево отрезков, часть 1", steps: 4 },
        { lesson_num: "5", title: "Дерево отрезков, часть 2", steps: 4 },
        { lesson_num: "6", title: "Двоичный поиск", steps: 5 },
        { lesson_num: "7", title: "Система непересекающихся множеств", steps: 3 },
        { lesson_num: "8", title: "Введение в теорию графов", steps: 4 },
        { lesson_num: "9", title: "Метод двух указателей", steps: 3 },
      ],
    },
    {
      id: "3",
      title: "Курс от сообщества",
      url: `${BASE_ORIGIN}/edu/course/3`,
      lessons: [
        { lesson_num: "10", title: "Префиксные суммы и разностные массивы", steps: 4 },
        { lesson_num: "18", title: "Sparse Tables", steps: 3 },
        { lesson_num: "19", title: "Dynamic Programming", steps: 5 },
      ],
    },
  ];

  const EXCLUDED_PATH_SEGMENTS = new Set([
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
    "contest",
    "contests",
    "profile",
    "blog",
    "enter",
    "register",
    "logout",
  ]);

  const CHALLENGE_MARKERS = [
    "cf-challenge",
    "challenge-platform",
    "cf_chl_",
    "just a moment",
    "verify you are human",
    "checking your browser",
    "attention required! | cloudflare",
    "g-recaptcha",
    "h-captcha",
    "cf-turnstile",
  ];

  const UI_ICON_SUBSTRINGS = [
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
  ];

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  function normalizeUrl(rawHref, base = BASE_ORIGIN, keepLocale = false) {
    try {
      const u = new URL(rawHref, base);
      u.hash = "";
      if (!keepLocale) {
        u.searchParams.delete("locale");
      }
      if (u.pathname.length > 1 && u.pathname.endsWith("/")) {
        u.pathname = u.pathname.slice(0, -1);
      }
      if (/^\/edu\/course\/\d+\/lesson\/\d+\/\d+(?:\/\d+)?\/theory$/i.test(u.pathname)) {
        u.pathname = u.pathname.slice(0, -"/theory".length);
      }
      return u.toString();
    } catch {
      return "";
    }
  }

  function withLocale(urlStr) {
    const u = new URL(urlStr, BASE_ORIGIN);
    u.searchParams.set("locale", LOCALE);
    return u.toString();
  }

  function isExcludedHref(rawHref) {
    if (!rawHref) return true;
    const trimmed = String(rawHref).trim();
    if (
      trimmed.startsWith("#") ||
      trimmed.startsWith("javascript:") ||
      trimmed.toLowerCase().includes("#comment")
    ) {
      return true;
    }
    try {
      const u = new URL(trimmed, BASE_ORIGIN);
      const parts = u.pathname
        .toLowerCase()
        .split("/")
        .filter(Boolean);
      return parts.some((p) => EXCLUDED_PATH_SEGMENTS.has(p));
    } catch {
      return true;
    }
  }

  function detectChallenge(status, text) {
    if (status === 403 || status === 429 || status === 503) {
      return `HTTP ${status}`;
    }
    const lower = (text || "").toLowerCase();
    for (const marker of CHALLENGE_MARKERS) {
      if (lower.includes(marker)) {
        return `security/challenge marker ("${marker}")`;
      }
    }
    return null;
  }

  function isLoginRedirect(finalUrl, text) {
    try {
      const path = new URL(finalUrl || "", BASE_ORIGIN).pathname.toLowerCase();
      if (path === "/enter" || path.startsWith("/enter/")) {
        return true;
      }
    } catch {
      // ignore invalid URL
    }
    const body = text || "";
    return /id\s*=\s*["']enterForm["']/i.test(body);
  }

  function parseStepTuple(urlStr) {
    try {
      const path = new URL(urlStr, BASE_ORIGIN).pathname;
      const m = path.match(/^\/edu\/course\/\d+\/lesson\/\d+\/(\d+)(?:\/(\d+))?$/);
      if (m) {
        return [parseInt(m[1], 10), m[2] ? parseInt(m[2], 10) : 0];
      }
    } catch {
      // ignore
    }
    return [999999, 999999];
  }

  async function fetchTextGuarded(url) {
    const resp = await fetch(url, {
      credentials: "include",
      redirect: "follow",
      headers: { Accept: "text/html,application/xhtml+xml,*/*;q=0.8" },
    });
    const text = await resp.text();
    if (isLoginRedirect(resp.url, text)) {
      throw new Error(
        `Not logged in / session expired (redirected to /enter on ${url}). Log in to https://codeforces.com and re-run.`
      );
    }
    const blocked = detectChallenge(resp.status, text);
    if (blocked) {
      throw new Error(
        `Stopped safely on ${url}: detected ${blocked}. Do not retry automatically; verify session in browser.`
      );
    }
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status} fetching ${url}`);
    }
    return text;
  }

  function blobToBase64(blob) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onloadend = () => {
        const res = String(reader.result || "");
        const idx = res.indexOf(",");
        resolve(idx >= 0 ? res.slice(idx + 1) : res);
      };
      reader.onerror = reject;
      reader.readAsDataURL(blob);
    });
  }

  async function fetchAssetBase64(url) {
    const sameOrigin = new URL(url, BASE_ORIGIN).origin === window.location.origin;
    const opts = sameOrigin
      ? { credentials: "include" }
      : { mode: "cors", credentials: "omit" };
    const resp = await fetch(url, opts);
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    }
    const blob = await resp.blob();
    const contentType = resp.headers.get("content-type") || blob.type || "";
    const data_b64 = await blobToBase64(blob);
    return { data_b64, content_type: contentType.split(";")[0].trim(), bytes: blob.size };
  }

  function stripAndWrapPageContent(rawHtml) {
    const parser = new DOMParser();
    const doc = parser.parseFromString(rawHtml, "text/html");
    const title = (doc.title || "").trim();
    const pageContent = doc.querySelector("#pageContent") || doc.body;
    if (!pageContent) {
      return { cleanHtml: rawHtml, imageUrls: [], fileRefs: [], trackUrls: [] };
    }

    const clone = pageContent.cloneNode(true);
    const removeSelectors = [
      ".comments",
      "#comments",
      ".comment-table",
      ".new-comments-box",
      ".comments-container",
      "#sidebar",
      "#header",
      "#footer",
      ".second-level-menu",
      ".problem-statement",
      ".sample-tests",
      ".edu-practice",
      ".eduPractice",
      ".standings",
    ];
    for (const sel of removeSelectors) {
      clone.querySelectorAll(sel).forEach((el) => el.remove());
    }

    // Collect content images
    const imageUrls = new Set();
    const contentScopes = clone.querySelectorAll(
      "._EduResourceTextStudyFrame_content, .ttypography, .edu-theory"
    );
    const imgElements =
      contentScopes.length > 0
        ? Array.from(contentScopes).flatMap((sc) => Array.from(sc.querySelectorAll("img")))
        : Array.from(clone.querySelectorAll("img"));

    for (const img of imgElements) {
      const rawSrc = (
        img.getAttribute("src") ||
        img.getAttribute("data-src") ||
        img.getAttribute("data-original") ||
        ""
      ).trim();
      if (!rawSrc || rawSrc.startsWith("data:")) continue;
      const absUrl = normalizeUrl(rawSrc, BASE_ORIGIN, true);
      if (!absUrl) continue;
      const isTexGraphics = img.classList.contains("tex-graphics");
      if (!isTexGraphics && UI_ICON_SUBSTRINGS.some((s) => absUrl.toLowerCase().includes(s))) {
        continue;
      }
      imageUrls.add(absUrl);
    }

    // Collect attached slide PDFs (`._EduFiles_file a` and `.pdf`/`.pptx` links)
    const fileRefs = [];
    const seenFiles = new Set();
    clone.querySelectorAll("._EduFiles_file a, ._EduFiles_files a, a[href]").forEach((a) => {
      const href = (a.getAttribute("href") || "").trim();
      if (!href || href.startsWith("#") || href.startsWith("javascript:")) return;
      const absUrl = normalizeUrl(href, BASE_ORIGIN, true);
      if (!absUrl || seenFiles.has(absUrl)) return;
      const text = (a.textContent || "").replace(/\s+/g, " ").trim();
      const inEduFiles = Boolean(a.closest("._EduFiles_file, ._EduFiles_files"));
      const isSlideExt = /\.(?:pdf|pptx|ppt|key)(?:$|\?)/i.test(absUrl) || /\.(?:pdf|pptx|ppt)$/i.test(text);
      if (!inEduFiles && !isSlideExt) return;
      seenFiles.add(absUrl);
      fileRefs.push({
        url: absUrl,
        filename: text || absUrl.split("/").pop().split("?")[0] || "slides.pdf",
      });
    });

    // Collect subtitle tracks (<track src="...">)
    const trackUrls = [];
    clone.querySelectorAll("track[src]").forEach((tr) => {
      const src = (tr.getAttribute("src") || "").trim();
      if (src) {
        const abs = normalizeUrl(src, BASE_ORIGIN, true);
        if (abs) trackUrls.push(abs);
      }
    });

    const escTitle = title.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    const cleanHtml = `<!DOCTYPE html><html><head><meta charset="utf-8"><title>${escTitle}</title></head><body><div id="pageContent">${clone.innerHTML}</div></body></html>`;
    return {
      cleanHtml,
      imageUrls: Array.from(imageUrls),
      fileRefs,
      trackUrls,
    };
  }

  function discoverFromCourseHtml(courseId, rawHtml) {
    const parser = new DOMParser();
    const doc = parser.parseFromString(rawHtml, "text/html");
    const scope = doc.querySelector("#pageContent") || doc.body;
    const lessonsOrder = [];
    const lessonsMap = new Map();

    const ensureLesson = (lessonNum, title) => {
      if (!lessonsMap.has(lessonNum)) {
        lessonsOrder.push(lessonNum);
        lessonsMap.set(lessonNum, {
          lesson_num: lessonNum,
          title: title || `Урок ${lessonNum}`,
          steps: new Set(),
        });
      } else if (title && lessonsMap.get(lessonNum).title.startsWith("Урок ")) {
        lessonsMap.get(lessonNum).title = title;
      }
      return lessonsMap.get(lessonNum);
    };

    if (scope) {
      scope.querySelectorAll("a[href]").forEach((a) => {
        const href = (a.getAttribute("href") || "").trim();
        if (isExcludedHref(href)) return;
        const absUrl = normalizeUrl(href, BASE_ORIGIN);
        if (!absUrl) return;
        const path = new URL(absUrl).pathname;
        const text = (a.textContent || "").replace(/\s+/g, " ").trim();

        const mLesson = path.match(/^\/edu\/course\/(\d+)\/lesson\/(\d+)$/);
        if (mLesson && mLesson[1] === courseId) {
          ensureLesson(mLesson[2], text);
          return;
        }
        const mStep = path.match(/^\/edu\/course\/(\d+)\/lesson\/(\d+)\/(\d+)(?:\/(\d+))?$/);
        if (mStep && mStep[1] === courseId) {
          const entry = ensureLesson(mStep[2], "");
          entry.steps.add(absUrl);
        }
      });
    }

    return lessonsOrder.map((ln) => {
      const item = lessonsMap.get(ln);
      return {
        lesson_num: ln,
        title: item.title,
        stepUrls: Array.from(item.steps),
      };
    });
  }

  // -------------------------------------------------------------------------
  // Main Export Flow
  // -------------------------------------------------------------------------
  if (!window.location.hostname.endsWith("codeforces.com")) {
    console.error("[CF-EDU] Please run this script while on https://codeforces.com/edu/courses?locale=ru");
    return;
  }

  const loggedIn = Boolean(
    document.querySelector('#header a[href*="logout"]') ||
      document.body.innerText.includes("Выйти") ||
      document.body.innerText.includes("Logout")
  );
  if (!loggedIn) {
    console.warn("[CF-EDU] Warning: Could not confirm active Codeforces login in header. Proceeding anyway...");
  }

  console.log("[CF-EDU] Starting Codeforces EDU theory export (locale=" + LOCALE + ")...");

  const dump = {
    schema_version: "1.0",
    exported_at: new Date().toISOString(),
    exporter: "browser_export_cf_edu.js",
    locale: LOCALE,
    base_url: BASE_ORIGIN,
    courses: [],
    steps: [],
    images: {},
    files: [],
    subtitles: {},
    missing_image_urls: [],
    missing_file_urls: [],
  };

  const orderedStepTasks = [];
  const seenStepUrls = new Set();

  // 1. Fetch Course 2 & Course 3 syllabi and merge with verified fallback catalog
  for (const fallbackCourse of FALLBACK_CATALOG) {
    const courseUrl = withLocale(fallbackCourse.url);
    console.log(`[CF-EDU] Fetching course syllabus: ${fallbackCourse.title} (${courseUrl})`);
    let syllabusHtml = "";
    try {
      syllabusHtml = await fetchTextGuarded(courseUrl);
    } catch (err) {
      console.error("[CF-EDU] Aborting:", err.message);
      return;
    }
    await sleep(DELAY_MS);

    const strippedCourse = stripAndWrapPageContent(syllabusHtml);
    dump.courses.push({
      id: fallbackCourse.id,
      title: fallbackCourse.title,
      url: fallbackCourse.url,
      html: strippedCourse.cleanHtml,
    });

    const discovered = discoverFromCourseHtml(fallbackCourse.id, syllabusHtml);
    const discoveredByLesson = new Map(discovered.map((d) => [d.lesson_num, d]));

    // Preserve exact canonical lesson order, then append any newly added lessons
    const lessonNumsOrdered = fallbackCourse.lessons.map((l) => l.lesson_num);
    for (const d of discovered) {
      if (!lessonNumsOrdered.includes(d.lesson_num)) {
        lessonNumsOrdered.push(d.lesson_num);
      }
    }

    for (const lnum of lessonNumsOrdered) {
      const fbLesson = fallbackCourse.lessons.find((l) => l.lesson_num === lnum);
      const discLesson = discoveredByLesson.get(lnum);
      const topicTitle = (discLesson && discLesson.title) || (fbLesson && fbLesson.title) || `Урок ${lnum}`;

      const stepUrlsByTuple = new Map();
      const coveredParts = new Set();
      if (discLesson && discLesson.stepUrls.length > 0) {
        for (const u of discLesson.stepUrls) {
          const [pNum, sNum] = parseStepTuple(u);
          const key = `${pNum}:${sNum}`;
          if (!stepUrlsByTuple.has(key)) {
            stepUrlsByTuple.set(key, u);
          }
          if (pNum < 999999) {
            coveredParts.add(pNum);
          }
        }
      }
      if (fbLesson) {
        for (let s = 1; s <= fbLesson.steps; s++) {
          if (coveredParts.has(s)) continue;
          const fbUrl = `${BASE_ORIGIN}/edu/course/${fallbackCourse.id}/lesson/${lnum}/${s}`;
          const key = `${s}:0`;
          if (!stepUrlsByTuple.has(key)) {
            stepUrlsByTuple.set(key, fbUrl);
          }
        }
      }

      const stepUrls = Array.from(stepUrlsByTuple.values()).sort((a, b) => {
        const [ap, as_] = parseStepTuple(a);
        const [bp, bs] = parseStepTuple(b);
        return ap !== bp ? ap - bp : as_ - bs;
      });

      stepUrls.forEach((stepUrl, idx) => {
        if (seenStepUrls.has(stepUrl)) return;
        seenStepUrls.add(stepUrl);
        orderedStepTasks.push({
          course_id: fallbackCourse.id,
          course_title: fallbackCourse.title,
          lesson_num: lnum,
          topic_title: topicTitle,
          lesson_title: topicTitle,
          step_number: idx + 1,
          url: stepUrl,
        });
      });
    }
  }

  console.log(`[CF-EDU] Discovered ${orderedStepTasks.length} theory steps (practice excluded).`);

  // 2. Fetch all theory step HTML pages sequentially with polite delay
  const allImageUrls = new Set();
  const allFileRefs = new Map(); // url -> {url, filename, step_url}
  const allTrackRefs = []; // {step_url, track_url}

  for (let i = 0; i < orderedStepTasks.length; i++) {
    const task = orderedStepTasks[i];
    const fetchUrl = withLocale(task.url);
    console.log(`[${i + 1}/${orderedStepTasks.length}] Fetching ${task.topic_title} #${task.step_number} (${task.url})`);
    let rawHtml = "";
    try {
      rawHtml = await fetchTextGuarded(fetchUrl);
    } catch (err) {
      console.error("[CF-EDU] Aborting:", err.message);
      return;
    }

    const { cleanHtml, imageUrls, fileRefs, trackUrls } = stripAndWrapPageContent(rawHtml);
    dump.steps.push({
      url: task.url,
      course_id: task.course_id,
      course_title: task.course_title,
      lesson_num: task.lesson_num,
      topic_title: task.topic_title,
      lesson_title: task.lesson_title,
      step_number: task.step_number,
      order: task.step_number,
      html: cleanHtml,
    });

    imageUrls.forEach((u) => allImageUrls.add(u));
    fileRefs.forEach((fr) => {
      if (!allFileRefs.has(fr.url)) {
        allFileRefs.set(fr.url, { ...fr, step_url: task.url });
      }
    });
    trackUrls.forEach((tu) => allTrackRefs.push({ step_url: task.url, track_url: tu }));

    await sleep(DELAY_MS);
  }

  // 3. Fetch images (record any CORS-blocked CDN URLs in `missing_image_urls`)
  const imgList = Array.from(allImageUrls);
  console.log(`[CF-EDU] Fetching ${imgList.length} content diagrams/images...`);
  for (let i = 0; i < imgList.length; i++) {
    const imgUrl = imgList[i];
    try {
      const asset = await fetchAssetBase64(imgUrl);
      dump.images[imgUrl] = {
        data_b64: asset.data_b64,
        content_type: asset.content_type || "image/png",
      };
    } catch (err) {
      console.warn(`[CF-EDU] CORS/fetch skipped image (${err.message}): ${imgUrl}`);
      dump.missing_image_urls.push(imgUrl);
    }
    if (i % 5 === 4) await sleep(120);
  }

  // 4. Fetch attached slide PDFs (`._EduFiles_file`)
  const fileList = Array.from(allFileRefs.values());
  console.log(`[CF-EDU] Fetching ${fileList.length} attached files/PDFs...`);
  for (const fr of fileList) {
    try {
      const asset = await fetchAssetBase64(fr.url);
      dump.files.push({
        url: fr.url,
        filename: fr.filename,
        step_url: fr.step_url,
        content_type: asset.content_type || "application/pdf",
        data_b64: asset.data_b64,
      });
    } catch (err) {
      console.warn(`[CF-EDU] Could not fetch attached file (${err.message}): ${fr.url}`);
      dump.missing_file_urls.push({ url: fr.url, filename: fr.filename, step_url: fr.step_url });
    }
    await sleep(250);
  }

  // 5. Fetch any discovered VTT/SRT subtitle tracks
  for (const tr of allTrackRefs) {
    try {
      const subText = await fetchTextGuarded(tr.track_url);
      if (subText && subText.trim()) {
        dump.subtitles[tr.step_url] = subText;
      }
    } catch (err) {
      console.warn(`[CF-EDU] Could not fetch subtitle track (${err.message}): ${tr.track_url}`);
    }
  }

  // 6. Save globally & trigger file download
  window.__CF_EDU_DUMP__ = dump;
  const jsonStr = JSON.stringify(dump, null, 2);
  const blob = new Blob([jsonStr], { type: "application/json;charset=utf-8" });
  const blobUrl = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = blobUrl;
  a.download = "cf_edu_raw_dump.json";
  document.body.appendChild(a);
  a.click();
  setTimeout(() => {
    a.remove();
    URL.revokeObjectURL(blobUrl);
  }, 5000);

  console.log(
    `[CF-EDU] DONE! Exported ${dump.courses.length} courses, ${dump.steps.length} steps, ` +
      `${Object.keys(dump.images).length} images, ${dump.files.length} files, ` +
      `${dump.missing_image_urls.length} CORS-pending images, ${dump.missing_file_urls.length} pending files.`
  );
  if (dump.missing_image_urls.length > 0 || dump.missing_file_urls.length > 0) {
    console.log(
      "[CF-EDU] Next step: run `rpi-hub/.venv/bin/python edu-book/tools/fetch_cf_edu.py --fill-images cf_edu_raw_dump.json`"
    );
  }
})();
