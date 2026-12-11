"""Moodle HTML scraping, AR/EN categorization, offline caching, calendar export, and file proxy."""

import hashlib
import json
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit, urlunsplit

import flet as ft
from bs4 import BeautifulSoup

from config import (
    BASE_URL,
    DEFAULT_STUDENT_NAME,
    STORE_DIR,
    WEB_DOWNLOADS_DIR,
    _AR_DIGITS,
    new_web_download_dir,
    normalize_text,
)
from theme import english_course_title

def _clean_text(value):
    return " ".join(value.split())


def _visible_anchor_text(anchor):
    hidden_classes = {"sr-only", "accesshide", "visually-hidden"}
    parts = []
    for text_node in anchor.find_all(string=True):
        parent = text_node.parent
        is_hidden = False
        while parent is not None and parent is not anchor:
            classes = parent.get("class", [])
            if isinstance(classes, str):
                classes = classes.split()
            if hidden_classes.intersection(classes) or parent.get("aria-hidden") == "true":
                is_hidden = True
                break
            parent = parent.parent
        if not is_hidden:
            parts.append(str(text_node))
    return _clean_text(" ".join(parts))


def _course_title(anchor):
    generic_titles = {
        "course",
        "view course",
        "open course",
        "more",
        "home",
        "dashboard",
        "calendar",
        "my courses",
    }
    title = _visible_anchor_text(anchor)
    if title.lower() in generic_titles:
        title = ""

    if not title:
        title = _clean_text(anchor.get("title", "") or anchor.get("aria-label", ""))
        if title.lower() in generic_titles:
            title = ""

    if not title:
        course_card_classes = (
            "dashboard-card",
            "coursebox",
            "course-info-container",
            "course-card",
        )
        for class_name in course_card_classes:
            card = anchor.find_parent(class_=class_name)
            if card:
                heading = card.select_one(
                    ".coursename, .course-name, .course-title, h3, h4, .multiline"
                )
                if heading:
                    title = _clean_text(heading.get_text(" ", strip=True))
                    if title:
                        break
        if not title:
            card = anchor.find_parent(attrs={"data-region": "course-content"})
            if card:
                heading = card.select_one(
                    ".coursename, .course-name, .course-title, h3, h4, .multiline"
                )
                if heading:
                    title = _clean_text(heading.get_text(" ", strip=True))

        if not title:
            for parent in anchor.parents:
                if getattr(parent, "name", None) in {"div", "article", "li"}:
                    heading = parent.select_one(
                        ".coursename, .course-name, .course-title, h3, h4"
                    )
                    if heading:
                        title = _clean_text(heading.get_text(" ", strip=True))
                        if title:
                            break
                if parent.name in {"body", "html"}:
                    break

    if not title:
        image = anchor.find("img", alt=True)
        if image:
            title = _clean_text(image.get("alt", ""))

    if title.lower() in generic_titles:
        return ""
    return title


def _course_options(soup):
    courses = []
    for option in soup.select(
        "select.cal_courses_flt option, "
        "select[name='course'] option, "
        "select[id^='calendar-course-filter'] option"
    ):
        course_id = _clean_text(str(option.get("value", "")))
        title = _clean_text(option.get_text(" ", strip=True))
        if (
            not course_id.isdigit()
            or course_id == "1"
            or not title
            or title.lower() in {"all courses", "all"}
        ):
            continue
        courses.append(
            {
                "title": title,
                "url": f"{BASE_URL}/course/view.php?id={course_id}",
            }
        )
    return courses


def extract_courses(*soups):
    courses_by_url = {}
    for soup in soups:
        anchors = soup.find_all("a", href=True)
        for anchor in anchors:
            href = anchor.get("href", "").strip()
            absolute_url = urljoin(f"{BASE_URL}/", href)
            parsed_url = urlsplit(absolute_url)
            course_ids = parse_qs(parsed_url.query).get("id", [])
            if (
                "/course/view.php" not in parsed_url.path
                or not course_ids
                or not course_ids[0].strip().isdigit()
            ):
                continue

            title = _course_title(anchor)
            if not title:
                continue

            course_url = urlunsplit(
                (parsed_url.scheme, parsed_url.netloc, parsed_url.path, parsed_url.query, "")
            )
            courses_by_url.setdefault(
                course_url, {"title": title, "url": course_url}
            )

        for course in _course_options(soup):
            courses_by_url.setdefault(course["url"], course)

    return list(courses_by_url.values())


def _event_container(anchor):
    candidates = []
    for parent in anchor.parents:
        if not getattr(parent, "attrs", None):
            continue
        classes = parent.get("class", [])
        if isinstance(classes, str):
            classes = classes.split()
        region = parent.get("data-region", "")
        if any(
            token in classes
            for token in ("event-item", "timeline-item", "calendar-event", "activity-item")
        ) or str(region).startswith(("event", "timeline")):
            return parent
        if any(token in classes for token in ("event", "calendar_event")):
            candidates.append(parent)
        if parent.name in {"body", "html"}:
            break
    return candidates[0] if candidates else anchor.parent


def _event_date(container):
    time_element = container.find("time")
    if time_element:
        value = time_element.get("datetime") or time_element.get_text(" ", strip=True)
        if value:
            return _clean_text(value)

    date_classes = {
        "event-date",
        "event-time",
        "timeline-date",
        "due-date",
        "activity-due-date",
        "text-danger",
    }
    for element in container.find_all(True):
        classes = element.get("class", [])
        if isinstance(classes, str):
            classes = classes.split()
        if date_classes.intersection(classes):
            value = (
                element.get("datetime")
                or element.get("title")
                or element.get_text(" ", strip=True)
            )
            if value:
                return _clean_text(value)
        region = str(element.get("data-region", "")).lower()
        if any(marker in region for marker in ("time", "date", "due")):
            value = (
                element.get("datetime")
                or element.get("title")
                or element.get_text(" ", strip=True)
            )
            if value:
                return _clean_text(value)

    for attribute in ("data-timestart", "data-time"):
        value = container.get(attribute)
        if value:
            return str(value)

    day_cell = container.find_parent("td", attrs={"data-day": True})
    calendar = container.find_parent(class_="calendarwrapper")
    if day_cell and calendar:
        try:
            event_date = date(
                int(calendar["data-year"]),
                int(calendar["data-month"]),
                int(day_cell["data-day"]),
            )
        except (KeyError, TypeError, ValueError):
            return ""
        return (
            f"{event_date.strftime('%A')}, {event_date.day} "
            f"{event_date.strftime('%B %Y')}"
        )
    return ""


def _event_day_ts(container):
    cell = container.find_parent("td", attrs={"data-day-timestamp": True})
    if cell is not None:
        try:
            return int(cell["data-day-timestamp"])
        except (TypeError, ValueError):
            pass
    return None


def _event_course(container, course_names):
    course_ids = []
    for element in [container, *container.parents]:
        for attribute in (
            "data-courseid",
            "data-course-id",
            "data-event-courseid",
            "data-eventtype-course",
        ):
            value = element.get(attribute)
            if value and str(value).isdigit() and str(value) != "1":
                course_ids.append(str(value))
        if element.name in {"body", "html"}:
            break

    for course_id in course_ids:
        if course_id in course_names:
            return course_names[course_id]

    course_link = container.select_one("a[href*='/course/view.php']")
    if course_link:
        course_id = parse_qs(urlsplit(course_link["href"]).query).get("id", [""])[0]
        if course_id in course_names:
            return course_names[course_id]
        title = _course_title(course_link)
        if title:
            return title
    return ""


def extract_deadlines(*soups):
    deadlines_by_url = {}
    course_names = {}
    for soup in soups:
        for course in extract_courses(soup):
            course_id = parse_qs(urlsplit(course["url"]).query).get("id", [""])[0]
            if course_id:
                course_names[course_id] = course["title"]

    for soup in soups:
        for anchor in soup.find_all("a", href=True):
            href = anchor.get("href", "").strip()
            absolute_url = urljoin(f"{BASE_URL}/", href)
            parsed_url = urlsplit(absolute_url)
            if not any(
                f"/mod/{activity}/view.php" in parsed_url.path
                for activity in ("assign", "quiz")
            ):
                continue

            container = _event_container(anchor)
            title = _clean_text(anchor.get_text(" ", strip=True))
            if not title:
                title_element = container.select_one(
                    ".event-name, .activityname, .event-title, .name"
                )
                title = (
                    _clean_text(title_element.get_text(" ", strip=True))
                    if title_element
                    else ""
                )
            if not title:
                title = "Assignment" if "/assign/" in parsed_url.path else "Quiz"

            kind = "Assignment" if "/assign/" in parsed_url.path else "Quiz"
            deadline_url = urlunsplit(
                (parsed_url.scheme, parsed_url.netloc, parsed_url.path, parsed_url.query, "")
            )
            deadlines_by_url.setdefault(
                deadline_url,
                {
                    "title": title,
                    "kind": kind,
                    "date": _event_date(container),
                    "course": _event_course(container, course_names),
                    "day_ts": _event_day_ts(container),
                    "url": deadline_url,
                },
            )

    return list(deadlines_by_url.values())


def extract_student_name(*soups):
    for soup in soups:
        name_element = soup.find("span", class_="usertext")
        if name_element is None:
            name_element = soup.select_one(
                ".usermenu .userbutton, .usermenu .usertext, .userbutton .usertext"
            )
        if name_element is None:
            continue

        name = _clean_text(name_element.get_text(" ", strip=True))
        if len(name.split()) >= 4 and not name.endswith(("...", "…")):
            return name

    return DEFAULT_STUDENT_NAME


# ---------------------------------------------------------------------------
# Course categorisation
# ---------------------------------------------------------------------------
CAT_LECTURES, CAT_LABS, CAT_REFS, CAT_QBANK, CAT_EXAMS, CAT_OTHER = (
    "lectures", "labs", "references", "qbank", "exams", "other",
)
CATEGORY_LABELS = {
    CAT_LECTURES: ("Lectures", ft.Icons.SLIDESHOW_ROUNDED),
    CAT_LABS: ("Labs & Sheets", ft.Icons.SCIENCE_ROUNDED),
    CAT_REFS: ("References", ft.Icons.MENU_BOOK_ROUNDED),
    CAT_QBANK: ("Question Banks", ft.Icons.QUIZ_ROUNDED),
    CAT_EXAMS: ("Past Exams", ft.Icons.HISTORY_EDU_ROUNDED),
    CAT_OTHER: ("Other", ft.Icons.FOLDER_OPEN_ROUNDED),
}
# Checked top to bottom; the first match wins, so the most specific goes first.
# Plain words match as prefixes ("lec" -> "lecture 3", but not "electric").
# Entries starting with "re:" are regular expressions.
CATEGORY_KEYWORDS = [
    (CAT_OTHER, [r"re:(?<![a-z])grades?(?![a-z])", "score", r"re:(?<![a-z])results?(?![a-z])",
                 "follow up", "followup", "نتائج", "نتيجه", "درجات", "welcome", "ترحيب",
                 "announce", "activit"]),
    (CAT_EXAMS, ["امتحان", "exam", "midterm", "mid-term", "mid term", "final",
                 "past paper", "سنوات سابقه", "اعوام سابقه"]),
    (CAT_QBANK, ["بنك", "بنوك", "bank", "question", "اسئله", "اشئله", "mcq", "quiz",
                 "كويز"]),
    (CAT_LABS, ["سكشن", "سكاشن", "lab", "معمل", "tutorial", "tut", "sheet", "شيت",
                "تمارين", "practical", "عملي", r"re:(?<![a-z])sec\.?\s*\d"]),
    (CAT_REFS, ["مرجع", "مراجع", "reference", "book", "كتاب", "textbook", "txtbk",
                "edition", "ملخص", "ملازم"]),
    (CAT_LECTURES, ["محاضر", "lecture", "lec", "slides", "شرح", "ppt", "chapter",
                    "video", "فيديو", "mooc", r"re:(?<![a-z])ch\.?\s*\d"]),
]
SKIP_MODTYPES = {"label", "subsection", "forum", "choice", "feedback", "survey", "chat"}

def _has_keyword(norm_text, word):
    if word.startswith("re:"):
        return re.search(word[3:], norm_text) is not None
    word = normalize_text(word)
    if word.isascii():
        return re.search(r"(?<![a-z])" + re.escape(word), norm_text) is not None
    return word in norm_text


def categorize(item_name, section_name):
    """Item name wins, section title is the fallback. Unmatched -> Other."""
    for text in (item_name, section_name):
        norm = normalize_text(text)
        if not norm:
            continue
        for category, words in CATEGORY_KEYWORDS:
            if any(_has_keyword(norm, w) for w in words):
                return category
    return CAT_OTHER


# ---------------------------------------------------------------------------
# Dates / countdown
# ---------------------------------------------------------------------------
_MONTHS = {}
for _i, _name in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], start=1):
    _MONTHS[_name] = _i
    _MONTHS[_name[:3]] = _i
_DATE_RE = re.compile(
    r"(\d{1,2})\s+([A-Za-z]+)\s+(\d{4}),?\s+(\d{1,2}):(\d{2})\s*([AaPp][Mm])?"
)


def parse_moodle_datetime(text):
    """'Monday, 2 November 2026, 11:59 PM' -> datetime (device-local, naive)."""
    m = _DATE_RE.search((text or "").translate(_AR_DIGITS))
    if not m:
        return None
    day, month_name, year, hour, minute, ampm = m.groups()
    month = _MONTHS.get(month_name.lower()) or _MONTHS.get(month_name.lower()[:3])
    if not month:
        return None
    hour = int(hour)
    if ampm:
        hour = hour % 12 + (12 if ampm.lower() == "pm" else 0)
    try:
        return datetime(int(year), month, int(day), hour, int(minute))
    except ValueError:
        return None


def due_from_node(node):
    """Deadline inside a Moodle node: 'Due:' first, then 'Closes:' / 'Closed:'."""
    texts = [d.get_text(" ", strip=True) for d in node.select('[data-region="activity-dates"]')]
    texts += [r.get_text(" ", strip=True)
              for r in node.select("table.generaltable tr, .submissionstatustable tr")]
    for label in (r"\bdue(?:\s+date)?\b", r"\bclos(?:es|ed|e)\b"):
        for text in texts:
            m = re.search(label + r"\s*:?\s*(.*)", text, re.I)
            if m:
                due = parse_moodle_datetime(m.group(1))
                if due:
                    return due
    return None


def fetch_due_datetime(session, url):
    try:
        res = session.get(url, timeout=20)
        res.raise_for_status()
        return due_from_node(BeautifulSoup(res.text, "html.parser"))
    except Exception:
        return None


def resolve_deadline_dates(session, deadlines):
    """Give every deadline an exact `due` datetime (calendar day as fallback)."""

    def work(item):
        if item.get("due"):
            return  # already known from the course page
        due = fetch_due_datetime(session, item["url"])
        approx = False
        if due is None and item.get("day_ts"):
            due = datetime.fromtimestamp(item["day_ts"]) + timedelta(hours=23, minutes=59)
            approx = True
        item["due"], item["approx"] = due, approx

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(work, deadlines))
    sort_by_deadline(deadlines)


def sort_by_deadline(items):
    """Upcoming first (soonest on top), then passed ones, then undated."""
    now = datetime.now()
    items.sort(key=lambda d: (
        d.get("due") is None, bool(d.get("due") and d["due"] < now),
        d.get("due") or datetime.max))


def format_remaining(delta):
    total = int(delta.total_seconds())
    if total <= 0:
        return "Deadline passed"
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    prefix = f"{days}d " if days else ""
    return f"{prefix}{hours:02d}h {minutes:02d}m {seconds:02d}s left"


# ---------------------------------------------------------------------------
# Deep course scraping
# ---------------------------------------------------------------------------
def extract_course_content(soup, course_title):
    """Parse /course/view.php into categorised materials + dated tasks."""
    materials = {key: [] for key in CATEGORY_LABELS}
    tasks, seen_urls, seen_names = [], set(), set()

    for activity in soup.select("li.activity"):
        modtype = next((c[8:] for c in activity.get("class", []) if c.startswith("modtype_")), "")
        if modtype in SKIP_MODTYPES:
            continue
        link = activity.select_one(".activityname a[href], a.aalink[href]")
        if link is None:
            continue
        url = urljoin(f"{BASE_URL}/", link["href"].strip())
        name = _visible_anchor_text(link)
        if not name or url in seen_urls:
            continue
        seen_urls.add(url)

        # Nearest section: delegated sub-sections (Moodle 4.5) nest inside others.
        section = activity.find_parent("li", class_="section")
        section_name = ""
        if section is not None:
            section_name = _clean_text(section.get("data-sectionname", ""))
            if not section_name:
                heading = section.select_one(".sectionname, h3, h4")
                section_name = _clean_text(heading.get_text(" ", strip=True)) if heading else ""

        if modtype in ("assign", "quiz"):
            tasks.append({
                "title": name,
                "kind": "Assignment" if modtype == "assign" else "Quiz",
                "course": course_title,
                "url": url,
                "due": due_from_node(activity),
                "approx": False,
                "date": "",
                "day_ts": None,
            })
            continue

        category = categorize(name, section_name)
        key = (normalize_text(name), category)
        if key in seen_names:
            continue  # same file listed twice (e.g. inside a sub-section and the parent)
        seen_names.add(key)
        badge = activity.select_one(".activitybadge")
        materials[category].append({
            "name": name,
            "url": url,
            "modtype": modtype,
            "kind": {"folder": "folder", "url": "link", "page": "page"}.get(modtype, "file"),
            "section": section_name,
            "badge": _clean_text(badge.get_text(" ", strip=True)) if badge else "",
        })
    sort_by_deadline(tasks)
    return {"materials": materials, "tasks": tasks}


def fetch_folder_files(session, url):
    """List the files inside a Moodle folder activity."""
    res = session.get(url, timeout=30)
    res.raise_for_status()
    soup = BeautifulSoup(res.text, "html.parser")
    files, seen = [], set()
    for a in soup.select('a[href*="pluginfile.php"]'):
        href = urljoin(f"{BASE_URL}/", a["href"])
        name = _clean_text(a.get_text(" ", strip=True))
        if name and href not in seen:
            seen.add(href)
            files.append({"name": name, "url": href})
    return files


def fetch_page_text(session, url):
    """Plain text of a Moodle 'Page' activity."""
    res = session.get(url, timeout=30)
    res.raise_for_status()
    soup = BeautifulSoup(res.text, "html.parser")
    box = soup.select_one("div.box.generalbox, [role='main'] .no-overflow, [role='main']")
    return box.get_text("\n", strip=True) if box else ""


def resolve_external_link(session, url):
    """A Moodle 'URL' activity -> the real external address (YouTube, etc.)."""
    res = session.get(url, timeout=30, allow_redirects=False)
    location = res.headers.get("Location")
    if location:
        return urljoin(url, location)
    soup = BeautifulSoup(res.text, "html.parser")
    for a in soup.select(".urlworkaround a[href], [role='main'] a[href^='http']"):
        return a["href"]
    return url


def _safe_filename(name):
    name = re.sub(r'[\\/:*?"<>|\r\n]+', "_", name).strip() or "file"
    return name[:150]


def download_moodle_file(session, url, dest_dir, max_bytes=None):
    """Download a file/resource using the logged-in session. Returns the saved path."""
    os.makedirs(dest_dir, exist_ok=True)
    res = session.get(url, stream=True, timeout=60)
    res.raise_for_status()
    if "text/html" in res.headers.get("Content-Type", ""):
        # The resource is shown on a Moodle page: find the real file link on it.
        soup = BeautifulSoup(res.text, "html.parser")
        target = soup.select_one(
            'a[href*="pluginfile.php"], object[data*="pluginfile.php"], '
            'iframe[src*="pluginfile.php"], embed[src*="pluginfile.php"]'
        )
        link = target and (target.get("href") or target.get("data") or target.get("src"))
        if not link:
            raise RuntimeError("No downloadable file found on this page.")
        res = session.get(urljoin(url, link), stream=True, timeout=60)
        res.raise_for_status()
    declared = int(res.headers.get("Content-Length", 0) or 0)
    if max_bytes and declared > max_bytes:
        raise FileTooLarge(f"This file is too large to share (limit {max_bytes / 1048576:g} MB).")
    disposition = res.headers.get("Content-Disposition", "")
    m = re.search(r"filename\*=UTF-8''([^;]+)", disposition) or re.search(
        r'filename="?([^";]+)"?', disposition)
    name = unquote(m.group(1)) if m else unquote(urlsplit(res.url).path.rsplit("/", 1)[-1])
    path = os.path.join(dest_dir, _safe_filename(name))
    written = 0
    try:
        with open(path, "wb") as f:
            for chunk in res.iter_content(65536):
                written += len(chunk)
                if max_bytes and written > max_bytes:
                    raise FileTooLarge(f"This file is too large to share (limit {max_bytes / 1048576:g} MB).")
                f.write(chunk)
    except FileTooLarge:
        try:
            os.remove(path)
        except OSError:
            pass
        raise
    return path


# ---------------------------------------------------------------------------
# Offline cache + change detection (one JSON file per user + course)
# ---------------------------------------------------------------------------
NEW_FOR = timedelta(days=3)  # how long an item keeps its NEW badge

def _cache_file(username, course_url):
    course_id = parse_qs(urlsplit(course_url).query).get("id", ["x"])[0]
    safe_user = re.sub(r"[^A-Za-z0-9]", "_", username or "user")
    return os.path.join(STORE_DIR, f"cache_{safe_user}_{course_id}.json")


def load_course_cache(username, course_url):
    try:
        with open(_cache_file(username, course_url), encoding="utf-8") as f:
            data = json.load(f)
        tasks = [{**t, "due": datetime.fromisoformat(t["due"]) if t["due"] else None}
                 for t in data["tasks"]]
        materials = {key: data["materials"].get(key, []) for key in CATEGORY_LABELS}
        return {"materials": materials, "tasks": tasks,
                "saved": datetime.fromisoformat(data["saved"]),
                "first_seen": data.get("first_seen", {}),
                "opened": data.get("opened", [])}
    except Exception:
        return None


def update_course_cache(username, course_url, content, previous):
    """Save fresh content and return the items that were not there last time.

    `previous` is the cache loaded before this scrape (or None). The very first
    scrape of a course is only a baseline, so nothing is reported as new then.
    """
    now = datetime.now().isoformat()
    baseline = previous is None or not previous.get("first_seen")
    first_seen = {} if baseline else dict(previous["first_seen"])
    opened = [] if previous is None else list(previous.get("opened", []))
    new_items = []

    def register(url, title, where):
        if url in first_seen:
            return
        first_seen[url] = "" if baseline else now
        if not baseline:
            new_items.append({"title": title, "where": where, "url": url})

    for category, items in content["materials"].items():
        for item in items:
            register(item["url"], item["name"], CATEGORY_LABELS[category][0])
    for task in content["tasks"]:
        register(task["url"], task["title"], "Assignments")

    content["first_seen"], content["opened"] = first_seen, opened
    data = {
        "saved": now,
        "materials": content["materials"],
        "tasks": [{**t, "due": t["due"].isoformat() if t["due"] else None}
                  for t in content["tasks"]],
        "first_seen": first_seen,
        "opened": opened,
    }
    try:
        with open(_cache_file(username, course_url), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except OSError:
        pass
    return new_items


def is_new(content, url):
    stamp = (content.get("first_seen") or {}).get(url)
    if not stamp or url in (content.get("opened") or []):
        return False
    try:
        return datetime.fromisoformat(stamp) > datetime.now() - NEW_FOR
    except ValueError:
        return False


def mark_opened(username, course_url, item_url, content=None):
    """The student looked at the item: drop its NEW badge for good."""
    if content is not None and item_url not in content.setdefault("opened", []):
        content["opened"].append(item_url)
    path = _cache_file(username, course_url)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if item_url not in data.setdefault("opened", []):
            data["opened"].append(item_url)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
    except Exception:
        pass


def collect_recent_items(username, courses, limit=8):
    """Newest not-yet-opened items across all courses (for the dashboard)."""
    found = []
    for course in courses:
        cache = load_course_cache(username, course["url"])
        if not cache:
            continue
        entries = [(CATEGORY_LABELS[cat][0], i["name"], i["url"])
                   for cat, items in cache["materials"].items() for i in items]
        entries += [("Assignments", t["title"], t["url"]) for t in cache["tasks"]]
        for where, title, url in entries:
            if is_new(cache, url):
                found.append({"title": title, "where": where, "course": course,
                              "when": cache["first_seen"][url]})
    found.sort(key=lambda x: x["when"], reverse=True)
    return found[:limit]


def parse_course_page(res):
    """Soup of a course page, or an error if Moodle sent us to the login page."""
    soup = BeautifulSoup(res.text, "html.parser")
    if "login/index.php" in res.url or soup.select_one("li.section") is None:
        raise RuntimeError("Moodle session expired. Please sign in again.")
    return soup


_TITLE_SUFFIX_RE = re.compile(
    r"\s+(is due|is closing|closes|opens|is opened|is open)$", re.I)


def clean_event_title(title):
    """'Assignment 3 is due' -> 'Assignment 3'."""
    return _TITLE_SUFFIX_RE.sub("", title or "").strip() or title


def prefetch_courses(session, username, courses):
    """Read every course page once.

    Refreshes the offline cache and returns ({url: task}, [new items]).
    """

    def work(course):
        try:
            previous = load_course_cache(username, course["url"])
            res = session.get(course["url"], timeout=30)
            res.raise_for_status()
            content = extract_course_content(parse_course_page(res), course["title"])
            new_items = update_course_cache(username, course["url"], content, previous)
            for item in new_items:
                item["course"] = course["title"]
            return content["tasks"], new_items
        except Exception:
            return [], []

    tasks_by_url, all_new = {}, []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for tasks, new_items in pool.map(work, courses):
            all_new += new_items
            for task in tasks:
                tasks_by_url[task["url"]] = task
    return tasks_by_url, all_new


def merge_deadlines(deadlines, course_tasks):
    """Calendar deadlines + the complete task list read from the course pages."""
    by_url = {d["url"]: d for d in deadlines}
    for d in deadlines:
        d["title"] = clean_event_title(d["title"])
    for url, task in course_tasks.items():
        existing = by_url.get(url)
        if existing is None:
            deadlines.append(dict(task))
            continue
        existing.update(title=task["title"], course=task["course"], kind=task["kind"])
        if task["due"]:
            existing.update(due=task["due"], approx=False)
    sort_by_deadline(deadlines)



# ---------------------------------------------------------------------------
# Calendar helpers (weeks start on Sunday, like the design)
# ---------------------------------------------------------------------------
def week_start(day):
    return day - timedelta(days=(day.weekday() + 1) % 7)


def month_grid(any_day_in_month):
    """42 dates (6 weeks) covering the month of `any_day_in_month`."""
    first = any_day_in_month.replace(day=1)
    start = week_start(first)
    return [start + timedelta(days=i) for i in range(42)]


def shift_month(day, delta):
    index = day.year * 12 + (day.month - 1) + delta
    return date(index // 12, index % 12 + 1, 1)


# ---------------------------------------------------------------------------
# Google Calendar: add-event link + .ics export (works without any API keys)
# ---------------------------------------------------------------------------
def _stamp(dt):
    return dt.strftime("%Y%m%dT%H%M%S")


def gcal_template_url(task):
    due = task["due"]
    params = {
        "action": "TEMPLATE",
        "text": f"{task['title']} ({english_course_title(task.get('course', ''))})",
        "dates": f"{_stamp(due)}/{_stamp(due + timedelta(minutes=15))}",
        "details": f"Deadline from Arcturus (Moodle).\n{task['url']}" if task["url"].startswith("http")
        else "Reminder from Arcturus.",
    }
    return "https://calendar.google.com/calendar/render?" + "&".join(
        f"{k}={quote(str(v), safe='')}" for k, v in params.items())


def _ics_escape(text):
    return (text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r", "").replace("\n", "\\n"))


def _ics_fold(line):
    out, chunk = [], line
    while len(chunk) > 72:
        out.append(chunk[:72])
        chunk = " " + chunk[72:]
    out.append(chunk)
    return "\r\n".join(out)


def build_ics(items, offsets_for):
    """iCalendar text for tasks that have a due date. `offsets_for(task)` -> hours."""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//EAEAT Arcturus//Deadlines//EN",
             "CALSCALE:GREGORIAN", "X-WR-CALNAME:Arcturus deadlines"]
    for task in items:
        due = task.get("due")
        if not due:
            continue
        uid = hashlib.sha1(task["url"].encode("utf-8")).hexdigest() + "@arcturus"
        lines += [
            "BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}",
            f"DTSTART:{_stamp(due)}", f"DTEND:{_stamp(due + timedelta(minutes=15))}",
            "SUMMARY:" + _ics_escape(f"{task['title']} ({english_course_title(task.get('course', ''))})"),
            "DESCRIPTION:" + _ics_escape(task["url"] if task["url"].startswith("http") else "Arcturus reminder"),
        ]
        for hours in (offsets_for(task) or [24]):
            lines += ["BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:Deadline",
                      f"TRIGGER:-PT{int(hours * 60)}M", "END:VALARM"]
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_ics_fold(l) for l in lines) + "\r\n"



# ---------------------------------------------------------------------------
# FEATURE 1 — Authenticated file proxy (so peers can download without Moodle cookies)
# ---------------------------------------------------------------------------
class FileTooLarge(Exception):
    pass


class MoodleFileProxy:
    """Lets a visitor of the shared (ngrok) website download Moodle files.

    The problem: a Moodle file link only works for a browser that holds a Moodle login
    cookie. The visitor's browser has none, so it is bounced to the Moodle login page.

    How the proxy solves it (the three steps):

    1. FETCH   – The visiting student's OWN logged-in `requests.Session` (created when
                 that student signed in to this app and kept on the server – never the
                 host's session) streams the file from Moodle into a fresh, random
                 folder. Moodle cookies never leave the server. The size is capped.
    2. PUBLISH – Flet's built-in web server serves everything under `assets/`, so the
                 file is immediately reachable at /downloads/<token>/<name>. The token
                 is 128 bits of randomness (unguessable) and the folder is deleted after
                 WEB_LINK_LIFETIME or when the visitor closes the tab.
    3. HAND OFF – The UI shows a real link button (a fresh tap, so browsers never block
                 it) that points to that URL. The visitor's browser now downloads the
                 file from OUR server, which needs no Moodle login at all.
    """

    MAX_BYTES = 150 * 1024 * 1024

    def __init__(self, session_provider):
        self._session = session_provider  # returns the visitor's current Session
        self._tokens = []

    def _track(self, token):
        self._tokens.append(token)

    def fetch_and_publish(self, moodle_url):
        """Steps 1 + 2. Returns (public_url_path, file_name)."""
        token, folder = new_web_download_dir()
        try:
            path = download_moodle_file(  # step 1: stream Moodle -> server folder
                self._session(), moodle_url, folder, max_bytes=self.MAX_BYTES)
        except Exception:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        self._track(token)  # step 2: the folder is inside assets/, i.e. already served
        name = os.path.basename(path)
        return f"/downloads/{token}/{quote(name)}", name

    def publish_text(self, name, text):
        """Steps 2 for a file we generate ourselves (e.g. the calendar .ics)."""
        token, folder = new_web_download_dir()
        with open(os.path.join(folder, name), "w", encoding="utf-8", newline="") as f:
            f.write(text)
        self._track(token)
        return f"/downloads/{token}/{quote(name)}", name

    def close(self):
        """Visitor left: delete everything we published for them."""
        for token in self._tokens:
            shutil.rmtree(os.path.join(WEB_DOWNLOADS_DIR, token), ignore_errors=True)
        self._tokens.clear()


def fetch_activity_details(session, url):
    """Description text + attached files of an assignment / quiz page."""
    res = session.get(url, timeout=30)
    res.raise_for_status()
    soup = BeautifulSoup(res.text, "html.parser")
    intro = soup.select_one("#intro, .activity-description, [data-region='activity-description']")
    box = intro or soup.select_one("[role='main']")
    text = box.get_text("\n", strip=True) if box else ""
    files, seen = [], set()
    for a in soup.select('a[href*="pluginfile.php"]'):
        href = urljoin(f"{BASE_URL}/", a["href"])
        name = _clean_text(a.get_text(" ", strip=True))
        if name and href not in seen:
            seen.add(href)
            files.append({"name": name, "url": href})
    return {"text": text[:3000], "files": files}


