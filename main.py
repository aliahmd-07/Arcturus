import asyncio
import base64
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit, urlunsplit

import flet as ft
import requests
from bs4 import BeautifulSoup

try:  # optional: encrypted storage for 'Remember me'
    from flet_secure_storage import SecureStorage
except ImportError:  # pragma: no cover
    SecureStorage = None

BASE_URL = "https://eaeatlms.mans.edu.eg/moodle2027"
LOGIN_URL = f"{BASE_URL}/login/index.php"
DEFAULT_STUDENT_NAME = "Student"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STORE_DIR = os.environ.get("FLET_APP_STORAGE_DATA") or BASE_DIR
TEMP_DIR = os.environ.get("FLET_APP_STORAGE_TEMP") or STORE_DIR

# When the app runs as a website (e.g. shared through ngrok) files cannot be saved on
# the visitor's device by the server. They are placed in the web-served assets folder
# under an unguessable address and handed to the visitor's browser instead.
ASSETS_DIR = os.path.join(BASE_DIR, "assets")
WEB_DOWNLOADS_DIR = os.path.join(ASSETS_DIR, "downloads")
WEB_LINK_LIFETIME = timedelta(minutes=30)
try:
    os.makedirs(WEB_DOWNLOADS_DIR, exist_ok=True)
except OSError:
    WEB_DOWNLOADS_DIR = os.path.join(TEMP_DIR, "downloads")
    os.makedirs(WEB_DOWNLOADS_DIR, exist_ok=True)
UPLOAD_DIR = os.path.join(TEMP_DIR, "uploads")  # temporary screenshots
os.makedirs(UPLOAD_DIR, exist_ok=True)


def new_web_download_dir():
    """Fresh random folder inside the served assets; also deletes expired ones."""
    now = time.time()
    for name in os.listdir(WEB_DOWNLOADS_DIR):
        old = os.path.join(WEB_DOWNLOADS_DIR, name)
        try:
            if now - os.path.getmtime(old) > WEB_LINK_LIFETIME.total_seconds():
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass
    token = uuid.uuid4().hex
    folder = os.path.join(WEB_DOWNLOADS_DIR, token)
    os.makedirs(folder, exist_ok=True)
    return token, folder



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
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def normalize_text(text):
    text = (text or "").lower().translate(_AR_DIGITS)
    text = re.sub(r"[\u064B-\u065F\u0640]", "", text)  # tashkeel / tatweel
    text = re.sub("[أإآ]", "ا", text)
    return text.replace("ة", "ه").replace("ى", "ي")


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


def urgency_color(delta):
    if delta.total_seconds() <= 0:
        return ICE_SKY
    if delta < timedelta(days=1):
        return ICE_CYAN
    if delta < timedelta(days=3):
        return ICE_STEEL
    return ICE_SKY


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
REFRESH_MINUTES = 10  # automatic check for new content while the app is open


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
# Reminders (JSON file, survives restarts)
# ---------------------------------------------------------------------------
REMINDERS_FILE = os.path.join(STORE_DIR, "reminders.json")


class ReminderStore:
    """{key: {title, due, offsets: [hours], fired: [hours]}}

    Several visitors can use one server, so every operation re-reads the file first
    and writes it back atomically; nobody overwrites anybody else's reminders.
    """

    _lock = threading.Lock()

    def __init__(self, path=REMINDERS_FILE):
        self.path = path

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save(self, data):
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except OSError:
            pass

    @property
    def data(self):
        return self._load()

    def get_offsets(self, key):
        with self._lock:
            return list(self._load().get(key, {}).get("offsets", []))

    def set_offsets(self, key, title, due, offsets):
        with self._lock:
            data = self._load()
            if not offsets:
                data.pop(key, None)
            else:
                now = datetime.now()
                # moments that already passed are marked fired so they stay silent
                fired = [h for h in offsets if due - timedelta(hours=h) <= now]
                data[key] = {"title": title, "due": due.isoformat(),
                             "offsets": sorted(offsets), "fired": fired}
            self._save(data)

    def pop_due(self, prefix):
        out, now = [], datetime.now()
        with self._lock:
            data = self._load()
            for key, item in data.items():
                if not key.startswith(prefix):
                    continue
                due = datetime.fromisoformat(item["due"])
                if due <= now:
                    continue
                for hours in item["offsets"]:
                    if hours not in item["fired"] and due - timedelta(hours=hours) <= now:
                        item["fired"].append(hours)
                        out.append((item["title"], hours, due))
            if out:
                self._save(data)
        return out


def describe_offset(hours):
    if hours >= 24 and float(hours) % 24 == 0:
        days = int(hours // 24)
        return "1 day before" if days == 1 else f"{days} days before"
    return f"{hours:g} h before"


def parse_custom_offsets(text):
    """'6, 12, 1.5d' -> [6.0, 12.0, 36.0] hours."""
    values = []
    for number, unit in re.findall(
        r"(\d+(?:\.\d+)?)\s*([dh]?)", (text or "").translate(_AR_DIGITS).lower()
    ):
        hours = float(number) * (24 if unit == "d" else 1)
        if 0 < hours <= 24 * 60:
            values.append(int(hours) if hours == int(hours) else hours)
    return values



# ---------------------------------------------------------------------------
# Arctic Ice Glassmorphism theme: fonts, strict 5-color palette
# ---------------------------------------------------------------------------
FONT_FILES = {
    "Syne-ExtraBold": "fonts/Syne-ExtraBold.ttf",      # display / titles / digits
    "Syne-Bold": "fonts/Syne-Bold.ttf",
    "Jakarta-Medium": "fonts/Jakarta-Medium.ttf",      # body
    "Jakarta-Bold": "fonts/Jakarta-Bold.ttf",          # labels / buttons
    "Jakarta-ExtraBold": "fonts/Jakarta-ExtraBold.ttf",
}
F_DISPLAY, F_DISPLAY_2 = "Syne-ExtraBold", "Syne-Bold"
F_BODY, F_BODY_B, F_BODY_X = "Jakarta-Medium", "Jakarta-Bold", "Jakarta-ExtraBold"

# Locked 5-color Arctic Ice palette (DESIGN.md)
ICE_OBSIDIAN = "#021024"   # Midnight Obsidian (Dark base / Light primary ink)
ICE_NAVY = "#052659"       # Deep Navy (Dark glass surface / Ambient radial glow)
ICE_STEEL = "#5483B3"      # Steel Blue (Glass borders / Secondary controls)
ICE_SKY = "#7DA0CA"        # Sky Periwinkle (Muted labels / Progress tracks / Icons)
ICE_CYAN = "#C1E8FF"       # Ice Neon Cyan (Primary dark text / Active pills / Neon glow)

INK = ICE_OBSIDIAN
ACCENTS = {
    "cyan": ICE_CYAN,
    "sky": ICE_SKY,
    "steel": ICE_STEEL,
    "navy": ICE_NAVY,
}


def rgba(color, alpha):
    return ft.Colors.with_opacity(alpha, color)


def contrast_ink(bg_color):
    return ICE_OBSIDIAN if bg_color in (ICE_CYAN, ICE_SKY) else ICE_CYAN


PALETTES = {
    "dark": {
        "is_dark": True,
        "outer": ICE_OBSIDIAN,
        "bg": ICE_OBSIDIAN,
        "surface": rgba(ICE_NAVY, 0.45),
        "surface_strong": rgba(ICE_NAVY, 0.78),
        "surface_soft": rgba(ICE_STEEL, 0.16),
        "line": rgba(ICE_SKY, 0.25),
        "line_strong": rgba(ICE_STEEL, 0.55),
        "text": ICE_CYAN,
        "text_body": ICE_CYAN,
        "muted": ICE_SKY,
        "accent": ICE_CYAN,
        "accent_ink": ICE_OBSIDIAN,
        "secondary": ICE_STEEL,
        "glow": ICE_CYAN,
        "blob_a": rgba(ICE_NAVY, 0.25),
        "blob_b": rgba(ICE_STEEL, 0.25),
        "card_shadow": rgba(ICE_OBSIDIAN, 0.35),
        "status_alert": ICE_CYAN,
    },
    "light": {
        "is_dark": False,
        "outer": ICE_SKY,
        "bg": ICE_CYAN,
        "surface": rgba(ICE_CYAN, 0.68),
        "surface_strong": rgba(ICE_CYAN, 0.92),
        "surface_soft": rgba(ICE_SKY, 0.22),
        "line": rgba(ICE_STEEL, 0.48),
        "line_strong": ICE_STEEL,
        "text": ICE_OBSIDIAN,
        "text_body": ICE_NAVY,
        "muted": ICE_STEEL,
        "accent": ICE_NAVY,
        "accent_ink": ICE_CYAN,
        "secondary": ICE_STEEL,
        "glow": ICE_STEEL,
        "blob_a": rgba(ICE_SKY, 0.25),
        "blob_b": rgba(ICE_STEEL, 0.22),
        "card_shadow": rgba(ICE_NAVY, 0.10),
        "status_alert": ICE_NAVY,
    },
}


# ---------------------------------------------------------------------------
# English course names + doodle logos
# ---------------------------------------------------------------------------
# Course code -> short English name. Add your own in course_names.json
# (same folder as reminders.json), e.g. {"ENG 041117": "Dynamics"}.
COURSE_CODE_NAMES = {
    "ENG 031117": "Statics",
    "ENG 033117": "Engineering Drawing",
    "BAS 011117": "Math 1",
    "BAS 023117": "Chemistry",
    "BAS 021117": "Physics 1",
    "GEN 011117": "English",
}
# Arabic words (already normalised: no diacritics, alef/taa-marbuta folded)
ARABIC_COURSE_WORDS = [
    ("استاتيكا", "Statics"), ("ديناميكا", "Dynamics"), ("رسم", "Engineering Drawing"),
    ("رياضيات", "Math"), ("تفاضل", "Calculus"), ("تكامل", "Calculus"), ("جبر", "Algebra"),
    ("احصاء", "Statistics"), ("احتمالات", "Probability"), ("كيمياء", "Chemistry"),
    ("فيزياء", "Physics"), ("انجليزيه", "English"), ("لغه", "English"),
    ("ميكانيكا", "Mechanics"), ("مقاومه", "Strength of Materials"), ("كهرب", "Electricity"),
    ("دوائر", "Circuits"), ("برمجه", "Programming"), ("حاسب", "Computing"),
    ("خرسانه", "Concrete"), ("مساحه", "Surveying"), ("ترموديناميك", "Thermodynamics"),
    ("هيدروليكا", "Hydraulics"), ("موائع", "Fluid Mechanics"), ("انتاج", "Production"),
]
_CODE_RE = re.compile(r"\b([A-Za-z]{3})\s*(\d{6})\b")


def _course_name_overrides():
    try:
        with open(os.path.join(STORE_DIR, "course_names.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def course_code(title):
    m = _CODE_RE.search(title or "")
    return f"{m.group(1).upper()} {m.group(2)}" if m else ""


def english_course_title(title):
    """'فيزياء 1_BAS 021117_28_261' -> 'Physics 1'."""
    title = title or ""
    code = course_code(title)
    overrides = _course_name_overrides()
    for key in (title, code):
        if key and overrides.get(key):
            return overrides[key]
    if code in COURSE_CODE_NAMES:
        return COURSE_CODE_NAMES[code]
    head = title.split("_")[0]
    norm = normalize_text(head)
    for arabic, english in ARABIC_COURSE_WORDS:
        if arabic in norm:
            number = re.search(r"\d+", head)
            return f"{english} {number.group()}" if number and not english[-1].isdigit() else english
    latin = re.sub(r"[^\x00-\x7F]+", "", head).strip(" _-")
    return latin or code or "Course"


# keyword (in the English name) -> doodle file
COURSE_DOODLES = [
    ("static", "truss"), ("dynamic", "gear"), ("draw", "pencil"), ("math", "calculator"),
    ("calcul", "calculator"), ("algebra", "calculator"), ("stat", "chart"), ("probab", "chart"),
    ("chem", "flask"), ("phys", "atom"), ("english", "speech"), ("lang", "speech"),
    ("program", "laptop"), ("comput", "laptop"), ("elect", "bolt"), ("circuit", "bolt"),
]
DOODLE_TINTS = [ICE_CYAN, ICE_SKY, ICE_STEEL, ICE_NAVY]


def course_doodle(english_name):
    low = (english_name or "").lower()
    for keyword, doodle in COURSE_DOODLES:
        if keyword in low:
            return f"doodles/{doodle}.svg"
    return "doodles/book.svg"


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
            "BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{datetime.utcnow():%Y%m%dT%H%M%SZ}",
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
# Per-user settings and custom (university) reminders
# ---------------------------------------------------------------------------
class _JsonFile:
    _lock = threading.Lock()

    def __init__(self, path):
        self.path = path

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _save(self, data):
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except OSError:
            pass


class SettingsStore(_JsonFile):
    DEFAULTS = {
        "avatar": "boy",
        "accent": "cyan",
        "dark": True,
        "motion": True,
        "gemini_api_key": "",
        "gemini_model": "",
    }

    def __init__(self, path=None):
        super().__init__(path or os.path.join(STORE_DIR, "settings.json"))

    def get(self, user):
        with self._lock:
            return {**self.DEFAULTS, **self._load().get(user, {})}

    def update(self, user, **values):
        with self._lock:
            data = self._load()
            data[user] = {**self.DEFAULTS, **data.get(user, {}), **values}
            self._save(data)


class TaskProgressStore(_JsonFile):
    """Per-student completed task URLs for the Overview Academic Progress card."""

    def __init__(self, path=None):
        super().__init__(path or os.path.join(STORE_DIR, "task_progress.json"))

    def completed_urls(self, user):
        if not user:
            return set()
        with self._lock:
            return set(self._load().get(user, []))

    def is_done(self, user, url):
        return url in self.completed_urls(user)

    def toggle(self, user, url):
        if not user:
            return False
        with self._lock:
            data = self._load()
            done = set(data.get(user, []))
            if url in done:
                done.remove(url)
                state = False
            else:
                done.add(url)
                state = True
            data[user] = sorted(done)
            self._save(data)
            return state


class CustomEventStore(_JsonFile):
    """The student's own reminders (exams, meetings...) shown next to Moodle deadlines."""

    def __init__(self, path=None):
        super().__init__(path or os.path.join(STORE_DIR, "custom_events.json"))

    def list(self, user):
        with self._lock:
            raw = self._load().get(user, [])
        tasks = []
        for item in raw:
            try:
                due = datetime.fromisoformat(item["due"])
            except (KeyError, ValueError):
                continue
            tasks.append({"title": item["title"], "kind": "Reminder", "course": "My reminder",
                          "url": f"custom:{item['id']}", "due": due, "approx": False,
                          "date": "", "day_ts": None, "custom": True})
        return tasks

    def add(self, user, title, due):
        with self._lock:
            data = self._load()
            data.setdefault(user, []).append(
                {"id": uuid.uuid4().hex[:10], "title": title, "due": due.isoformat()})
            self._save(data)

    def delete(self, user, url):
        event_id = url.split(":", 1)[-1]
        with self._lock:
            data = self._load()
            data[user] = [e for e in data.get(user, []) if e["id"] != event_id]
            self._save(data)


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


# ---------------------------------------------------------------------------
# FEATURE 2 — Schedule: parsing (Vision / OCR), colours, breaks, storage
# ---------------------------------------------------------------------------
SCHEDULE_VIEWS = [("weekly", "Day-to-Day"), ("midterm", "Midterm"), ("final", "Final")]
DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
_DAY_WORDS = {
    "sunday": 0, "sun": 0, "الاحد": 0, "monday": 1, "mon": 1, "الاثنين": 1, "الاتنين": 1,
    "tuesday": 2, "tue": 2, "tues": 2, "الثلاثاء": 2, "wednesday": 3, "wed": 3, "الاربعاء": 3,
    "thursday": 4, "thu": 4, "thur": 4, "thurs": 4, "الخميس": 4, "friday": 5, "fri": 5,
    "الجمعه": 5, "saturday": 6, "sat": 6, "السبت": 6,
}
MIN_BREAK_MINUTES = 10
MAX_IMAGE_BYTES = 8 * 1024 * 1024
GEMINI_API_BASE = os.environ.get("GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta")
# Override with the GEMINI_MODEL env variable or Profile setting if needed.
GEMINI_DEFAULT_MODEL = "gemini-3-flash-preview"
GEMINI_FALLBACK_MODELS = (
    "gemini-3.1-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-flash-lite-latest",
)
_RETIRED_GEMINI_MODELS = {"gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-flash-latest"}


def _gemini_post(body, key, model=None, timeout=(5, 18)):
    """POST to Gemini generateContent with fast retry + automatic model fallback on 404/429/5xx/timeout."""
    primary = (model or os.environ.get("GEMINI_MODEL", "") or GEMINI_DEFAULT_MODEL).strip()
    if primary in _RETIRED_GEMINI_MODELS:
        primary = GEMINI_DEFAULT_MODEL
    candidates = [primary] + [m for m in GEMINI_FALLBACK_MODELS if m != primary]
    headers = {"x-goog-api-key": key, "Content-Type": "application/json"}
    res, used_model, last_error = None, primary, None
    first_bad_res, first_bad_model = None, primary
    for cand in candidates:
        used_model = cand
        url = f"{GEMINI_API_BASE}/models/{cand}:generateContent"
        cand_res = None
        for attempt in range(2):
            try:
                cand_res = requests.post(url, headers=headers, json=body, timeout=timeout)
                if cand_res.status_code not in (500, 502, 503, 504) or attempt == 1:
                    break
            except requests.RequestException as ex:
                last_error = ex
                if attempt == 1:
                    cand_res = None
                    break
            time.sleep(0.35 + random.uniform(0.05, 0.25))
        if cand_res is not None:
            res = cand_res
            if cand_res.status_code in (400, 401, 403) or cand_res.status_code < 400:
                return cand_res, cand
            if first_bad_res is None:
                first_bad_res, first_bad_model = cand_res, cand
    if first_bad_res is not None:
        return first_bad_res, first_bad_model
    if res is None and last_error is not None:
        raise last_error
    return res, used_model

SUBJECT_PALETTE = [ICE_CYAN, ICE_SKY, ICE_STEEL, ICE_NAVY]
SUBJECT_KEYWORD_COLORS = [
    ("english", ICE_CYAN), ("math", ICE_SKY), ("physic", ICE_STEEL), ("chem", ICE_NAVY),
    ("static", ICE_CYAN), ("draw", ICE_SKY), ("dynamic", ICE_STEEL), ("statist", ICE_NAVY),
]


class ScheduleParserError(Exception):
    """The image could not be read (bad key, quota, unreadable picture...)."""


class ScheduleParserUnavailable(ScheduleParserError):
    """Neither Gemini (API key) nor a local OCR engine is installed."""


def normalize_day(value):
    norm = normalize_text(str(value or "")).strip(" .,:;-()[]")
    if norm in _DAY_WORDS:
        return DAYS[_DAY_WORDS[norm]]
    for word, index in _DAY_WORDS.items():
        if len(word) > 3 and word in norm:
            return DAYS[index]
    return None


def find_day_in_line(line):
    """Weekday mentioned anywhere in a text line (whole words only)."""
    norm = normalize_text(line)
    for word, index in sorted(_DAY_WORDS.items(), key=lambda kv: -len(kv[0])):
        pattern = (r"(?<![a-z])" + re.escape(word) + r"(?![a-z])") if word.isascii() else re.escape(word)
        if re.search(pattern, norm):
            return DAYS[index], pattern
    return None, None


_TIME_RE = re.compile(r"(\d{1,2})\s*[:.]\s*(\d{2})\s*([ap]\.?\s?m\.?|ص|م)?", re.I)
_HOUR_ONLY_RE = re.compile(r"^\s*(\d{1,2})\s*([ap]\.?\s?m\.?|ص|م)?\s*$", re.I)


def parse_time(value):
    """'8:30 AM' / '14.00' / '9' / '٠٨:٣٠' -> '08:30' (24h) or None."""
    text = str(value or "").translate(_AR_DIGITS).strip()
    if not text:
        return None
    m = _TIME_RE.search(text)
    if m:
        hour, minute, marker = int(m.group(1)), int(m.group(2)), m.group(3)
    else:
        m = _HOUR_ONLY_RE.match(text)
        if not m:
            return None
        hour, minute, marker = int(m.group(1)), 0, m.group(2)
    if marker:
        pm = marker.lower().replace(".", "").replace(" ", "") in ("pm", "م")
        hour = hour % 12 + (12 if pm else 0)
    if 0 <= hour < 24 and 0 <= minute < 60:
        return f"{hour:02d}:{minute:02d}"
    return None


def _parse_schedule_date(value):
    """Accept YYYY-MM-DD, DD/MM/YYYY, DD-MM-YYYY, YYYY/MM/DD, or D Mon YYYY -> date or None."""
    raw = str(value or "").translate(_AR_DIGITS).strip()
    if not raw:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%d %b %Y", "%d %B %Y", "%d/%m/%y", "%d-%m-%y"):
        try:
            return datetime.strptime(raw[:20], fmt).date()
        except ValueError:
            pass
    try:
        return datetime.strptime(raw[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def to_minutes(hhmm):
    return int(hhmm[:2]) * 60 + int(hhmm[3:])


def fmt_time(hhmm):
    hour, minute = int(hhmm[:2]), int(hhmm[3:])
    return f"{hour % 12 or 12}:{minute:02d} {'PM' if hour >= 12 else 'AM'}"


def normalize_category(value, hint=None):
    low = normalize_text(str(value or ""))
    if any(k in low for k in ("final", "نهائي", "نهايه")):
        return "final"
    if any(k in low for k in ("mid", "ميد", "نصف", "منتصف")):
        return "midterm"
    if any(k in low for k in ("week", "lecture", "class", "section", "lab", "محاضر", "سكشن", "day")):
        return "weekly"
    return hint if hint in ("weekly", "midterm", "final") else "weekly"


def canonical_subject(name):
    name = re.sub(r"\s+", " ", str(name or "").strip(" -–—_|:"))
    name = re.sub(r"(?<=[A-Za-z])(\d{1,2})$", r" \1", name)  # OCR often glues 'Physics1'
    if not name:
        return ""
    code = course_code(name)
    if code in COURSE_CODE_NAMES:
        return COURSE_CODE_NAMES[code]
    if re.search(r"[\u0600-\u06FF]", name):
        translated = english_course_title(name)
        return translated if translated != "Course" else name
    return name


def clean_entries(raw_entries, hint=None):
    """Validate whatever the parser returned. -> (entries, skipped_count)."""
    entries, skipped = [], 0
    for raw in raw_entries or []:
        try:
            cat = normalize_category(raw.get("category"), hint)
            subject = canonical_subject(raw.get("subject"))
            start, end = parse_time(raw.get("start")), parse_time(raw.get("end"))
            if start and not end:
                dur = 120 if cat in ("midterm", "final") else 60
                end_min = min(to_minutes(start) + dur, 23 * 60 + 59)
                end = f"{end_min // 60:02d}:{end_min % 60:02d}"
            if start and end and to_minutes(end) < to_minutes(start):
                start, end = end, start  # right-to-left tables show the later time first
            day = normalize_day(raw.get("day"))
            day_date = _parse_schedule_date(raw.get("date"))
            if day_date:
                day = DAYS[(day_date.weekday() + 1) % 7]
            if not (subject and start and end and day) or to_minutes(end) <= to_minutes(start):
                skipped += 1
                continue
            entries.append({
                "id": uuid.uuid4().hex[:10], "subject": subject, "day": day,
                "date": day_date.isoformat() if day_date else "", "start": start, "end": end,
                "category": cat,
                "room": _clean_room(str(raw.get("room") or "")),
                "kind": normalize_kind(raw.get("kind") or raw.get("type")),
                "instructor": str(raw.get("instructor") or "").strip()[:60],
            })
        except Exception:
            skipped += 1
    return entries, skipped


def assign_subject_colors(subjects):
    """One retro colour per subject; known subjects keep their signature colour."""
    ordered = sorted({s for s in subjects if s}, key=str.lower)
    colors, used = {}, set()
    for subject in ordered:
        for keyword, color in SUBJECT_KEYWORD_COLORS:
            if keyword in subject.lower() and color not in used:
                colors[subject] = color
                used.add(color)
                break
    spare = iter([c for c in SUBJECT_PALETTE if c not in used])
    for index, subject in enumerate(ordered):
        if subject not in colors:
            colors[subject] = next(spare, SUBJECT_PALETTE[index % len(SUBJECT_PALETTE)])
    return colors


def format_break(minutes):
    hours, mins = divmod(int(minutes), 60)
    if hours and mins:
        return f"{hours} Hr {mins} Min Break"
    if hours:
        return "1 Hour Break" if hours == 1 else f"{hours} Hours Break"
    return f"{mins} Min Break"


def build_timeline(day_entries):
    """Sorted classes with 'break' items inserted into every gap."""
    ordered = sorted(day_entries, key=lambda e: (to_minutes(e["start"]), to_minutes(e["end"])))
    items, previous_end = [], None
    for entry in ordered:
        overlap = False
        if previous_end is not None:
            gap = to_minutes(entry["start"]) - previous_end
            if gap >= MIN_BREAK_MINUTES:
                items.append({"type": "break", "minutes": gap})
            elif gap < 0:
                overlap = True
        items.append({"type": "class", "entry": entry, "overlap": overlap})
        previous_end = max(previous_end or 0, to_minutes(entry["end"]))
    return items


# ---- reading the screenshot --------------------------------------------------------
def sniff_image_mime(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def shrink_image(data, mime, limit=3_500_000):
    """Large screenshots are downscaled (needs Pillow; skipped when it is missing)."""
    if len(data) <= limit:
        return data, mime
    try:
        from PIL import Image
        img = Image.open(BytesIO(data)).convert("RGB")
        img.thumbnail((2200, 2200))
        out = BytesIO()
        img.save(out, "JPEG", quality=88)
        return out.getvalue(), "image/jpeg"
    except Exception:
        return data, mime


_GEMINI_SCHEMA = {
    "type": "OBJECT",
    "properties": {"entries": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
        "subject": {"type": "STRING"}, "day": {"type": "STRING"}, "date": {"type": "STRING"},
        "start": {"type": "STRING"}, "end": {"type": "STRING"}, "category": {"type": "STRING"},
        "room": {"type": "STRING"}, "type": {"type": "STRING"}, "instructor": {"type": "STRING"}},
        "required": ["subject", "start"]}}},
    "required": ["entries"],
}


def _gemini_extract(data, mime, hint, api_key=None, model=None):
    key = (api_key or os.environ.get("GEMINI_API_KEY", "")).strip()
    label = dict(SCHEDULE_VIEWS).get(hint, "class")
    prompt = (
        "You read screenshots of a university class timetable or exam schedule (English or "
        "Arabic). Return every class or exam block as one entry.\n"
        "- subject: the course name in English (translate Arabic names, leave codes out)\n"
        "- day: English weekday name Sunday..Saturday (derive it from the date if only a date is shown)\n"
        "- date: YYYY-MM-DD when a calendar date is shown (usually exams), otherwise an empty string\n"
        "- start and end: 24-hour HH:MM (if an exam table shows only a start time and no end time, "
        "compute end from the stated duration or leave end empty)\n"
        '- category: "weekly" for repeating weekly classes, "midterm" for midterm exams, "final" for final exams\n'
        "- room: the room or hall if shown, otherwise an empty string\n"
        '- type: "Lecture", "Section" or "Lab" when the table has a type column (محاضرة = Lecture, فصل = Section, عملي = Lab), otherwise empty\n'
        "- instructor: the lecturer name as written, otherwise an empty string\n"
        "Tables may be right-to-left. A day cell is often merged across several rows: apply that day to every row it covers. "
        "In right-to-left tables a time range such as '10:20 - 8:30' means start 08:30 and end 10:20: start is always the earlier time.\n"
        f"This screenshot is probably a {label} schedule. Never invent entries; skip anything you cannot read.")
    body = {
        "contents": [{"parts": [
            {"text": prompt},
            {"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode()}}]}],
        "generationConfig": {"responseMimeType": "application/json",
                             "responseSchema": _GEMINI_SCHEMA, "temperature": 0},
    }
    try:
        res, used_model = _gemini_post(body, key, model=model, timeout=(8, 45))
    except requests.RequestException as ex:
        raise ScheduleParserError(f"Could not reach Gemini: {ex}")
    if res.status_code in (400, 401, 403):
        raise ScheduleParserError("Gemini rejected the request. Check GEMINI_API_KEY.")
    if res.status_code == 404:
        raise ScheduleParserError(f"Gemini model '{used_model}' was not found. Update the model in Profile or GEMINI_MODEL.")
    if res.status_code == 429:
        raise ScheduleParserError("Gemini quota reached. Try again in a minute.")
    if res.status_code >= 400:
        raise ScheduleParserError(f"Gemini error {res.status_code}.")
    try:
        text = res.json()["candidates"][0]["content"]["parts"][0]["text"]
        text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
        parsed = json.loads(text)
        return parsed["entries"] if isinstance(parsed, dict) else parsed
    except Exception:
        raise ScheduleParserError("Gemini answered, but not in a readable format. Try a clearer screenshot.")


_TESSERACT_BROKEN = ("TesseractNotFoundError", "TesseractError")


def _use_tesseract():
    """Import pytesseract and honour TESSERACT_CMD (handy on Windows when it is not on PATH)."""
    import pytesseract
    if os.environ.get("TESSERACT_CMD"):
        pytesseract.pytesseract.tesseract_cmd = os.environ["TESSERACT_CMD"]
    # Use the language data shipped next to main.py (tessdata/ara + eng) unless the
    # TESSDATA_PREFIX environment variable already points at a folder that has Arabic.
    bundled = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tessdata")
    configured = os.environ.get("TESSDATA_PREFIX", "")
    if (os.path.exists(os.path.join(bundled, "ara.traineddata"))
            and not os.path.exists(os.path.join(configured, "ara.traineddata"))):
        os.environ["TESSDATA_PREFIX"] = bundled
    return pytesseract


def _ocr_text(data):
    try:
        pytesseract = _use_tesseract()
        from PIL import Image
        img = Image.open(BytesIO(data))
        # --psm 6 keeps each timetable row on one line (times + subject together)
        try:
            return pytesseract.image_to_string(img, lang="eng+ara", config="--psm 6")
        except pytesseract.TesseractNotFoundError:
            raise
        except Exception:
            return pytesseract.image_to_string(img, config="--psm 6")  # no Arabic language pack
    except ImportError:
        pass
    except Exception as ex:
        if type(ex).__name__ not in _TESSERACT_BROKEN:
            raise
    try:
        import easyocr
        reader = easyocr.Reader(["en", "ar"], gpu=False)
        return "\n".join(reader.readtext(data, detail=0, paragraph=False))
    except ImportError:
        raise ScheduleParserUnavailable(
            "No reader is installed. Set GEMINI_API_KEY (best), or install Tesseract + pytesseract.")


_RANGE_RE = re.compile(
    r"(\d{1,2}\s*[:.]\s*\d{2}\s*(?:[ap]\.?\s?m\.?|ص|م)?)\s*(?:-|–|—|to|until|إلى|الى)\s*"
    r"(\d{1,2}\s*[:.]\s*\d{2}\s*(?:[ap]\.?\s?m\.?|ص|م)?)", re.I)
_DATE_RE_ISO = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
_DATE_RE_DMY = re.compile(r"(\d{1,2})[/.](\d{1,2})[/.](\d{4})")


def parse_schedule_text(text, hint=None):
    """Best-effort reader for list-style schedules (used with the OCR fallback).

    Understands lines such as 'Sunday', '08:00 - 09:30  Physics 1 (Hall 3)' or
    'Math 1 | 9:00 AM – 10:30 AM | Mon'. Grid-shaped timetables need Gemini.
    """
    entries, current_day, pending, category_hint = [], None, "", hint
    for raw_line in (text or "").translate(_AR_DIGITS).splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.search(r"final|نهائي", line, re.I):
            category_hint = "final"
        elif re.search(r"mid[\s-]?term|ميد|منتصف", line, re.I):
            category_hint = "midterm"
        day, _ = find_day_in_line(line)
        line_date = None
        m = _DATE_RE_ISO.search(line)
        if m:
            line_date = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        else:
            m = _DATE_RE_DMY.search(line)
            if m:
                try:
                    line_date = date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
                except ValueError:
                    line_date = None
        if day:
            current_day = day
        rng = _RANGE_RE.search(line)
        if not rng:
            if re.search(r"[A-Za-z\u0600-\u06FF]{3,}", line) and not day:
                pending = line
            continue
        subject = _RANGE_RE.sub(" ", line)
        if line_date:
            subject = _DATE_RE_ISO.sub(" ", _DATE_RE_DMY.sub(" ", subject))
        for word in _DAY_WORDS:
            subject = re.sub(r"(?<![A-Za-z])" + re.escape(word) + r"(?![A-Za-z])", " ", subject, flags=re.I)
        subject = re.sub(r"[|•·\-–—,;:()\[\]]+", " ", subject)
        subject = re.sub(r"\s+", " ", subject).strip() or pending
        entries.append({"subject": subject, "day": day or current_day,
                        "date": line_date.isoformat() if line_date else "",
                        "start": rng.group(1), "end": rng.group(2), "category": category_hint or ""})
    return entries


# ---- reader for the university's grid-shaped timetable (works offline, no API key) -----------
KIND_WORDS = [("lecture", "Lecture"), ("محاضر", "Lecture"), ("فصل", "Section"), ("section", "Section"),
              ("tutorial", "Section"), ("عمل", "Lab"), ("lab", "Lab"), ("practical", "Lab")]


def normalize_kind(value):
    low = normalize_text(str(value or ""))
    for word, kind in KIND_WORDS:
        if word in low:
            return kind
    return ""


def _best_match(text, candidates, cutoff):
    """Closest candidate to an OCR'd string (handles typos such as الهناسيه)."""
    import difflib
    norm = normalize_text(text)
    if not norm:
        return None
    best, best_score = None, 0.0
    for candidate in candidates:
        cn = normalize_text(candidate)
        score = 1.0 if cn and (cn in norm or norm in cn) else difflib.SequenceMatcher(None, norm, cn).ratio()
        if score > best_score:
            best, best_score = candidate, score
    return best if best_score >= cutoff else None


def repair_subject(text, known_heads):
    """Prefer the student's real Moodle course names over a garbled OCR result."""
    text = re.sub(r"[\u200e\u200f]", "", text or "").strip()
    match = _best_match(text, known_heads, 0.72) if known_heads else None
    return match or text


def _clean_room(text):
    text = re.sub(r"[\u200e\u200f]", "", text or "").strip()
    text = re.sub(r"\b([A-Z]{2})O-", r"\g<1>0-", text)       # OCR reads LA0-4 as LAO-4
    m = re.match(r"^(.*?)\s*\((.*)\)$", text)
    if m and normalize_text(m.group(1)).replace(" ", "") == normalize_text(m.group(2)).replace(" ", ""):
        text = m.group(1).strip()                                # 'SA2-19(SA2-19)' -> 'SA2-19'
    return text[:40]


def _runs(flags, gap=3):
    """Indices where flags is True, merged into line centres."""
    centres, group = [], []
    for i, flag in enumerate(flags):
        if flag:
            if group and i - group[-1] > gap:
                centres.append(sum(group) // len(group))
                group = []
            group.append(i)
    if group:
        centres.append(sum(group) // len(group))
    return centres


def crop_to_table(image):
    """Cut away margins / page chrome around a lined table (so borders touch the edges)."""
    import numpy as np
    arr = np.asarray(image.convert("RGB")).astype(int)
    gray = arr.mean(axis=2)
    light = (gray > 140) & (gray < 242)
    height, width = gray.shape
    line_rows = np.where(light.mean(axis=1) > 0.35)[0]
    if len(line_rows) < 3:
        return image
    cols = np.where(light[line_rows].mean(axis=0) > 0.5)[0]
    if len(cols) < 2:
        return image
    x0, x1 = int(cols.min()), int(cols.max())
    y0 = int(line_rows.min())
    ink_rows = np.where((gray[:, x0:x1 + 1] < 200).any(axis=1))[0]
    y1 = int(max(ink_rows.max(), line_rows.max())) if len(ink_rows) else int(line_rows.max())
    return image.crop((max(x0 - 1, 0), max(y0 - 1, 0), min(x1 + 2, width), min(y1 + 3, height)))


def detect_table_grid(image):
    """Find the column and row boundaries of a lined table. -> dict or None."""
    import numpy as np
    arr = np.asarray(image.convert("RGB")).astype(int)
    height, width, _ = arr.shape
    gray = arr.mean(axis=2)
    light_line = (gray > 140) & (gray < 242)
    dark = gray < 150
    dark_rows = dark.mean(axis=1) > 0.5
    header_bottom = 0
    for y in range(min(height, 200)):                  # the coloured header band
        if dark_rows[y]:
            header_bottom = y
    top = header_bottom + 1
    h_flags = light_line[top:, :].mean(axis=1) > 0.55
    row_lines = [y + top for y in _runs(h_flags)]
    v_flags = light_line[top:, :].mean(axis=0) > 0.6
    col_lines = _runs(v_flags)
    if len(row_lines) < 3:
        return None
    if not col_lines or col_lines[0] > 40:
        col_lines.insert(0, 0)
    if col_lines[-1] < width - 40:
        col_lines.append(width - 1)
    if len(col_lines) != 8:                            # day|time|subject|lecturer|type|group|hall
        return None
    rows = [top - 1] + row_lines if not row_lines or row_lines[0] > top + 6 else list(row_lines)
    if rows[0] < top:
        rows[0] = top
    step = sorted(b - a for a, b in zip(rows, rows[1:]))[len(rows) // 2]
    if height - rows[-1] > 0.6 * step:                 # last row without a bottom border
        rows.append(height)
    return {"cols": col_lines, "rows": rows, "light_line": light_line, "width": width}


def read_university_grid(data, known_subjects=(), hint="weekly"):
    """Cell-by-cell OCR of the university timetable table.

    Handles right-to-left tables (day | time | subject | lecturer | type | group | hall),
    merged day cells, and times displayed in visual order ('10:20 - 8:30').
    Returns raw entries, or None when the picture is not such a table.
    Needs numpy + pytesseract + Tesseract with the Arabic language pack.
    """
    try:
        import importlib.util
        if importlib.util.find_spec("numpy") is None:
            raise ImportError("numpy")
        pytesseract = _use_tesseract()
        from PIL import Image, ImageOps
        if "ara" not in pytesseract.get_languages(config=""):
            raise ScheduleParserUnavailable("The Arabic language pack for Tesseract is missing.")
    except ImportError:
        raise ScheduleParserUnavailable("numpy and pytesseract are needed to read the table offline.")
    except ScheduleParserUnavailable:
        raise
    except Exception as ex:
        if type(ex).__name__ in _TESSERACT_BROKEN:
            raise ScheduleParserUnavailable("Tesseract is missing or not set up correctly.")
        raise

    img = Image.open(BytesIO(data))
    if img.mode in ("RGBA", "LA", "P"):
        flat = Image.new("RGB", img.size, "white")
        flat.paste(img.convert("RGBA"), mask=img.convert("RGBA").split()[-1])
        img = flat
    img = crop_to_table(img.convert("RGB"))
    if img.width < 1300:  # small screenshots read far better when enlarged
        factor = min(3.0, 1400 / img.width)
        img = img.resize((int(img.width * factor), int(img.height * factor)), Image.LANCZOS)
    grid = detect_table_grid(img)
    if grid is None:
        return None
    cols, rows, light = grid["cols"], grid["rows"], grid["light_line"]

    # Which outer column is the 'day' column? It has far fewer row separators (merged cells).
    def separators(c0, c1):
        seg = light[:, cols[c0] + 3:cols[c1] - 2].mean(axis=1) > 0.8 if cols[c1] - cols[c0] > 8 else None
        return [y for y in rows if seg is not None and y < len(seg) and seg[y]]

    first, last = separators(0, 1), separators(len(cols) - 2, len(cols) - 1)
    rtl = len(last) <= len(first)
    order = list(range(7))[::-1] if rtl else list(range(7))   # -> day, time, subject, lecturer, type, group, hall
    col_box = {name: (cols[i] + 3, cols[i + 1] - 2) for name, i in zip(
        ("day", "time", "subject", "lecturer", "type", "group", "hall"), order)}
    day_seps = sorted(set(separators((6 if rtl else 0), (7 if rtl else 1))) | {rows[0], rows[-1]})
    cache = {}

    def ocr(box, lang, whitelist=None, scale=3):
        crop = img.crop(box)
        key = (crop.tobytes(), lang, whitelist)
        if key not in cache:
            c = crop.convert("L")
            c = c.resize((c.width * scale, c.height * scale), Image.LANCZOS)
            c = ImageOps.expand(ImageOps.autocontrast(c), border=14, fill=255)
            config = "--psm 7" + (f" -c tessedit_char_whitelist={whitelist}" if whitelist else "")
            cache[key] = pytesseract.image_to_string(c, lang=lang, config=config).strip()
        return cache[key]

    jobs = []
    for r in range(len(rows) - 1):
        y0, y1 = rows[r] + 3, rows[r + 1] - 2
        if y1 - y0 < 12:
            continue
        jobs.append((r, y0, y1))
    day_names = [k for k in _DAY_WORDS if not k.isascii() and len(k) > 3]

    def read_day_cell(a, b):
        """The day label sits in the middle of a tall merged cell: crop tightly around it."""
        x0, x1 = col_box["day"]
        crop = img.crop((x0, a + 3, x1, b - 2)).convert("L")
        ink = crop.point(lambda p: 255 if p < 140 else 0).getbbox()
        if ink:
            pad = 8
            crop = crop.crop((max(ink[0] - pad, 0), max(ink[1] - pad, 0),
                              min(ink[2] + pad, crop.width), min(ink[3] + pad, crop.height)))
        crop = crop.resize((crop.width * 3, crop.height * 3), Image.LANCZOS)
        crop = ImageOps.expand(ImageOps.autocontrast(crop), border=14, fill=255)
        text = pytesseract.image_to_string(crop, lang="ara+eng", config="--psm 7").strip()
        return normalize_day(text) or normalize_day(_best_match(text, day_names, 0.6) or "")

    groups = list(zip(day_seps, day_seps[1:]))
    found = [read_day_cell(a, b) for a, b in groups]
    # Days run in order, so a label that could not be read can be inferred from its neighbours.
    index = [DAYS.index(d) if d else None for d in found]
    for i, value in enumerate(index):
        if value is None:
            before = next((index[j] + (i - j) for j in range(i - 1, -1, -1) if index[j] is not None), None)
            after = next((index[j] - (j - i) for j in range(i + 1, len(index)) if index[j] is not None), None)
            guess = before if before is not None else after
            if guess is not None and 0 <= guess < 7:
                index[i] = guess
    ar_days = {g: (DAYS[v] if v is not None else None) for g, v in zip(groups, index)}

    def day_of_row(mid_y):
        for (a, b), name in ar_days.items():
            if a <= mid_y <= b:
                return name
        return None

    def read_row(job):
        r, y0, y1 = job
        time_txt = ocr((col_box["time"][0], y0, col_box["time"][1], y1), "eng", "0123456789:-. ")
        times = sorted({parse_time(t) for t in re.findall(r"\d{1,2}\s*[:.]\s*\d{2}", time_txt)} - {None}, key=to_minutes)
        subject = repair_subject(ocr((col_box["subject"][0], y0, col_box["subject"][1], y1), "ara+eng"), known_subjects)
        kind_txt = ocr((col_box["type"][0], y0, col_box["type"][1], y1), "ara+eng")
        kind = normalize_kind(kind_txt) or normalize_kind(_best_match(kind_txt, ["محاضرة", "فصل", "عملي"], 0.5) or "")
        room = _clean_room(ocr((col_box["hall"][0], y0, col_box["hall"][1], y1), "eng"))
        return {"subject": subject, "day": day_of_row((y0 + y1) // 2),
                "start": times[0] if times else "", "end": times[-1] if len(times) > 1 else "",
                "kind": kind, "room": room, "category": hint if hint in ("weekly", "midterm", "final") else "weekly"}

    with ThreadPoolExecutor(max_workers=4) as pool:
        entries = list(pool.map(read_row, jobs))
    entries = [e for e in entries if e["subject"] or e["start"]]  # unreadable rows are counted as skipped
    return entries or None


def parse_schedule_image(data, mime=None, hint=None, known_subjects=(), api_key=None, model=None):
    """Screenshot bytes -> (clean entries, skipped count).

    Order: 1) Gemini Vision when GEMINI_API_KEY is set (any layout, Arabic or English);
    2) the offline grid reader for the university's table (needs Tesseract + Arabic pack);
    3) plain OCR + the line parser for simple list-style timetables.
    """
    mime = mime or sniff_image_mime(data)
    if not mime:
        raise ScheduleParserError("Please choose a PNG, JPG or WEBP screenshot.")
    if len(data) > MAX_IMAGE_BYTES:
        raise ScheduleParserError("That image is too large (8 MB max).")
    original = data
    data, mime = shrink_image(data, mime)
    raw, first_error = None, None
    resolved_key = (api_key or os.environ.get("GEMINI_API_KEY", "")).strip()
    if resolved_key:
        try:
            raw = _gemini_extract(data, mime, hint, api_key=resolved_key, model=model)
        except ScheduleParserError as ex:
            first_error = ex
    if not raw:
        try:
            raw = read_university_grid(original, known_subjects, hint)
        except ScheduleParserUnavailable:
            raw = None
    if not raw:
        try:
            raw = parse_schedule_text(_ocr_text(original), hint)
        except ScheduleParserUnavailable:
            if first_error:
                raise first_error
            raise
    entries, skipped = clean_entries(raw, hint)
    if not entries:
        raise first_error or ScheduleParserError(
            "I could not find any classes in that image. Try a sharper, closer screenshot "
            "or add them manually.")
    return entries, skipped


class ScheduleStore(_JsonFile):
    """Per-student timetable entries (weekly / midterm / final)."""

    def __init__(self, path=None):
        super().__init__(path or os.path.join(STORE_DIR, "schedules.json"))

    def list(self, user, category=None):
        with self._lock:
            items = list(self._load().get(user, []))
        return [e for e in items if category is None or e.get("category") == category]

    def replace(self, user, entries):
        """Saving a screenshot replaces the categories it contains (re-upload = update)."""
        categories = {e["category"] for e in entries}
        with self._lock:
            data = self._load()
            kept = [e for e in data.get(user, []) if e.get("category") not in categories]
            data[user] = kept + entries
            self._save(data)

    def add(self, user, entry):
        with self._lock:
            data = self._load()
            data.setdefault(user, []).append(entry)
            self._save(data)

    def delete(self, user, entry_id):
        with self._lock:
            data = self._load()
            data[user] = [e for e in data.get(user, []) if e.get("id") != entry_id]
            self._save(data)


# ---------------------------------------------------------------------------
# Gemini AI Study Assistant (Dashboard context-aware advisor)
# ---------------------------------------------------------------------------
class StudyAssistantError(Exception):
    pass


def build_study_context(student_name, courses, items, completed_urls, schedule_entries, recent_items):
    now = datetime.now()
    today_name = DAYS[(date.today().weekday() + 1) % 7]
    pending, overdue, done_count = [], [], 0
    for t in items:
        if t.get("url") in completed_urls:
            done_count += 1
            continue
        due = t.get("due")
        course_lbl = english_course_title(t.get("course", "")) if t.get("course") else "General"
        if due is None:
            pending.append(f"- [{t.get('kind', 'Task')}] {t['title']} ({course_lbl}) — no due date")
        elif due <= now:
            overdue.append(f"- [{t.get('kind', 'Task')}] {t['title']} ({course_lbl}) — was due {due:%a %d %b %I:%M %p}")
        else:
            pending.append(
                f"- [{t.get('kind', 'Task')}] {t['title']} ({course_lbl}) — due {due:%a %d %b %I:%M %p} ({format_remaining(due - now)})"
            )

    today_classes = sorted(
        [e for e in schedule_entries if e.get("category") == "weekly" and e.get("day") == today_name],
        key=lambda e: e.get("start", ""),
    )
    exams = [
        e for e in schedule_entries
        if e.get("category") in ("midterm", "final")
    ]
    course_lines = [f"- {english_course_title(c['title'])} ({course_code(c['title']) or 'Course'})" for c in courses]
    class_lines = [
        f"- {fmt_time(e['start'])}–{fmt_time(e['end'])}: {e['subject']}"
        + (f" ({e['kind']})" if e.get("kind") else "")
        + (f" @ {e['room']}" if e.get("room") else "")
        for e in today_classes
    ]
    exam_lines = [
        f"- [{e.get('category', 'exam').upper()}] {e['subject']} on {e.get('date') or e.get('day')} {fmt_time(e['start'])}"
        for e in exams[:10]
    ]
    recent_lines = [
        f"- {r['title']} ({english_course_title(r['course']['title'])} · {r['where']})"
        for r in recent_items[:6]
    ]

    sections = [
        f"Student: {student_name}",
        f"Current local time: {now:%A, %d %b %Y, %I:%M %p}",
        f"Progress summary: {done_count} completed, {len(pending)} pending, {len(overdue)} overdue.",
        "Enrolled courses:\n" + ("\n".join(course_lines) if course_lines else "- None loaded"),
        "Upcoming pending tasks:\n" + ("\n".join(pending[:15]) if pending else "- None"),
        "Overdue tasks:\n" + ("\n".join(overdue[:10]) if overdue else "- None"),
        f"Today's classes ({today_name}):\n" + ("\n".join(class_lines) if class_lines else "- No classes scheduled today"),
        "Upcoming exams:\n" + ("\n".join(exam_lines) if exam_lines else "- None recorded"),
        "New course uploads:\n" + ("\n".join(recent_lines) if recent_lines else "- None"),
    ]
    return "\n\n".join(sections)


def offline_study_advice(question, items, completed_urls, schedule_entries):
    """Local fallback when GEMINI_API_KEY is not configured."""
    now = datetime.now()
    today_name = DAYS[(date.today().weekday() + 1) % 7]
    open_items = [t for t in items if t.get("url") not in completed_urls]
    overdue = [t for t in open_items if t.get("due") and t["due"] <= now]
    upcoming = [t for t in open_items if t.get("due") and t["due"] > now]
    today_classes = sorted(
        [e for e in schedule_entries if e.get("category") == "weekly" and e.get("day") == today_name],
        key=lambda e: e.get("start", ""),
    )
    lines = ["Local Priority Summary (set GEMINI_API_KEY for full Gemini AI replies):"]
    if overdue:
        lines.append(f"• Overdue ({len(overdue)}): Start with '{overdue[0]['title']}' ({english_course_title(overdue[0].get('course', ''))}).")
    if upcoming:
        top = upcoming[:3]
        due_str = "; ".join(f"{t['title']} ({format_remaining(t['due'] - now)})" for t in top)
        lines.append(f"• Next due: {due_str}.")
    if not overdue and not upcoming:
        lines.append("• No pending dated deadlines right now — great time to review recent lecture sheets.")
    if today_classes:
        cls_str = ", ".join(f"{e['subject']} at {fmt_time(e['start'])}" for e in today_classes[:4])
        lines.append(f"• Today's schedule ({today_name}): {cls_str}.")
    return "\n".join(lines)


def ask_study_assistant(question, context_text, history, api_key=None, model=None):
    key = (api_key or os.environ.get("GEMINI_API_KEY", "")).strip()
    if not key:
        raise StudyAssistantError("NO_KEY")
    system_text = (
        "You are Arcturus AI, a focused engineering study advisor inside an EAEAT Moodle student dashboard. "
        "Use ONLY the student's live academic context below to prioritize tasks, explain what is due soon, "
        "or plan study blocks around today's classes and exams. Be concise, practical, and encouraging in English. "
        "Do not invent deadlines or courses not present in the context.\n\n"
        f"--- STUDENT LIVE CONTEXT ---\n{context_text}"
    )
    contents = []
    for msg in history[-6:]:
        role = "user" if msg["role"] == "user" else "model"
        contents.append({"role": role, "parts": [{"text": msg["text"]}]})
    contents.append({"role": "user", "parts": [{"text": question}]})

    body = {
        "systemInstruction": {"parts": [{"text": system_text}]},
        "contents": contents,
        "generationConfig": {"temperature": 0.4, "maxOutputTokens": 1200},
    }
    try:
        res, used_model = _gemini_post(body, key, model=model, timeout=(5, 20))
    except requests.RequestException as ex:
        raise StudyAssistantError(
            "Could not connect to Gemini after 3 attempts. Check your internet "
            f"connection, firewall, or GEMINI_API_BASE. Details: {ex}"
        )
    if res is None:
        raise StudyAssistantError("Could not reach Gemini.")
    if res.status_code in (400, 401, 403):
        raise StudyAssistantError("Gemini rejected the request. Check GEMINI_API_KEY.")
    if res.status_code == 404:
        raise StudyAssistantError(
            f"Gemini model '{used_model}' was not found. Update the model in Profile or GEMINI_MODEL."
        )
    if res.status_code == 429:
        raise StudyAssistantError("Gemini quota reached. Try again in a moment.")
    if res.status_code >= 400:
        try:
            detail = res.json().get("error", {}).get("message", "")
        except (ValueError, AttributeError):
            detail = ""
        if res.status_code in (500, 502, 503, 504):
            raise StudyAssistantError(
                f"Gemini is temporarily unavailable ({res.status_code}) after 3 attempts. "
                f"{detail or 'Please try again shortly.'}"
            )
        raise StudyAssistantError(f"Gemini error ({res.status_code}): {detail or 'No details returned.'}")
    try:
        parts = res.json()["candidates"][0]["content"]["parts"]
        reply = "\n".join(p.get("text", "") for p in parts).strip()
        if not reply:
            raise ValueError("Empty reply")
        return reply
    except Exception:
        raise StudyAssistantError("Gemini returned an unreadable response.")


def main(page: ft.Page):
    page.title = "Arcturus · EAE&AT"
    page.padding = 0
    page.fonts = dict(FONT_FILES)

    P = dict(PALETTES["dark"])  # live palette (Dark Midnight Ice default)
    prefs = {"motion": True}
    page.theme = ft.Theme(
        font_family=F_BODY_B, use_material3=True, color_scheme_seed=ICE_STEEL
    )
    page.theme_mode = ft.ThemeMode.DARK
    page.bgcolor = P["outer"]

    session = requests.Session()
    user_data = {"username": "", "name": "Student"}
    courses_list = []
    course_error = ""
    upcoming_deadlines = []
    deadline_error = ""
    is_loading = False
    username_input: ft.TextField | None = None
    password_input: ft.TextField | None = None
    status_text: ft.Text | None = None
    login_button = None
    login_spinner: ft.ProgressRing | None = None
    remember_input: ft.Checkbox | None = None
    reminder_store = ReminderStore()
    settings_store = SettingsStore()
    custom_store = CustomEventStore()
    schedule_store = ScheduleStore()
    progress_store = TaskProgressStore()
    ui_state = {"course_tab": 0, "show_past": False}
    cal = {"selected": None, "anchor": date.today(), "mode": "week"}
    ai_state = {"messages": [], "busy": False}
    nav_state = {"tab": 0, "course": None}
    layout_state = {"wide": None}
    ui = {}  # live references: host, nav indicators, calendar pieces, frame...
    session_alive = {"on": True}
    proxy = MoodleFileProxy(lambda: session)  # Feature 1: authenticated file proxy

    def on_session_close(_):
        session_alive.update(on=False)
        proxy.close()  # delete the files we published for this visitor

    page.on_close = on_session_close
    share_service = ft.Share()
    paths_service = ft.StoragePaths()
    try:
        secure = SecureStorage() if SecureStorage is not None else None
    except Exception:
        secure = None
    countdown_labels = {"dashboard": [], "course": []}  # (updater, due) pairs
    ticker_state = {"running": False}

    # ------------------------------------------------------------------
    # Arctic Ice Glassmorphism building blocks
    # ------------------------------------------------------------------
    def accent():
        return P["accent"]

    def anim(ms=200, curve=ft.AnimationCurve.EASE_OUT_CUBIC):
        return ft.Animation(ms, curve) if prefs["motion"] else None

    def neon_glow(color=None, alpha=0.28, blur=18, spread=1):
        return [ft.BoxShadow(
            spread_radius=spread, blur_radius=blur,
            color=rgba(color or P["glow"], alpha), offset=ft.Offset(0, 0),
        )]

    def soft_shadow():
        return [ft.BoxShadow(
            spread_radius=0, blur_radius=16,
            color=P["card_shadow"], offset=ft.Offset(0, 6),
        )]

    def line(width=1, color=None):
        return ft.Border.all(width, color or P["line"])

    def txt(value, size=14, color=None, font=F_BODY_B, **kw):
        return ft.Text(value, size=size, color=color or P["text"], font_family=font, **kw)

    def heading(value, size=20, color=None, **kw):
        return ft.Text(value, size=size, color=color or P["text"], font_family=F_BODY_X, **kw)

    def display_heading(value, size=28, color=None, **kw):
        return ft.Text(value, size=size, color=color or P["text"], font_family=F_DISPLAY_2, **kw)

    def active_gemini_key():
        if user_data.get("username"):
            saved = (settings_store.get(user_data["username"]).get("gemini_api_key") or "").strip()
            if saved:
                return saved
        return os.environ.get("GEMINI_API_KEY", "").strip()

    def active_gemini_model():
        chosen = ""
        if user_data.get("username"):
            chosen = (settings_store.get(user_data["username"]).get("gemini_model") or "").strip()
        if not chosen:
            chosen = (os.environ.get("GEMINI_MODEL", "") or GEMINI_DEFAULT_MODEL).strip()
        return GEMINI_DEFAULT_MODEL if chosen in _RETIRED_GEMINI_MODELS else chosen

    def is_wide_screen():
        w = page.width
        if not w:
            return not page.web
        return w >= 760

    def glass_box(content=None, bg=None, radius=20, padding=14, border_color=None, glow=False, blur=18, **kw):
        return ft.Container(
            content=content,
            bgcolor=bg or P["surface"],
            blur=ft.Blur(blur, blur) if blur else None,
            border=line(1, border_color),
            border_radius=radius,
            padding=padding,
            shadow=neon_glow() if glow else soft_shadow(),
            **kw,
        )

    def press(target, on_tap, content=None):
        """Tactile press feedback with smooth scale animation."""
        target.animate_scale = anim(90, ft.AnimationCurve.EASE_OUT)
        target.animate = anim(90, ft.AnimationCurve.EASE_OUT)
        target.scale = 1

        def safe_update():
            try:
                target.update()
            except Exception:
                pass  # the control was replaced (page changed) while the finger was down

        def down(_):
            if prefs["motion"]:
                target.scale = 0.97
                safe_update()

        def up(_):
            if prefs["motion"]:
                target.scale = 1
                safe_update()

        return ft.GestureDetector(
            content=content if content is not None else target,
            on_tap=lambda e: on_tap(e), on_tap_down=down, on_tap_up=up, on_tap_cancel=up,
            mouse_cursor=ft.MouseCursor.CLICK)

    def ice_button(label, on_tap, variant="primary", icon=None, width=None, height=46, bg=None):
        is_primary = variant == "primary" and bg is None
        fill = bg or (P["accent"] if is_primary else P["surface_soft"])
        fg = contrast_ink(fill) if (is_primary or bg in (ICE_CYAN, ICE_SKY, ICE_NAVY)) else P["text"]
        bdr = line(1, P["accent"] if is_primary else P["line_strong"])
        row = [ft.Icon(icon, size=18, color=fg)] if icon else []
        row.append(txt(label, 14, fg, F_BODY_X))
        box = ft.Container(
            content=ft.Row(row, alignment=ft.MainAxisAlignment.CENTER, spacing=8, tight=True),
            bgcolor=fill, border=bdr, border_radius=14,
            shadow=neon_glow() if is_primary else None,
            width=width, height=height,
            padding=ft.Padding(left=16, top=0, right=16, bottom=0),
            alignment=ft.Alignment.CENTER,
        )
        return press(box, on_tap)

    def round_button(icon, on_tap, bg=None, size=42, tooltip=None, glow=False):
        fill = bg or P["surface_soft"]
        fg = contrast_ink(fill) if bg in (ICE_CYAN, ICE_NAVY) else P["text"]
        box = ft.Container(
            content=ft.Icon(icon, size=size * 0.48, color=fg), width=size, height=size,
            bgcolor=fill, border=line(1, P["line_strong"]), border_radius=size / 2,
            shadow=neon_glow() if glow else None, alignment=ft.Alignment.CENTER, tooltip=tooltip)
        return press(box, on_tap)

    def chip(label, bg=None, color=None, size=10, glow=False):
        fill = bg or P["surface_soft"]
        fg = color or (contrast_ink(fill) if fill in (ICE_CYAN, ICE_SKY, ICE_NAVY, ICE_STEEL) else P["text"])
        return ft.Container(
            content=txt(label, size, fg, F_BODY_X),
            bgcolor=fill,
            border=line(1, P["accent"] if glow else P["line_strong"]),
            border_radius=20,
            padding=ft.Padding(left=10, top=3, right=10, bottom=3),
            shadow=neon_glow(alpha=0.24, blur=12, spread=0) if glow else None,
        )

    def doodle(src, size=40):
        return ft.Image(src=src, width=size, height=size, fit=ft.BoxFit.CONTAIN,
                        error_content=ft.Icon(ft.Icons.AUTO_STORIES_ROUNDED, color=P["text"], size=size * 0.7))

    def ice_field(label, icon=None, password=False, on_submit=None, **kw):
        return ft.TextField(
            label=label, prefix_icon=icon, password=password, can_reveal_password=password,
            border_color=P["line_strong"], border_width=1, focused_border_color=P["accent"],
            border_radius=14, filled=True, fill_color=P["surface_soft"], cursor_color=P["accent"],
            text_style=ft.TextStyle(font_family=F_BODY_B, size=14, color=P["text"]),
            label_style=ft.TextStyle(font_family=F_BODY_B, color=P["muted"]),
            content_padding=ft.Padding(left=14, top=14, right=14, bottom=14),
            on_submit=on_submit, **kw)

    def ice_dialog(title, content, actions=None, scrollable=False):
        return ft.AlertDialog(
            bgcolor=ICE_NAVY if P["is_dark"] else ICE_CYAN,
            shape=ft.RoundedRectangleBorder(radius=20, side=ft.BorderSide(1, P["line_strong"])),
            title=heading(title, 20), content=content, actions=actions or [],
            scrollable=scrollable, actions_padding=ft.Padding(left=16, top=4, right=16, bottom=14))

    def close_button(label="Close"):
        return ice_button(label, lambda _: page.pop_dialog(), variant="secondary", height=42)

    def show_snack(message):
        bg = ICE_NAVY if P["is_dark"] else ICE_OBSIDIAN
        page.show_dialog(ft.SnackBar(
            content=ft.Text(message, color=ICE_CYAN, font_family=F_BODY_B),
            bgcolor=bg, behavior=ft.SnackBarBehavior.FLOATING, duration=2600,
            shape=ft.RoundedRectangleBorder(radius=14, side=ft.BorderSide(1, ICE_STEEL))))

    def empty_state(message, src="doodles/book.svg"):
        return ft.Container(
            content=ft.Column(
                [doodle(src, 64), txt(message, 14, P["muted"], text_align=ft.TextAlign.CENTER)],
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                alignment=ft.MainAxisAlignment.CENTER, spacing=12),
            alignment=ft.Alignment.CENTER, expand=True, padding=30)

    def course_name(title):
        return english_course_title(title)

    # ------------------------------------------------------------------
    # App frame: full-viewport responsive canvas + ambient glow background
    # ------------------------------------------------------------------
    def apply_layout(_=None):
        frame, wrapper = ui.get("frame"), ui.get("wrapper")
        if frame is None:
            return
        wide = is_wide_screen()
        wrapper.bgcolor = P["bg"]
        wrapper.padding = 0
        frame.bgcolor = P["bg"]
        frame.expand = True
        frame.width = None
        frame.border_radius = 0
        frame.border = None
        frame.shadow = None
        page.bgcolor = P["bg"]
        if layout_state["wide"] is not None and wide != layout_state["wide"]:
            layout_state["wide"] = wide
            if ui.get("host") is not None and user_data.get("username"):
                build_app_interface(start_tab=nav_state["tab"])
                return
        layout_state["wide"] = wide
        page.update()

    def ambient_backdrop():
        blob_top = ft.Container(
            width=460, height=460, border_radius=230, left=-120, top=-120,
            gradient=ft.RadialGradient(
                center=ft.Alignment.CENTER, radius=0.8,
                colors=[P["blob_a"], rgba(P["bg"], 0.0)],
            ),
        )
        blob_bottom = ft.Container(
            width=480, height=480, border_radius=240, right=-130, bottom=-130,
            gradient=ft.RadialGradient(
                center=ft.Alignment.CENTER, radius=0.8,
                colors=[P["blob_b"], rgba(P["bg"], 0.0)],
            ),
        )
        base_grad = ft.LinearGradient(
            begin=ft.Alignment.TOP_LEFT, end=ft.Alignment.BOTTOM_RIGHT,
            colors=[P["bg"], rgba(ICE_NAVY if P["is_dark"] else ICE_SKY, 0.25), P["bg"]],
        )
        return ft.Container(
            content=ft.Stack([blob_top, blob_bottom]),
            gradient=base_grad,
            left=0, top=0, right=0, bottom=0,
        )

    def mount(inner):
        page.clean()
        staged = ft.Stack(
            [ambient_backdrop(), ft.Container(content=inner, left=0, top=0, right=0, bottom=0)],
            expand=True,
        )
        frame = ft.Container(content=staged, bgcolor=P["bg"], expand=True,
                             clip_behavior=ft.ClipBehavior.ANTI_ALIAS)
        wrapper = ft.Container(content=frame, expand=True, bgcolor=P["bg"], padding=0)
        ui.update(frame=frame, wrapper=wrapper)
        page.on_resize = apply_layout
        page.add(wrapper)
        apply_layout()

    def apply_user_settings(username=None):
        s = settings_store.get(username) if username else SettingsStore.DEFAULTS
        prefs["motion"] = bool(s["motion"])
        P.clear()
        P.update(PALETTES["dark" if s["dark"] else "light"])
        page.theme_mode = ft.ThemeMode.DARK if s["dark"] else ft.ThemeMode.LIGHT
        page.bgcolor = P["outer"]

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------
    def set_status(message, color):
        if status_text is not None:
            status_text.value = message
            status_text.color = color

    def set_login_loading(loading):
        nonlocal is_loading
        is_loading = loading
        if login_button is not None:
            login_button.content.disabled = loading
            label = login_button.content.content.controls[-1]
            label.value = "Signing in…" if loading else "Sign in"
        if login_spinner is not None:
            login_spinner.visible = loading
        page.update()

    async def store_credentials(username, password, remember):
        if secure is None:
            return
        try:
            if remember:
                await secure.set("moodle_user", username)
                await secure.set("moodle_pass", password)
            else:
                await secure.remove("moodle_user")
                await secure.remove("moodle_pass")
        except Exception:
            pass

    async def clear_credentials():
        if secure is None:
            return
        try:
            await secure.remove("moodle_user")
            await secure.remove("moodle_pass")
        except Exception:
            pass

    async def auto_login():
        """Sign in automatically with credentials saved by 'Remember me'."""
        if secure is None:
            return
        try:
            saved_user = await secure.get("moodle_user")
            saved_pass = await secure.get("moodle_pass")
        except Exception:
            return
        if saved_user and saved_pass and username_input is not None:
            username_input.value = saved_user
            password_input.value = saved_pass
            if remember_input is not None:
                remember_input.value = True
            page.update()
            login_action(None)

    def login_action(_):
        if is_loading:
            return
        if username_input is None or password_input is None:
            return
        username = (username_input.value or "").strip()
        password = password_input.value or ""
        if not username or not password:
            set_status("Enter your Student ID and password to continue.", P["status_alert"])
            page.update()
            return
        set_status("Connecting securely to Moodle…", P["muted"])
        set_login_loading(True)
        remember = bool(remember_input is not None and remember_input.value)
        page.run_thread(login_worker, username, password, remember)

    def login_worker(username, password, remember=False):
        nonlocal is_loading, course_error, deadline_error
        try:
            login_page = session.get(LOGIN_URL, timeout=20)
            login_page.raise_for_status()
            soup = BeautifulSoup(login_page.text, "html.parser")
            token_input = soup.find("input", {"name": "logintoken"})
            if token_input is None or not token_input.get("value"):
                raise RuntimeError("Moodle did not provide a login token.")

            payload = {"username": username, "password": password,
                       "logintoken": token_input["value"]}
            login_res = session.post(LOGIN_URL, data=payload, timeout=20)
            login_res.raise_for_status()
            login_soup = BeautifulSoup(login_res.text, "html.parser")
            error_message = login_soup.select_one(
                "#loginerrormessage, .loginerrors, [data-region='error-container']")
            remains_on_login = (
                "login/index.php" in login_res.url
                and login_soup.select_one("form#login, input[name='username']") is not None)
            if error_message is not None or remains_on_login:
                set_status("Login failed: Invalid Student ID or Password.", P["status_alert"])
                is_loading = False
                set_login_loading(False)
                return

            dashboard_res = session.get(f"{BASE_URL}/my/", timeout=20)
            dashboard_res.raise_for_status()
            dashboard_soup = BeautifulSoup(dashboard_res.text, "html.parser")
            if ("login/index.php" in dashboard_res.url
                    and dashboard_soup.select_one("form#login, input[name='username']") is not None):
                set_status("Login failed: Moodle returned to the sign-in page.", P["status_alert"])
                is_loading = False
                set_login_loading(False)
                return

            user_data["name"] = extract_student_name(dashboard_soup, login_soup)
            user_data["username"] = username
            page.run_task(store_credentials, username, password, remember)

            courses_list.clear()
            course_soups = [dashboard_soup, login_soup]
            course_error = ""
            try:
                courses_res = session.get(f"{BASE_URL}/my/courses.php", timeout=20)
                courses_res.raise_for_status()
                courses_soup = BeautifulSoup(courses_res.text, "html.parser")
                if ("login/index.php" in courses_res.url
                        and courses_soup.select_one("form#login, input[name='username']") is not None):
                    course_error = "Moodle's My courses page requires a new sign-in."
                else:
                    course_soups.append(courses_soup)
            except requests.RequestException:
                course_error = "Moodle's My courses page could not be loaded."

            courses_list.extend(extract_courses(*course_soups))
            if courses_list:
                course_error = ""

            events_soup = BeautifulSoup("", "html.parser")
            deadline_error = ""
            try:
                events_res = session.get(f"{BASE_URL}/calendar/view.php?view=upcoming", timeout=20)
                events_res.raise_for_status()
                events_soup = BeautifulSoup(events_res.text, "html.parser")
            except requests.RequestException:
                deadline_error = "Moodle calendar could not be loaded."

            courses_list.clear()
            courses_list.extend(extract_courses(*course_soups, events_soup))
            if courses_list:
                course_error = ""

            upcoming_deadlines.clear()
            upcoming_deadlines.extend(extract_deadlines(dashboard_soup, login_soup, events_soup))
            set_status("Loading your courses…", P["muted"])
            page.update()
            course_tasks, new_items = prefetch_courses(session, username, list(courses_list))
            merge_deadlines(upcoming_deadlines, course_tasks)
            resolve_deadline_dates(session, upcoming_deadlines)

            is_loading = False
            apply_user_settings(username)
            build_app_interface()
            show_new_content_alert(new_items)

        except requests.RequestException as ex:
            set_status(f"Connection error: {ex}", P["status_alert"])
            is_loading = False
            set_login_loading(False)
        except Exception as ex:
            set_status(f"Could not read Moodle data: {ex}", P["status_alert"])
            is_loading = False
            set_login_loading(False)

    # ------------------------------------------------------------------
    # Opening things: links, files, folders, pages
    # ------------------------------------------------------------------
    async def launch_external(url):
        await ft.UrlLauncher().launch_url(url)

    def open_external(url):
        page.run_task(launch_external, url)

    async def open_local_file(path):
        if page.platform in (ft.PagePlatform.ANDROID, ft.PagePlatform.IOS):
            await share_service.share_files([ft.ShareFile(path=path)], title=os.path.basename(path))
        elif os.name == "nt":
            os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])

    def show_web_link_dialog(title, subtitle, url, button_label):
        """Web mode: a real link button is a fresh tap, so browsers never block it."""
        page.show_dialog(ice_dialog(
            title, txt(subtitle, 14),
            [close_button(),
             ft.FilledButton(
                 content=button_label, icon=ft.Icons.OPEN_IN_NEW_ROUNDED, url=url,
                 on_click=lambda _: page.pop_dialog(),
                 style=ft.ButtonStyle(
                     bgcolor=P["accent"], color=P["accent_ink"],
                     shape=ft.RoundedRectangleBorder(radius=14, side=ft.BorderSide(1, P["accent"])),
                     text_style=ft.TextStyle(font_family=F_BODY_X)))]))

    async def deliver_text_file(name, text, title="Your file is ready"):
        """Hand a generated text file (e.g. .ics) to the visitor on any platform."""
        try:
            if page.web:
                public_path, shown_name = proxy.publish_text(name, text)
                show_web_link_dialog(title, shown_name, public_path, "Download")
                return
            base = (await paths_service.get_downloads_directory()
                    or await paths_service.get_application_documents_directory())
            folder = os.path.join(base, "EAEAT")
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, name)
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(text)
            show_snack(f"Saved to {path}")
            await open_local_file(path)
        except Exception as ex:
            show_snack(f"Could not create the file: {ex}")

    async def download_and_open(url, title):
        show_snack(f"Downloading {title}…")
        if page.web:
            # Web visitors have no Moodle cookies. Steps 1+2 of the proxy run on the server
            # (fetch with THIS visitor's session -> publish under a random URL)...
            try:
                public_path, name = await asyncio.to_thread(proxy.fetch_and_publish, url)
                # ...and step 3: hand the visitor a link to OUR copy (needs no Moodle login).
                show_web_link_dialog("Your file is ready", name, public_path, "Open / save")
            except FileTooLarge as ex:
                show_snack(str(ex))
            except Exception as ex:
                show_snack(f"Download failed: {ex}")
            return
        try:
            base = (await paths_service.get_downloads_directory()
                    or await paths_service.get_application_documents_directory())
            path = await asyncio.to_thread(
                download_moodle_file, session, url, os.path.join(base, "EAEAT"))
            show_snack(f"Saved to {path}")
            await open_local_file(path)
        except Exception as ex:
            show_snack(f"Download failed: {ex}")

    async def open_folder(item):
        show_snack("Opening folder…")
        try:
            files = await asyncio.to_thread(fetch_folder_files, session, item["url"])
        except Exception as ex:
            show_snack(f"Could not open folder: {ex}")
            return

        def pick(file):
            page.pop_dialog()
            page.run_task(download_and_open, file["url"], file["name"])

        rows = [
            ft.ListTile(
                leading=ft.Icon(ft.Icons.INSERT_DRIVE_FILE_ROUNDED, color=P["accent"]),
                title=txt(f["name"], 14),
                trailing=ft.Icon(ft.Icons.DOWNLOAD_ROUNDED, size=18, color=P["text"]),
                on_click=lambda _, f=f: pick(f))
            for f in files
        ] or [txt("This folder is empty.", 14, P["muted"])]
        page.show_dialog(ice_dialog(
            item["name"],
            ft.Container(ft.Column(rows, scroll=ft.ScrollMode.AUTO, tight=True),
                         width=420, height=min(64 * len(rows) + 8, 420)),
            [close_button()]))

    async def open_link(item):
        try:
            target = await asyncio.to_thread(resolve_external_link, session, item["url"])
        except Exception:
            target = item["url"]
        if page.web:
            show_web_link_dialog("Link ready", item["name"], target, "Open link")
            return
        await launch_external(target)

    async def open_page_activity(item):
        try:
            text = await asyncio.to_thread(fetch_page_text, session, item["url"])
        except Exception as ex:
            show_snack(f"Could not open page: {ex}")
            return
        page.show_dialog(ice_dialog(
            item["name"],
            ft.Container(
                ft.Column([ft.Text(text or "This page has no text.", selectable=True,
                                   color=P["text"], font_family=F_BODY)],
                          scroll=ft.ScrollMode.AUTO),
                width=420, height=380),
            [close_button()]))

    async def open_activity_details(task):
        show_snack("Loading details…")
        try:
            info = await asyncio.to_thread(fetch_activity_details, session, task["url"])
        except Exception as ex:
            show_snack(f"Could not load details: {ex}")
            return

        def pick(file):
            page.pop_dialog()
            page.run_task(download_and_open, file["url"], file["name"])

        parts = [ft.Text(info["text"] or "No description on this page.", selectable=True,
                         color=P["text"], font_family=F_BODY, size=13)]
        if info["files"]:
            parts.append(txt("Attached files", 14, font=F_DISPLAY_2))
            parts += [ft.ListTile(
                leading=ft.Icon(ft.Icons.INSERT_DRIVE_FILE_ROUNDED, color=P["accent"]),
                title=txt(f["name"], 13), trailing=ft.Icon(ft.Icons.DOWNLOAD_ROUNDED, size=18, color=P["text"]),
                on_click=lambda _, f=f: pick(f)) for f in info["files"]]
        page.show_dialog(ice_dialog(
            task["title"], ft.Container(ft.Column(parts, scroll=ft.ScrollMode.AUTO, spacing=8),
                                        width=420, height=380), [close_button()]))

    def open_material(item):
        kind = item["kind"]
        if kind == "folder":
            page.run_task(open_folder, item)
        elif kind == "link":
            page.run_task(open_link, item)
        elif kind == "page":
            page.run_task(open_page_activity, item)
        else:
            page.run_task(download_and_open, item["url"], item["name"])

    # ------------------------------------------------------------------
    # Countdown ticker, reminders, background refresh
    # ------------------------------------------------------------------
    def user_prefix():
        return f"{user_data['username']}|"

    def all_items():
        """Moodle deadlines + the student's own reminders, soonest first."""
        items = list(upcoming_deadlines) + custom_store.list(user_data["username"])
        sort_by_deadline(items)
        return items

    def show_reminder_alert(fired):
        lines = [txt(f"{title}\n{describe_offset(hours)} · due {due:%a %d %b, %I:%M %p}", 14)
                 for title, hours, due in fired]
        page.show_dialog(ice_dialog(
            "Deadline reminder", ft.Column(lines, tight=True, spacing=12),
            [ice_button("Got it", lambda _: page.pop_dialog(), height=42)]))

    async def ticker():
        last_check = 0.0
        while session_alive["on"]:
            now = datetime.now()
            touched = False
            for labels in countdown_labels.values():
                for updater, due in list(labels):
                    updater(due - now)
                    touched = True
            if touched:
                try:
                    page.update()
                except Exception:
                    pass
            if time.monotonic() - last_check > 15:
                last_check = time.monotonic()
                if user_data["username"]:
                    fired = reminder_store.pop_due(user_prefix())
                    if fired:
                        show_reminder_alert(fired)
            await asyncio.sleep(1)

    def show_new_content_alert(new_items):
        if not new_items:
            return
        by_course = {}
        for item in new_items:
            by_course.setdefault(item["course"], []).append(item)
        controls, shown = [], 0
        for course_title, items in by_course.items():
            controls.append(txt(course_name(course_title), 14, font=F_DISPLAY_2))
            for item in items:
                if shown >= 12:
                    break
                controls.append(txt(f"• {item['title']}  ({item['where']})", 13, font=F_BODY))
                shown += 1
        if len(new_items) > shown:
            controls.append(txt(f"…and {len(new_items) - shown} more", 12, P["muted"]))
        page.show_dialog(ice_dialog(
            "New in your courses", ft.Column(controls, tight=True, spacing=6, width=380),
            [ice_button("Great", lambda _: page.pop_dialog(), height=42)],
            scrollable=True))

    def refresh_dashboard():
        """Rebuild the Overview page in place (when it is the one on screen)."""
        if ui.get("host") is not None and nav_state["tab"] == 0 and nav_state["course"] is None:
            swap(build_assignments_page(), animate=False)

    def refresh_all_courses():
        if not user_data["username"]:
            return []
        course_tasks, new_items = prefetch_courses(
            session, user_data["username"], list(courses_list))
        if course_tasks:
            merge_deadlines(upcoming_deadlines, course_tasks)
            resolve_deadline_dates(session, upcoming_deadlines)
        refresh_dashboard()
        return new_items

    async def auto_refresh_loop():
        while session_alive["on"]:
            await asyncio.sleep(REFRESH_MINUTES * 60)
            if not session_alive["on"] or not user_data["username"]:
                continue
            try:
                new_items = await asyncio.to_thread(refresh_all_courses)
            except Exception:
                continue
            show_new_content_alert(new_items)

    def start_ticker():
        if not ticker_state["running"]:
            ticker_state["running"] = True
            page.run_task(ticker)
            page.run_task(auto_refresh_loop)

    def open_custom_hours_dialog(task, on_saved):
        due = task["due"]
        key = user_prefix() + task["url"]
        current = reminder_store.get_offsets(key)
        presets = (24, 48, 72)
        field = ice_field("Hours or days before (e.g. 6, 12, 1.5d)", ft.Icons.TIMER_OUTLINED)
        field.value = ", ".join(f"{h:g}" for h in current if h not in presets)

        def save(_):
            offsets = [h for h in current if h in presets] + parse_custom_offsets(field.value)
            offsets = sorted(set(offsets))
            reminder_store.set_offsets(key, task["title"], due, offsets)
            page.pop_dialog()
            show_snack("Reminders saved." if offsets else "Reminders removed.")
            on_saved()

        page.show_dialog(ice_dialog(
            "Custom reminder",
            ft.Column([txt(task["title"], 14), field], tight=True, spacing=12, width=340),
            [close_button("Cancel"), ice_button("Save", save, height=42)]))

    # ------------------------------------------------------------------
    # Page transitions (fade + slide) between screens
    # ------------------------------------------------------------------
    swap_gen = {"n": 0}

    async def _swap_async(content, direction, animate):
        host = ui.get("host")
        if host is None:
            return

        def push():
            try:
                host.update()
            except Exception:
                pass  # the shell was replaced (e.g. logout) while animating

        swap_gen["n"] += 1
        me = swap_gen["n"]
        if animate and prefs["motion"]:
            host.opacity = 0
            host.offset = ft.Offset(-0.06 * direction, 0)
            push()
            await asyncio.sleep(0.13)
            if me != swap_gen["n"]:
                return  # a newer navigation took over
            host.animate_offset = None  # jump to the entry side without animating
            host.offset = ft.Offset(0.06 * direction, 0)
            host.content = content
            push()
            await asyncio.sleep(0.04)
            if me != swap_gen["n"]:
                return
            host.animate_offset = anim(240, ft.AnimationCurve.EASE_OUT_CUBIC)
            host.opacity = 1
            host.offset = ft.Offset(0, 0)
            push()
        else:
            host.content = content
            host.opacity = 1
            host.offset = ft.Offset(0, 0)
            push()

    def swap(content, direction=1, animate=True):
        page.run_task(_swap_async, content, direction, animate)

    # ------------------------------------------------------------------
    # Assignment / quiz / reminder card (expands to show countdown + reminders)
    # ------------------------------------------------------------------
    KIND_STYLE = {
        "Assignment": (ICE_CYAN, ft.Icons.ASSIGNMENT_ROUNDED),
        "Quiz": (ICE_SKY, ft.Icons.QUIZ_ROUNDED),
        "Reminder": (ICE_STEEL, ft.Icons.EVENT_AVAILABLE_ROUNDED),
    }

    def short_remaining(delta):
        total = int(delta.total_seconds())
        if total <= 0:
            return "Passed"
        days, rem = divmod(total, 86400)
        hours, rem = divmod(rem, 3600)
        minutes, seconds = divmod(rem, 60)
        if days:
            return f"{days}d {hours}h left"
        if hours:
            return f"{hours}h {minutes}m left"
        return f"{minutes}m {seconds:02d}s left"

    def urgency_style(delta):
        if delta.total_seconds() <= 0:
            return P["surface_soft"], P["muted"], False
        if delta < timedelta(days=1):
            return P["accent"], P["accent_ink"], True
        if delta < timedelta(days=3):
            return ICE_STEEL, ICE_CYAN, False
        return P["surface_soft"], P["text"], False

    def build_task_card(task, group, fresh=False):
        due = task.get("due")
        kcolor, kicon = KIND_STYLE.get(task["kind"], (P["accent"], ft.Icons.EVENT_ROUNDED))
        k_ink = contrast_ink(kcolor)
        key = user_prefix() + task["url"]
        is_custom = bool(task.get("custom"))
        passed = bool(due and due <= datetime.now())
        state = {"open": False, "done": progress_store.is_done(user_data["username"], task["url"])}

        # --- live countdown -----------------------------------------------------
        urgency_text = txt("", 11, P["text"], F_BODY_X)
        urgency = ft.Container(
            content=urgency_text, bgcolor=P["surface_soft"], border=line(1, P["line_strong"]),
            border_radius=20, padding=ft.Padding(left=9, top=3, right=9, bottom=3),
            visible=bool(due))
        digits = {k: ft.Text("00", size=21, color=P["accent"], font_family=F_DISPLAY) for k in "dhms"}

        def digit_box(k, label):
            return ft.Column(
                [ft.Container(content=digits[k], width=58, height=54, alignment=ft.Alignment.CENTER,
                              bgcolor=P["surface_soft"], border=line(1, P["line_strong"]),
                              border_radius=12,
                              shadow=neon_glow(alpha=0.14, blur=12, spread=0)),
                 txt(label, 11, P["muted"], F_BODY_X)],
                spacing=5, horizontal_alignment=ft.CrossAxisAlignment.CENTER)

        def colon():
            return ft.Container(content=txt(":", 22, P["accent"], F_DISPLAY),
                                margin=ft.Margin(left=0, top=0, right=0, bottom=18))

        def updater(delta):
            if state["done"]:
                urgency_text.value = "Done"
                urgency_text.color = P["accent_ink"]
                urgency.bgcolor = P["accent"]
                urgency.border = line(1, P["accent"])
                urgency.shadow = neon_glow(alpha=0.22, blur=12, spread=0)
            else:
                bg, fg, glow_on = urgency_style(delta)
                urgency_text.value = short_remaining(delta)
                urgency_text.color = fg
                urgency.bgcolor = bg
                urgency.border = line(1, P["accent"] if glow_on else P["line_strong"])
                urgency.shadow = neon_glow(alpha=0.24, blur=12, spread=0) if glow_on else None
            t = max(int(delta.total_seconds()), 0)
            d, r = divmod(t, 86400)
            h, r = divmod(r, 3600)
            m, s = divmod(r, 60)
            digits["d"].value, digits["h"].value = f"{d:02d}", f"{h:02d}"
            digits["m"].value, digits["s"].value = f"{m:02d}", f"{s:02d}"

        if due:
            updater(due - datetime.now())
            countdown_labels[group].append((updater, due))
            countdown_row = ft.Row(
                [digit_box("d", "Days"), colon(), digit_box("h", "Hours"), colon(),
                 digit_box("m", "Mins"), colon(), digit_box("s", "Secs")],
                alignment=ft.MainAxisAlignment.CENTER, spacing=6)
        else:
            countdown_row = txt("No due date found for this item.", 13, P["muted"])

        # --- reminder toggles (1 / 2 / 3 days before + custom) -----------------------
        bell = ft.Icon(ft.Icons.NOTIFICATIONS_ACTIVE_ROUNDED, size=18, color=P["accent"], visible=False)
        done_badge = chip("DONE", P["accent"], P["accent_ink"], size=10, glow=True)
        done_badge.visible = state["done"] and not due
        chips_row = ft.Row(wrap=True, spacing=8, run_spacing=8)

        def rebuild_chips():
            current = reminder_store.get_offsets(key)
            chips = []

            def make(label, active, on_tap):
                box = ft.Container(
                    content=txt(label, 12, P["accent_ink"] if active else P["text"], F_BODY_X),
                    bgcolor=P["accent"] if active else P["surface_soft"],
                    border=line(1, P["accent"] if active else P["line_strong"]), border_radius=20,
                    padding=ft.Padding(left=12, top=7, right=12, bottom=7),
                    shadow=neon_glow(alpha=0.22, blur=12, spread=0) if active else None)
                return press(box, on_tap)

            for hours, label in ((24, "1 day"), (48, "2 days"), (72, "3 days")):
                chips.append(make(label, hours in current, lambda _, h=hours: toggle_preset(h)))
            extra = [h for h in current if h not in (24, 48, 72)]
            chips.append(make("Custom" + (f" ({', '.join(f'{h:g}h' for h in extra)})" if extra else ""),
                              bool(extra), lambda _: open_custom_hours_dialog(task, after_custom)))
            chips_row.controls = chips
            bell.visible = bool(current)

        def after_custom():
            rebuild_chips()
            page.update()

        def toggle_preset(hours):
            if passed or not due:
                show_snack("This deadline has already passed.")
                return
            current = reminder_store.get_offsets(key)
            new = [h for h in current if h != hours] if hours in current else current + [hours]
            reminder_store.set_offsets(key, task["title"], due, sorted(set(new)))
            rebuild_chips()
            page.update()

        rebuild_chips()

        # --- completion + action buttons ------------------------------------------------
        done_btn_text = txt("Completed" if state["done"] else "Mark done", 13,
                            P["accent_ink"] if state["done"] else P["text"], F_BODY_X)
        done_btn_icon = ft.Icon(
            ft.Icons.CHECK_CIRCLE_ROUNDED if state["done"] else ft.Icons.CHECK_CIRCLE_OUTLINE_ROUNDED,
            size=17, color=P["accent_ink"] if state["done"] else P["text"])
        done_btn_box = ft.Container(
            content=ft.Row([done_btn_icon, done_btn_text], spacing=6, tight=True,
                           alignment=ft.MainAxisAlignment.CENTER),
            bgcolor=P["accent"] if state["done"] else P["surface_soft"],
            border=line(1, P["accent"] if state["done"] else P["line_strong"]),
            border_radius=14, height=40,
            padding=ft.Padding(left=14, top=0, right=14, bottom=0),
            shadow=neon_glow(alpha=0.22, blur=12, spread=0) if state["done"] else None,
            alignment=ft.Alignment.CENTER,
        )

        def toggle_done(_):
            now_done = progress_store.toggle(user_data["username"], task["url"])
            state["done"] = now_done
            done_btn_text.value = "Completed" if now_done else "Mark done"
            done_btn_text.color = P["accent_ink"] if now_done else P["text"]
            done_btn_icon.icon = (ft.Icons.CHECK_CIRCLE_ROUNDED if now_done
                                  else ft.Icons.CHECK_CIRCLE_OUTLINE_ROUNDED)
            done_btn_icon.color = P["accent_ink"] if now_done else P["text"]
            done_btn_box.bgcolor = P["accent"] if now_done else P["surface_soft"]
            done_btn_box.border = line(1, P["accent"] if now_done else P["line_strong"])
            done_btn_box.shadow = neon_glow(alpha=0.22, blur=12, spread=0) if now_done else None
            done_badge.visible = now_done and not due
            if due:
                updater(due - datetime.now())
            refresh_progress_card()
            page.update()

        def delete_custom(_):
            if due:
                reminder_store.set_offsets(key, task["title"], due, [])
            custom_store.delete(user_data["username"], task["url"])
            show_snack("Reminder deleted.")
            refresh_dashboard()

        actions = [press(done_btn_box, toggle_done)]
        if is_custom:
            actions.append(ice_button("Delete", delete_custom, variant="secondary",
                                      icon=ft.Icons.DELETE_OUTLINE_ROUNDED, height=40))
        else:
            actions.append(ice_button("Open in Moodle", lambda _, u=task["url"]: open_external(u),
                                      height=40))
            actions.append(ice_button("Details & files",
                                      lambda _, t=task: page.run_task(open_activity_details, t),
                                      variant="secondary", icon=ft.Icons.ATTACH_FILE_ROUNDED, height=40))
        if due and not passed:
            actions.append(ice_button("Google Calendar",
                                      lambda _, t=task: open_external(gcal_template_url(t)),
                                      variant="secondary", icon=ft.Icons.CALENDAR_MONTH_ROUNDED,
                                      height=40))

        body = [countdown_row]
        if due:
            body.append(txt("Passed — no reminders needed." if passed else "Remind me before the deadline",
                            12, P["muted"]))
            if not passed:
                body.append(chips_row)
        body.append(ft.Row(actions, wrap=True, spacing=10, run_spacing=10))
        details = ft.Container(content=ft.Column(body, spacing=12), visible=False,
                               padding=ft.Padding(left=0, top=14, right=0, bottom=0))

        # --- header (always visible) -----------------------------------------------------
        tile = ft.Container(
            content=ft.Icon(kicon, size=22, color=k_ink), width=44, height=44, bgcolor=kcolor,
            border=line(1, P["line_strong"]), border_radius=14, alignment=ft.Alignment.CENTER)
        chevron = ft.Icon(ft.Icons.KEYBOARD_ARROW_DOWN_ROUNDED, color=P["text"])
        subtitle = course_name(task.get("course", ""))
        if due:
            subtitle += f" · {due:%a %d %b, %I:%M %p}" + (" (approx.)" if task.get("approx") else "")
        header = ft.Row(
            [tile,
             ft.Column([txt(task["title"], 15, font=F_BODY_X, max_lines=2, overflow=ft.TextOverflow.ELLIPSIS),
                        txt(subtitle, 12, P["muted"], F_BODY, max_lines=2)], spacing=3, expand=True),
             ft.Column([urgency, done_badge, chip("NEW", P["accent"], P["accent_ink"], glow=True) if fresh else ft.Container(), bell],
                       spacing=4, horizontal_alignment=ft.CrossAxisAlignment.END),
             chevron],
            vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=12)

        card = glass_box(None, padding=14, clip_behavior=ft.ClipBehavior.HARD_EDGE)

        def toggle(_):
            state["open"] = not state["open"]
            card.animate_size = (anim(420, ft.AnimationCurve.EASE_OUT_BACK) if state["open"]
                                 else anim(280, ft.AnimationCurve.FAST_OUT_SLOWIN))
            details.visible = state["open"]
            chevron.icon = (ft.Icons.KEYBOARD_ARROW_UP_ROUNDED if state["open"]
                            else ft.Icons.KEYBOARD_ARROW_DOWN_ROUNDED)
            page.update()

        header_gd = press(card, toggle, content=header)
        card.content = ft.Column([header_gd, details], spacing=0)
        return card

    # ------------------------------------------------------------------
    # Page 1: Overview (Academic Progress + Calendar + Countdowns + AI Advisor)
    # ------------------------------------------------------------------
    WEEKDAYS = ["S", "M", "T", "W", "T", "F", "S"]

    def compute_progress_stats():
        items = all_items()
        done_urls = progress_store.completed_urls(user_data["username"])
        now = datetime.now()
        total = len(items)
        done = sum(1 for t in items if t.get("url") in done_urls)
        overdue = sum(1 for t in items if t.get("url") not in done_urls and t.get("due") and t["due"] <= now)
        pending = max(total - done - overdue, 0)
        due_48h = sum(
            1 for t in items
            if t.get("url") not in done_urls and t.get("due") and now < t["due"] <= now + timedelta(hours=48)
        )
        ratio = (done / total) if total else 0.0
        if total == 0:
            status = "Ready"
        elif overdue > 0:
            status = "Action Needed"
        elif due_48h > 0:
            status = "Due Soon"
        elif done == total:
            status = "All Caught Up"
        else:
            status = "On Track"
        today_name = DAYS[(date.today().weekday() + 1) % 7]
        today_classes = sum(
            1 for e in schedule_store.list(user_data["username"], "weekly")
            if e.get("day") == today_name
        )
        return {
            "total": total, "done": done, "pending": pending, "overdue": overdue,
            "ratio": ratio, "pct": int(round(ratio * 100)), "status": status,
            "today_classes": today_classes,
        }

    def refresh_progress_card():
        holder = ui.get("progress_holder")
        if holder is None:
            return
        st = compute_progress_stats()
        ui["prog_pct"].value = f"{st['pct']}%"
        ui["prog_bar"].value = st["ratio"]
        ui["prog_status"].content.value = st["status"].upper()
        ui["prog_sub"].value = (
            f"{st['done']} of {st['total']} tasks completed · {st['today_classes']} class{'es' if st['today_classes'] != 1 else ''} today"
            if st["total"] else f"No tracked tasks yet · {st['today_classes']} class{'es' if st['today_classes'] != 1 else ''} today"
        )
        ui["prog_done"].value = str(st["done"])
        ui["prog_pending"].value = str(st["pending"])
        ui["prog_overdue"].value = str(st["overdue"])

    def build_progress_card():
        ui["prog_pct"] = ft.Text("0%", size=28, color=P["accent"], font_family=F_DISPLAY)
        ui["prog_status"] = chip("ON TRACK", P["accent"], P["accent_ink"], size=10, glow=True)
        ui["prog_sub"] = txt("", 12, P["muted"], F_BODY)
        ui["prog_bar"] = ft.ProgressBar(
            value=0, bar_height=10, color=P["accent"],
            bgcolor=rgba(ICE_SKY, 0.22), border_radius=6,
        )
        ui["prog_done"] = ft.Text("0", size=18, color=P["text"], font_family=F_DISPLAY)
        ui["prog_pending"] = ft.Text("0", size=18, color=P["text"], font_family=F_DISPLAY)
        ui["prog_overdue"] = ft.Text("0", size=18, color=P["text"], font_family=F_DISPLAY)

        def mini_stat(num_ctrl, label, highlight=False):
            return ft.Container(
                content=ft.Column([num_ctrl, txt(label, 10, P["muted"], F_BODY_X)],
                                  spacing=2, horizontal_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor=P["surface_soft"],
                border=line(1, P["accent"] if highlight else P["line"]),
                border_radius=14, padding=ft.Padding(left=8, top=10, right=8, bottom=10),
                expand=1,
            )

        card = glass_box(
            ft.Column([
                ft.Row([
                    ft.Column([heading("Academic Progress", 18), ui["prog_sub"]], spacing=2, expand=True),
                    ui["prog_status"],
                ], vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ft.Row([
                    ui["prog_pct"],
                    ft.Container(content=ui["prog_bar"], expand=True),
                ], vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=14),
                ft.Row([
                    mini_stat(ui["prog_done"], "DONE"),
                    mini_stat(ui["prog_pending"], "PENDING"),
                    mini_stat(ui["prog_overdue"], "OVERDUE", highlight=True),
                ], spacing=10),
            ], spacing=12),
            padding=16, glow=True,
        )
        ui["progress_holder"] = card
        refresh_progress_card()
        return card

    def day_counts():
        counts = {}
        for t in all_items():
            if t.get("due"):
                counts[t["due"].date()] = counts.get(t["due"].date(), 0) + 1
        return counts

    def day_cell(d, counts, month=None, compact=False):
        selected = cal["selected"] == d
        today = d == date.today()
        dim = month is not None and d.month != month
        fg = P["accent_ink"] if selected else (P["muted"] if dim else P["text"])
        parts = []
        if not compact:
            parts.append(txt(WEEKDAYS[(d.weekday() + 1) % 7], 10, P["accent_ink"] if selected else P["muted"], F_BODY_X))
        parts.append(ft.Text(str(d.day), size=13 if compact else 16, color=fg, font_family=F_DISPLAY_2))
        dot_color = (P["accent_ink"] if selected else P["accent"]) if counts.get(d) else None
        parts.append(ft.Container(width=6, height=6, border_radius=3, bgcolor=dot_color))
        box = ft.Container(
            content=ft.Column(parts, spacing=2, horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                              alignment=ft.MainAxisAlignment.CENTER),
            height=44 if compact else 66,
            bgcolor=P["accent"] if selected else (P["surface_soft"] if today else None),
            border=line(1, P["accent"] if selected else (P["line_strong"] if today else rgba(ICE_SKY, 0.0))),
            border_radius=14,
            shadow=neon_glow(alpha=0.26, blur=14, spread=0) if selected else None,
            alignment=ft.Alignment.CENTER)
        gd = press(box, lambda _, d=d: select_day(d))
        gd.expand = 1
        return gd

    def build_day_focus_panel(anchor, counts):
        day_name = DAYS[(anchor.weekday() + 1) % 7]
        classes = sorted(
            [e for e in schedule_store.list(user_data["username"], "weekly") if e.get("day") == day_name],
            key=lambda e: e.get("start", ""),
        )
        due_n = counts.get(anchor, 0)
        class_rows = [
            ft.Container(
                content=ft.Row([
                    txt(f"{fmt_time(e['start'])}–{fmt_time(e['end'])}", 11, P["accent"], F_BODY_X),
                    txt(e["subject"], 13, P["text"], F_BODY_X, expand=True, max_lines=1,
                        overflow=ft.TextOverflow.ELLIPSIS),
                    txt(e.get("room", ""), 11, P["muted"], F_BODY),
                ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor=P["surface_soft"], border=line(1, P["line"]), border_radius=12,
                padding=ft.Padding(left=10, top=7, right=10, bottom=7),
            )
            for e in classes[:4]
        ]
        summary = txt(
            f"{anchor:%A, %d %b} · {due_n} due · {len(classes)} class{'es' if len(classes) != 1 else ''}",
            13, P["text"], F_BODY_B,
        )
        items = [summary] + (class_rows if class_rows else [txt("No classes on this weekday.", 12, P["muted"], F_BODY)])
        return ft.Column(items, spacing=8)

    def refresh_calendar():
        counts = day_counts()
        anchor = cal["anchor"]
        mode = cal["mode"]
        ws = week_start(anchor)
        ui["cal_title"].value = f"{anchor:%a %d %b}" if mode == "day" else f"{anchor:%B %Y}"

        mode_pills = []
        for m_key, m_label in (("day", "Day"), ("week", "Week"), ("month", "Month")):
            on = mode == m_key
            pill = ft.Container(
                content=txt(m_label, 11, P["accent_ink"] if on else P["muted"], F_BODY_X),
                bgcolor=P["accent"] if on else None,
                border_radius=14,
                padding=ft.Padding(left=10, top=5, right=10, bottom=5),
                shadow=neon_glow(alpha=0.22, blur=10, spread=0) if on else None,
            )
            mode_pills.append(press(pill, lambda _, k=m_key: set_calendar_mode(k)))
        ui["cal_modes"].controls = mode_pills

        ui["cal_day"].content = build_day_focus_panel(anchor, counts)
        ui["cal_strip"].controls = [day_cell(ws + timedelta(days=i), counts) for i in range(7)]
        grid = month_grid(anchor)
        rows = [ft.Row([ft.Container(content=txt(w, 11, P["muted"], F_BODY_X), expand=1,
                                     alignment=ft.Alignment.CENTER) for w in WEEKDAYS])]
        for r in range(6):
            rows.append(ft.Row([day_cell(d, counts, month=anchor.month, compact=True)
                                for d in grid[r * 7:(r + 1) * 7]], spacing=2))
        ui["cal_month"].controls = rows
        ui["cal_day"].visible = mode == "day"
        ui["cal_strip"].visible = mode == "week"
        ui["cal_month"].visible = mode == "month"

    def set_calendar_mode(mode):
        cal["mode"] = mode
        if mode == "day":
            cal["selected"] = cal["anchor"]
        ui["cal_card"].animate_size = anim(320, ft.AnimationCurve.EASE_OUT_CUBIC)
        refresh_calendar()
        render_list()
        page.update()

    def select_day(d):
        cal["selected"] = None if cal["selected"] == d else d
        if cal["selected"]:
            cal["anchor"] = cal["selected"]
        refresh_calendar()
        render_list()
        page.update()

    def move_calendar(step):
        if cal["mode"] == "month":
            cal["anchor"] = shift_month(cal["anchor"], step)
        elif cal["mode"] == "day":
            cal["anchor"] = cal["anchor"] + timedelta(days=step)
            cal["selected"] = cal["anchor"]
            render_list()
        else:
            cal["anchor"] = cal["anchor"] + timedelta(days=7 * step)
        refresh_calendar()
        page.update()

    def build_calendar_card():
        ui["cal_title"] = ft.Text("", size=18, color=P["text"], font_family=F_DISPLAY)
        ui["cal_modes"] = ft.Row(spacing=2, tight=True)
        mode_shell = ft.Container(
            content=ui["cal_modes"],
            bgcolor=P["surface_soft"], border=line(1, P["line"]), border_radius=16, padding=3,
        )
        ui["cal_day"] = ft.Container(visible=False)
        ui["cal_strip"] = ft.Row(spacing=2)
        ui["cal_month"] = ft.Column(spacing=2, visible=False)
        header = ft.Row(
            [ui["cal_title"], ft.Container(expand=True),
             mode_shell,
             round_button(ft.Icons.CHEVRON_LEFT_ROUNDED, lambda _: move_calendar(-1), size=32),
             round_button(ft.Icons.CHEVRON_RIGHT_ROUNDED, lambda _: move_calendar(1), size=32)],
            vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=6)
        ui["cal_card"] = glass_box(
            ft.Column([header, ui["cal_day"], ui["cal_strip"], ui["cal_month"]], spacing=10),
            padding=14, clip_behavior=ft.ClipBehavior.HARD_EDGE)
        refresh_calendar()
        return ui["cal_card"]

    def toggle_past(event):
        ui_state["show_past"] = bool(event.control.value)
        render_list()
        page.update()

    def render_list():
        countdown_labels["dashboard"].clear()
        items, now, selected = all_items(), datetime.now(), cal["selected"]
        if selected:
            shown = [t for t in items if t.get("due") and t["due"].date() == selected]
            top = ft.Row(
                [heading(f"{selected:%a %d %b}", 18), chip(f"{len(shown)} due", P["accent"], P["accent_ink"], glow=True),
                 ft.Container(expand=True),
                 ice_button("Show all", lambda _: select_day(selected), variant="secondary", height=34)],
                vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=8)
        else:
            shown = [t for t in items if ui_state["show_past"] or t.get("due") is None or t["due"] > now]
            top = ft.Row(
                [heading("Deadlines", 18), ft.Container(expand=True), txt("Show past", 12, P["muted"]),
                 ft.Switch(value=ui_state["show_past"], on_change=toggle_past,
                           active_track_color=P["accent"], thumb_color=P["accent_ink"],
                           inactive_track_color=P["surface_soft"])],
                vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=8)
        cards = [build_task_card(t, "dashboard") for t in shown]
        if not cards:
            message = ("Nothing due on this day." if selected
                       else deadline_error or "No upcoming deadlines. Enjoy the break!")
            cards = [ft.Container(
                content=ft.Column([doodle("doodles/book.svg", 56), txt(message, 14, P["muted"],
                                   text_align=ft.TextAlign.CENTER)],
                                  horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=10),
                alignment=ft.Alignment.CENTER, padding=24)]
        ui["list_holder"].content = ft.Column([top, *cards], spacing=14)

    def open_ai_assistant_dialog(_=None):
        model_name = active_gemini_model()
        chat_col = ft.Column(spacing=10, scroll=ft.ScrollMode.AUTO, auto_scroll=True)
        chat_holder = ft.Container(
            content=chat_col,
            height=240,
            bgcolor=P["surface_soft"],
            border=line(1, P["line"]),
            border_radius=16,
            padding=12,
        )
        prompt_field = ice_field("Ask about deadlines, priorities, or today's classes…", ft.Icons.AUTO_AWESOME_ROUNDED)
        prompt_field.expand = True
        spinner = ft.ProgressRing(width=18, height=18, stroke_width=2.5, color=P["accent"], visible=False)
        status_label = txt("", 11, P["muted"], F_BODY)

        key_field = ice_field("Paste Google AI Studio GEMINI_API_KEY", ft.Icons.KEY_ROUNDED, password=True)
        key_field.expand = True
        key_banner = ft.Container(visible=False)

        def refresh_key_banner():
            has_key = bool(active_gemini_key())
            key_banner.visible = not has_key
            status_label.value = (
                f"Model: {model_name} · Live academic context"
                if has_key else f"Smart Priority Mode · Save a key for {model_name}"
            )

        def save_inline_key(_):
            raw_key = (key_field.value or "").strip()
            if not raw_key:
                show_snack("Paste your Gemini API key first.")
                return
            if user_data.get("username"):
                settings_store.update(user_data["username"], gemini_api_key=raw_key)
            else:
                os.environ["GEMINI_API_KEY"] = raw_key
            key_field.value = ""
            refresh_key_banner()
            show_snack("Gemini API key saved.")
            page.update()

        key_banner.content = ft.Container(
            content=ft.Column([
                txt("No GEMINI_API_KEY saved yet — paste one below or in Profile:", 12, P["text"], F_BODY_B),
                ft.Row([key_field, ice_button("Save Key", save_inline_key, height=44)], spacing=8),
            ], spacing=8),
            bgcolor=P["surface_soft"],
            border=line(1, P["line_strong"]),
            border_radius=14,
            padding=10,
        )

        def render_messages():
            if not ai_state["messages"]:
                chat_col.controls = [
                    ft.Container(
                        content=ft.Column([
                            ft.Icon(ft.Icons.AUTO_AWESOME_ROUNDED, size=32, color=P["accent"]),
                            txt("Ask anything about your upcoming assignments, overdue tasks, courses, or schedule.",
                                13, P["muted"], F_BODY, text_align=ft.TextAlign.CENTER),
                        ], horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=8),
                        alignment=ft.Alignment.CENTER, padding=24,
                    )
                ]
                return
            bubbles = []
            for m in ai_state["messages"]:
                is_user = m["role"] == "user"
                long_user = is_user and len(m["text"]) > 36
                bubble = ft.Container(
                    content=ft.Text(
                        m["text"], size=13, selectable=True,
                        color=P["accent_ink"] if is_user else P["text"],
                        font_family=F_BODY_B if is_user else F_BODY,
                    ),
                    bgcolor=P["accent"] if is_user else P["surface"],
                    border=line(1, P["accent"] if is_user else P["line_strong"]),
                    border_radius=14,
                    padding=ft.Padding(left=12, top=9, right=12, bottom=9),
                    margin=ft.Margin(left=0 if is_user else 0, top=0, right=0 if is_user else 16, bottom=0),
                    expand=(not is_user) or long_user,
                )
                row_items = [ft.Container(width=48), bubble] if long_user else [bubble]
                bubbles.append(ft.Row(
                    row_items,
                    alignment=ft.MainAxisAlignment.END if is_user else ft.MainAxisAlignment.START,
                ))
            chat_col.controls = bubbles

        async def run_ai(question):
            ai_state["busy"] = True
            spinner.visible = True
            page.update()
            items = all_items()
            done_urls = progress_store.completed_urls(user_data["username"])
            sched_entries = schedule_store.list(user_data["username"])
            recent = collect_recent_items(user_data["username"], courses_list)
            ctx = build_study_context(
                user_data["name"], courses_list, items, done_urls, sched_entries, recent
            )
            history_snapshot = list(ai_state["messages"][:-1])
            try:
                reply = await asyncio.to_thread(
                    ask_study_assistant, question, ctx, history_snapshot,
                    api_key=active_gemini_key(), model=active_gemini_model()
                )
            except StudyAssistantError as ex:
                if str(ex) == "NO_KEY":
                    reply = offline_study_advice(question, items, done_urls, sched_entries)
                else:
                    reply = f"AI Advisor notice: {ex}"
            except Exception as ex:
                reply = f"Could not reach AI Advisor: {ex}"
            ai_state["messages"].append({"role": "model", "text": reply})
            ai_state["busy"] = False
            spinner.visible = False
            render_messages()
            page.update()

        def submit_question(text_override=None):
            if ai_state["busy"]:
                return
            q = (text_override if text_override is not None else prompt_field.value or "").strip()
            if not q:
                return
            if text_override is None:
                prompt_field.value = ""
            ai_state["messages"].append({"role": "user", "text": q})
            render_messages()
            page.run_task(run_ai, q)

        def clear_chat(_):
            ai_state["messages"].clear()
            render_messages()
            page.update()

        prompt_field.on_submit = lambda _: submit_question()
        quick_prompts = [
            press(
                chip(q, P["surface_soft"], P["text"], size=11),
                lambda _, q=q: submit_question(q),
            )
            for q in ("What's due soon?", "What should I study first?", "Plan my day")
        ]

        refresh_key_banner()
        render_messages()
        dialog_w = min(540, max((page.width or 900) - 48, 320))
        page.show_dialog(ice_dialog(
            "Arcturus AI Study Assistant",
            ft.Container(
                content=ft.Column([
                    ft.Row([status_label, ft.Container(expand=True), spinner],
                           vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    key_banner,
                    ft.Row(quick_prompts, wrap=True, spacing=8, run_spacing=8),
                    chat_holder,
                    ft.Row([
                        prompt_field,
                        round_button(ft.Icons.SEND_ROUNDED, lambda _: submit_question(),
                                     bg=P["accent"], size=46, tooltip="Send", glow=True),
                    ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ], spacing=10, tight=True),
                width=dialog_w,
            ),
            [ice_button("Clear", clear_chat, variant="secondary", height=40), close_button()],
            scrollable=True,
        ))

    def open_add_reminder_dialog(_=None):
        base = cal["selected"] or date.today()
        title_f = ice_field("What should we remind you about?", ft.Icons.EDIT_NOTE_ROUNDED)
        date_f = ice_field("Date (YYYY-MM-DD)", ft.Icons.CALENDAR_TODAY_ROUNDED)
        time_f = ice_field("Time (HH:MM, 24h)", ft.Icons.ACCESS_TIME_ROUNDED)
        title_f.expand = True
        date_f.expand = True
        time_f.expand = True
        date_f.value, time_f.value = base.isoformat(), "09:00"
        error = txt("", 12, P["status_alert"])

        def save(_):
            title = (title_f.value or "").strip()
            try:
                due = datetime.strptime(
                    f"{date_f.value.strip()} {time_f.value.strip()}".translate(_AR_DIGITS),
                    "%Y-%m-%d %H:%M")
            except ValueError:
                error.value = "Use a date like 2026-11-20 and a time like 14:30."
                page.update()
                return
            if not title:
                error.value = "Give your reminder a name."
                page.update()
                return
            if due <= datetime.now():
                error.value = "Pick a time in the future."
                page.update()
                return
            custom_store.add(user_data["username"], title, due)
            page.pop_dialog()
            show_snack("Reminder added to your calendar.")
            cal["selected"], cal["anchor"] = due.date(), due.date()
            refresh_dashboard()

        page.show_dialog(ice_dialog(
            "New reminder",
            ft.Column([ft.Row([title_f]), ft.Row([date_f]), ft.Row([time_f]), error],
                      tight=True, spacing=12, width=360),
            [close_button("Cancel"), ice_button("Add", save, height=42)]))

    def open_sync_dialog(_=None):
        now = datetime.now()
        upcoming = [t for t in all_items() if t.get("due") and t["due"] > now]

        def export(_):
            page.pop_dialog()
            ics = build_ics(upcoming, lambda t: reminder_store.get_offsets(user_prefix() + t["url"]))
            page.run_task(deliver_text_file, "arcturus-deadlines.ics", ics, "Calendar file ready")

        page.show_dialog(ice_dialog(
            "Sync with Google Calendar",
            ft.Column([
                txt(f"{len(upcoming)} upcoming deadline(s) will be exported, each with the "
                    "reminders you set (1 day before if none).", 13, font=F_BODY),
                txt("1. Download the calendar file\n2. In Google Calendar open Settings → "
                    "Import & export → Import\n3. Pick the file. Importing again later updates "
                    "the same events instead of duplicating them.", 12, P["muted"], F_BODY),
            ], tight=True, spacing=12, width=360),
            [close_button(),
             ice_button("Open Google Calendar",
                        lambda _: open_external("https://calendar.google.com/calendar/u/0/r/settings/export"),
                        variant="secondary", height=42),
             ice_button("Download .ics", export, height=42)]))

    def avatar_image(size=44, border=2):
        src = f"avatars/{settings_store.get(user_data['username'])['avatar']}.svg"
        return ft.Container(content=doodle(src, size), width=size, height=size,
                            border=line(border, P["accent"]), border_radius=size / 2,
                            clip_behavior=ft.ClipBehavior.ANTI_ALIAS, bgcolor=P["surface_soft"],
                            shadow=neon_glow(alpha=0.20, blur=12, spread=0))

    def build_assignments_page():
        countdown_labels["dashboard"].clear()
        wide = is_wide_screen()
        first = (user_data["name"].split() or ["there"])[0]
        header = ft.Row(
            [ft.Column([display_heading("Overview", 28), txt(f"Hi {first}! Here's your academic pulse.", 13, P["muted"])],
                       spacing=2, expand=True),
             ft.GestureDetector(content=avatar_image(46), on_tap=lambda _: go_tab(2),
                                mouse_cursor=ft.MouseCursor.CLICK)],
            vertical_alignment=ft.CrossAxisAlignment.CENTER)
        add_btn = ice_button("Reminder", open_add_reminder_dialog, icon=ft.Icons.ADD_ROUNDED, height=44)
        sync_btn = ice_button("Google Calendar", open_sync_dialog, variant="secondary",
                              icon=ft.Icons.SYNC_ROUNDED, height=44)
        add_btn.expand = 1
        sync_btn.expand = 1

        recent = collect_recent_items(user_data["username"], courses_list)
        new_section = []
        if recent:
            new_section = [heading("New in your courses", 18)] + [
                press(glass_box(
                    ft.Row([ft.Container(content=ft.Icon(ft.Icons.NEW_RELEASES_ROUNDED, size=20, color=P["accent_ink"]),
                                         width=40, height=40, bgcolor=P["accent"], border=line(1, P["accent"]),
                                         border_radius=12, alignment=ft.Alignment.CENTER),
                            ft.Column([txt(r["title"], 14, font=F_BODY_X, max_lines=2),
                                       txt(f"{course_name(r['course']['title'])} · {r['where']}", 12, P["muted"], F_BODY)],
                                      spacing=2, expand=True),
                            chip("NEW", P["accent"], P["accent_ink"], glow=True)], spacing=12,
                           vertical_alignment=ft.CrossAxisAlignment.CENTER)),
                    lambda _, c=r["course"]: open_course_from_dashboard(c))
                for r in recent]

        ui["list_holder"] = ft.AnimatedSwitcher(
            content=ft.Container(), transition=ft.AnimatedSwitcherTransition.FADE,
            duration=240 if prefs["motion"] else 1, reverse_duration=160 if prefs["motion"] else 1)
        progress_card = build_progress_card()
        calendar_card = build_calendar_card()
        render_list()

        if wide:
            left_col = ft.Column(
                [progress_card, ft.Row([add_btn, sync_btn], spacing=12), *new_section],
                spacing=16, expand=5,
            )
            right_col = ft.Column(
                [calendar_card, ui["list_holder"]],
                spacing=16, expand=6,
            )
            bento = ft.Row(
                [left_col, right_col],
                spacing=18, vertical_alignment=ft.CrossAxisAlignment.START,
            )
            return ft.ListView(
                [header, bento],
                spacing=18, expand=True, padding=ft.Padding(left=26, top=24, right=26, bottom=90))

        return ft.ListView(
            [header, progress_card, calendar_card, ft.Row([add_btn, sync_btn], spacing=12),
             *new_section, ui["list_holder"]],
            spacing=16, expand=True, padding=ft.Padding(left=18, top=18, right=18, bottom=110))

    def open_course_from_dashboard(course):
        show_course(course)

    # ------------------------------------------------------------------
    # Page 2: Courses (+ course detail with categorised materials)
    # ------------------------------------------------------------------
    def new_count(course):
        cache = load_course_cache(user_data["username"], course["url"])
        if not cache:
            return 0
        urls = [i["url"] for items in cache["materials"].values() for i in items]
        urls += [t["url"] for t in cache["tasks"]]
        return sum(is_new(cache, u) for u in urls)

    def build_courses_page():
        wide = is_wide_screen()
        pad_x = 26 if wide else 18
        cards = []
        for index, course in enumerate(courses_list):
            name = course_name(course["title"])
            fresh = new_count(course)
            tint = DOODLE_TINTS[index % len(DOODLE_TINTS)]
            badge = chip(f"{fresh} NEW", P["accent"], P["accent_ink"], glow=True) if fresh else ft.Container()
            box = glass_box(
                ft.Column(
                    [ft.Row([ft.Container(content=doodle(course_doodle(name), 44), width=62, height=62,
                                          bgcolor=ICE_CYAN if P["is_dark"] else rgba(ICE_NAVY, 0.10),
                                          border=line(1, P["line_strong"]), border_radius=31,
                                          shadow=neon_glow(tint, alpha=0.22, blur=14, spread=0),
                                          alignment=ft.Alignment.CENTER),
                             ft.Container(expand=True), badge],
                            vertical_alignment=ft.CrossAxisAlignment.START),
                     ft.Text(name, size=18, color=P["text"], font_family=F_DISPLAY_2, max_lines=2,
                             overflow=ft.TextOverflow.ELLIPSIS),
                     txt(course_code(course["title"]) or "Moodle course", 11, P["muted"], F_BODY)],
                    spacing=10, alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                padding=16)
            cards.append(press(box, lambda _, c=course: show_course(c)))
        body = (ft.GridView(cards, max_extent=250 if wide else 210, child_aspect_ratio=1.0 if wide else 0.92,
                            spacing=16, run_spacing=16, expand=True,
                            padding=ft.Padding(left=pad_x, top=8, right=pad_x, bottom=96 if wide else 110))
                if cards else empty_state(course_error or "Your enrolled Moodle courses will appear here."))
        return ft.Column(
            [ft.Container(
                content=ft.Column([display_heading("Courses", 28),
                                   txt(f"{len(courses_list)} enrolled course{'s' if len(courses_list) != 1 else ''}",
                                       13, P["muted"])], spacing=2),
                padding=ft.Padding(left=pad_x, top=22, right=pad_x, bottom=8)),
             body],
            spacing=0, expand=True)

    def material_tile(item, course, content):
        icon, color = {
            "folder": (ft.Icons.FOLDER_ROUNDED, ICE_CYAN),
            "link": (ft.Icons.PLAY_ARROW_ROUNDED, ICE_STEEL),
            "page": (ft.Icons.ARTICLE_ROUNDED, ICE_SKY),
        }.get(item["kind"], (ft.Icons.INSERT_DRIVE_FILE_ROUNDED, ICE_NAVY if not P["is_dark"] else ICE_SKY))
        icon_ink = contrast_ink(color)
        action_icon = {"folder": ft.Icons.CHEVRON_RIGHT_ROUNDED, "page": ft.Icons.CHEVRON_RIGHT_ROUNDED,
                       "link": ft.Icons.OPEN_IN_NEW_ROUNDED}.get(item["kind"], ft.Icons.DOWNLOAD_ROUNDED)
        subtitle = " · ".join(v for v in (item["section"].strip(), item["badge"]) if v)
        new_chip = chip("NEW", P["accent"], P["accent_ink"], glow=True)
        new_chip.visible = is_new(content, item["url"])
        box = glass_box(
            ft.Row([ft.Container(content=ft.Icon(icon, size=22, color=icon_ink), width=44, height=44,
                                 bgcolor=color, border=line(1, P["line_strong"]), border_radius=12,
                                 alignment=ft.Alignment.CENTER),
                    ft.Column([txt(item["name"], 14, font=F_BODY_X, max_lines=3),
                               txt(subtitle, 11, P["muted"], F_BODY, visible=bool(subtitle))],
                              spacing=2, expand=True),
                    new_chip, ft.Icon(action_icon, size=20, color=P["text"])],
                   spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER), padding=12)

        def tap(_, i=item):
            if new_chip.visible:
                new_chip.visible = False
                mark_opened(user_data["username"], course["url"], i["url"], content)
                page.update()
            open_material(i)

        return press(box, tap)

    def build_course_page(course, content, note=""):
        countdown_labels["course"].clear()
        wide = is_wide_screen()
        pad_x = 26 if wide else 18
        sections = []  # (label, count, fresh, panel)

        def list_panel(controls, empty_text):
            if not controls:
                return empty_state(empty_text)
            return ft.ListView(controls, spacing=14, expand=True,
                               padding=ft.Padding(left=pad_x, top=10, right=pad_x, bottom=96 if wide else 110))

        order = [CAT_LECTURES, CAT_LABS, CAT_REFS, CAT_QBANK, CAT_EXAMS]
        for key in order:
            items = content["materials"][key]
            sections.append((CATEGORY_LABELS[key][0], len(items),
                             sum(is_new(content, i["url"]) for i in items),
                             list_panel([material_tile(i, course, content) for i in items],
                                        "Nothing here yet.")))
        tasks = content["tasks"]
        sections.append(("Assignments", len(tasks), sum(is_new(content, t["url"]) for t in tasks),
                         list_panel([build_task_card(t, "course", is_new(content, t["url"])) for t in tasks],
                                    "No assignments in this course.")))
        others = content["materials"][CAT_OTHER]
        if others:
            sections.append(("Other", len(others), sum(is_new(content, i["url"]) for i in others),
                             list_panel([material_tile(i, course, content) for i in others], "")))

        selected = min(ui_state["course_tab"], len(sections) - 1)
        switcher = ft.AnimatedSwitcher(
            content=sections[selected][3], transition=ft.AnimatedSwitcherTransition.FADE,
            duration=220 if prefs["motion"] else 1, expand=True)
        tabs_row = ft.Row(scroll=ft.ScrollMode.HIDDEN, spacing=10)

        def build_tabs():
            tabs = []
            for i, (label, count, fresh, _panel) in enumerate(sections):
                on = i == ui_state["course_tab"]
                parts = [txt(label, 13, P["accent_ink"] if on else P["text"], F_BODY_X),
                         txt(str(count), 12, P["accent_ink"] if on else P["muted"], F_BODY_X)]
                if fresh:
                    parts.append(ft.Container(
                        content=txt(str(fresh), 10, ICE_OBSIDIAN if not on else P["accent"], F_BODY_X),
                        bgcolor=P["accent_ink"] if on else P["accent"],
                        border=line(1, P["line_strong"]), border_radius=10,
                        padding=ft.Padding(left=6, top=1, right=6, bottom=1)))
                box = ft.Container(
                    content=ft.Row(parts, spacing=7, tight=True,
                                   vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    bgcolor=P["accent"] if on else P["surface"],
                    border=line(1, P["accent"] if on else P["line"]),
                    border_radius=22, padding=ft.Padding(left=14, top=8, right=14, bottom=8),
                    shadow=neon_glow(alpha=0.25, blur=14, spread=0) if on else None)
                tabs.append(press(box, lambda _, i=i: select_tab(i)))
            tabs_row.controls = tabs

        def select_tab(i):
            ui_state["course_tab"] = i
            build_tabs()
            switcher.content = sections[i][3]
            page.update()

        build_tabs()
        header = ft.Row(
            [round_button(ft.Icons.ARROW_BACK_ROUNDED, close_course),
             ft.Column([ft.Text(course_name(course["title"]), size=22, color=P["text"],
                                font_family=F_DISPLAY, max_lines=2, overflow=ft.TextOverflow.ELLIPSIS),
                        txt(note, 11, P["muted"], F_BODY, visible=bool(note))], spacing=2, expand=True),
             round_button(ft.Icons.REFRESH_ROUNDED, lambda _, c=course: refresh_course(c),
                          bg=P["accent"], tooltip="Check for new files", glow=True)],
            vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=12)
        return ft.Column(
            [ft.Container(header, padding=ft.Padding(left=pad_x, top=18, right=pad_x, bottom=0)),
             ft.Container(tabs_row, padding=ft.Padding(left=pad_x, top=4, right=pad_x, bottom=2)),
             switcher],
            spacing=12, expand=True)

    def render_course(course, content, note="", animate=False):
        swap(build_course_page(course, content, note), direction=1, animate=animate)

    def close_course(_=None):
        nav_state["course"] = None
        countdown_labels["course"].clear()
        swap(build_courses_page(), direction=-1)

    def load_course(course, cached, manual=False):
        username = user_data["username"]
        try:
            res = session.get(course["url"], timeout=30)
            res.raise_for_status()
            content = extract_course_content(parse_course_page(res), course["title"])
            missing = [t for t in content["tasks"] if t["due"] is None]
            if missing:
                with ThreadPoolExecutor(max_workers=5) as pool:
                    dues = pool.map(lambda t: fetch_due_datetime(session, t["url"]), missing)
                    for task, due in zip(missing, dues):
                        task["due"] = due
                sort_by_deadline(content["tasks"])
            previous = load_course_cache(username, course["url"])
            new_items = update_course_cache(username, course["url"], content, previous)
            if nav_state["course"] == course["url"]:
                render_course(course, content, f"Updated {datetime.now():%d %b, %I:%M %p}")
            if new_items:
                show_snack(f"{len(new_items)} new item(s) found in this course.")
            elif manual:
                show_snack("You're up to date.")
        except Exception as ex:
            if nav_state["course"] != course["url"]:
                return
            if cached:
                render_course(course, cached,
                              f"Offline — showing the copy saved {cached['saved']:%d %b, %I:%M %p}")
                if manual:
                    show_snack(f"Could not refresh: {ex}")
            else:
                swap(ft.Column([ft.Container(
                    ft.Row([round_button(ft.Icons.ARROW_BACK_ROUNDED, close_course)],
                           ), padding=ft.Padding(left=20, top=18, right=20, bottom=0)),
                    empty_state(f"Could not load this course: {ex}")], expand=True), animate=False)

    def refresh_course(course):
        show_snack("Checking for new files…")
        page.run_thread(load_course, course,
                        load_course_cache(user_data["username"], course["url"]), True)

    def show_course(course):
        countdown_labels["course"].clear()
        ui_state["course_tab"] = 0
        nav_state.update(tab=1, course=course["url"])
        set_nav(1)
        cached = load_course_cache(user_data["username"], course["url"])
        if cached:
            render_course(course, cached,
                          f"Saved copy from {cached['saved']:%d %b, %I:%M %p} — refreshing…", animate=True)
        else:
            swap(ft.Container(
                content=ft.Column([ft.ProgressRing(color=accent()), txt("Reading course content…", 14, P["muted"])],
                                  horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                                  alignment=ft.MainAxisAlignment.CENTER, spacing=14),
                alignment=ft.Alignment.CENTER, expand=True))
        page.run_thread(load_course, course, cached)

    # ------------------------------------------------------------------
    # Page 3: Profile & settings
    # ------------------------------------------------------------------
    def change_setting(**values):
        settings_store.update(user_data["username"], **values)
        apply_user_settings(user_data["username"])
        build_app_interface(start_tab=2)

    def build_profile_page():
        wide = is_wide_screen()
        s = settings_store.get(user_data["username"])
        now = datetime.now()
        due_soon = sum(1 for t in all_items() if t.get("due") and now < t["due"] < now + timedelta(days=7))
        fresh = len(collect_recent_items(user_data["username"], courses_list, limit=99))
        reminders = len([k for k in reminder_store.data if k.startswith(user_prefix())])
        model_name = os.environ.get("GEMINI_MODEL", GEMINI_DEFAULT_MODEL).strip()

        def pick_avatar(name):
            settings_store.update(user_data["username"], avatar=name)
            build_app_interface(start_tab=2)

        def avatar_choice(name, label):
            on = s["avatar"] == name
            box = ft.Container(
                content=ft.Column([doodle(f"avatars/{name}.svg", 64),
                                   txt(label, 13, P["accent_ink"] if on else P["text"], F_BODY_X)],
                                  horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=6),
                bgcolor=P["accent"] if on else P["surface_soft"],
                border=line(1, P["accent"] if on else P["line"]),
                border_radius=16, padding=12,
                shadow=neon_glow(alpha=0.26, blur=16, spread=0) if on else None, expand=True)
            gd = press(box, lambda _, n=name: pick_avatar(n))
            gd.expand = 1
            return gd

        def stat(value, label, glow_on=False):
            return glass_box(
                ft.Column([ft.Text(str(value), size=26, color=P["accent"], font_family=F_DISPLAY),
                           txt(label, 11, P["muted"], F_BODY_X)], spacing=0),
                padding=12, glow=glow_on, expand=True)

        def info_row(label, value):
            return ft.Row([txt(label, 13, P["muted"], F_BODY), ft.Container(expand=True),
                           txt(value, 13, font=F_BODY_X)])

        def toggle_row(label, hint, value, on_change):
            return ft.Row(
                [ft.Column([txt(label, 14, font=F_BODY_X), txt(hint, 11, P["muted"], F_BODY)], spacing=1, expand=True),
                 ft.Switch(value=value, on_change=on_change, active_track_color=P["accent"],
                           thumb_color=P["accent_ink"], inactive_track_color=P["surface_soft"])],
                vertical_alignment=ft.CrossAxisAlignment.CENTER)

        saved_key = (s.get("gemini_api_key") or "").strip()
        env_key = os.environ.get("GEMINI_API_KEY", "").strip()
        has_any_key = bool(saved_key or env_key)
        key_input = ice_field("Paste GEMINI_API_KEY", ft.Icons.KEY_ROUNDED, password=True)
        key_input.value = saved_key
        key_input.expand = True
        model_input = ice_field("Gemini Model ID", ft.Icons.MEMORY_ROUNDED)
        model_input.value = (s.get("gemini_model") or "").strip() or active_gemini_model()
        model_input.expand = True
        key_badge = chip("CONFIGURED" if has_any_key else "NOT SET",
                         P["accent"] if has_any_key else P["surface_soft"],
                         P["accent_ink"] if has_any_key else P["muted"], glow=has_any_key)

        def save_api_key(_):
            new_key = (key_input.value or "").strip()
            new_model = (model_input.value or "").strip() or GEMINI_DEFAULT_MODEL
            settings_store.update(user_data["username"], gemini_api_key=new_key, gemini_model=new_model)
            show_snack(f"Saved ({new_model})." if new_key else f"Model saved ({new_model}); key cleared.")
            swap(build_profile_page(), animate=False)

        def clear_api_key(_):
            settings_store.update(user_data["username"], gemini_api_key="")
            show_snack("Gemini API key cleared.")
            swap(build_profile_page(), animate=False)

        gemini_card = glass_box(ft.Column([
            ft.Row([heading("Gemini AI Key", 17), ft.Container(expand=True), key_badge],
                   vertical_alignment=ft.CrossAxisAlignment.CENTER),
            txt("Used for the AI Study Assistant & Schedule screenshot reader (auto-falls back if a model returns 404).",
                12, P["muted"], F_BODY),
            ft.Row([key_input]),
            ft.Row([model_input]),
            ft.Row([
                ice_button("Save Key", save_api_key, icon=ft.Icons.SAVE_ROUNDED, height=42),
                *([ice_button("Clear", clear_api_key, variant="secondary", height=42)] if saved_key else []),
            ], spacing=10),
        ], spacing=10))

        big_avatar = ft.Container(
            content=doodle(f"avatars/{s['avatar']}.svg", 118), width=124, height=124,
            border=line(2, P["accent"]), border_radius=62, bgcolor=P["surface_soft"],
            clip_behavior=ft.ClipBehavior.ANTI_ALIAS, shadow=neon_glow(alpha=0.28, blur=20, spread=1))
        identity = glass_box(ft.Column([
            big_avatar,
            ft.Text(user_data["name"], size=22, color=P["text"], font_family=F_DISPLAY_2,
                    text_align=ft.TextAlign.CENTER),
            chip(f"ID {user_data['username']}", P["accent"], P["accent_ink"], size=12, glow=True),
        ], horizontal_alignment=ft.CrossAxisAlignment.CENTER, spacing=10), padding=20, glow=True)

        stats_row = ft.Row([
            stat(len(courses_list), "COURSES", glow_on=True),
            stat(due_soon, "DUE IN 7 DAYS"),
            stat(fresh, "NEW ITEMS"),
        ], spacing=12)
        details_card = glass_box(ft.Column([
            heading("Student details", 17),
            info_row("Academic status", "Active student"),
            info_row("University", "EAE&AT"),
            info_row("Enrolled courses", str(len(courses_list))),
            info_row("Reminders set", str(reminders)),
        ], spacing=10))
        avatar_card = glass_box(ft.Column([
            heading("Pick your avatar", 17),
            ft.Row([avatar_choice("boy", "Boy"), avatar_choice("girl", "Girl")], spacing=12),
        ], spacing=12))
        theme_card = glass_box(ft.Column([
            heading("Arctic Ice theme", 17),
            toggle_row("Dark mode", "Midnight Ice (dark) or Arctic Frost (light)", s["dark"],
                       lambda e: change_setting(dark=bool(e.control.value))),
            toggle_row("Animations", "Page slides, taps and card expansion", s["motion"],
                       lambda e: change_setting(motion=bool(e.control.value))),
        ], spacing=12))
        logout_btn = ice_button("Log out", logout_action, variant="secondary",
                                icon=ft.Icons.LOGOUT_ROUNDED, height=50)

        if wide:
            left_col = ft.Column([identity, stats_row, details_card], spacing=16, expand=5,
                                 horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
            right_col = ft.Column([avatar_card, theme_card, gemini_card, logout_btn], spacing=16, expand=6,
                                  horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
            return ft.ListView(
                [display_heading("Profile", 28),
                 ft.Row([left_col, right_col], spacing=18, vertical_alignment=ft.CrossAxisAlignment.START)],
                spacing=18, expand=True, padding=ft.Padding(left=26, top=24, right=26, bottom=96))

        return ft.ListView(
            [identity, stats_row, avatar_card, details_card, theme_card, gemini_card, logout_btn],
            spacing=16, expand=True, padding=ft.Padding(left=18, top=20, right=18, bottom=110))

    # ------------------------------------------------------------------
    # Page 4: Schedule (weekly classes, midterms, finals) with screenshot import
    # ------------------------------------------------------------------
    sched = {"view": "weekly", "day": None}
    upload_wait = {"loop": None, "event": None, "error": None}

    def on_picker_upload(e):
        """Web only: the browser reports upload progress here."""
        if getattr(e, "error", None):
            upload_wait["error"] = e.error
        done = bool(getattr(e, "error", None)) or (e.progress is not None and e.progress >= 1)
        if done and upload_wait["event"] is not None:
            upload_wait["loop"].call_soon_threadsafe(upload_wait["event"].set)

    picker = ft.FilePicker(on_upload=on_picker_upload)

    async def read_picked_image():
        """Let the student pick a screenshot; works on desktop, phone and in the browser."""
        files = await picker.pick_files(
            dialog_title="Choose your schedule screenshot", file_type=ft.FilePickerFileType.IMAGE,
            allow_multiple=False, with_data=True)
        if not files:
            return None
        picked = files[0]
        if picked.bytes:                                   # phone / browsers that return the data
            return bytes(picked.bytes)
        if picked.path and os.path.exists(picked.path):    # desktop
            with open(picked.path, "rb") as f:
                return f.read()
        if page.web:                                       # browser: upload to the server first
            unique = f"{uuid.uuid4().hex}_{_safe_filename(picked.name)}"
            done = asyncio.Event()
            upload_wait.update(loop=asyncio.get_running_loop(), event=done, error=None)
            await picker.upload([ft.FilePickerUploadFile(
                id=picked.id, name=picked.name, upload_url=page.get_upload_url(unique, 120))])
            await asyncio.wait_for(done.wait(), timeout=90)
            path = os.path.join(UPLOAD_DIR, unique)
            try:
                if upload_wait["error"]:
                    raise ScheduleParserError(f"Upload failed: {upload_wait['error']}")
                with open(path, "rb") as f:
                    return f.read()
            finally:
                try:
                    os.remove(path)  # the screenshot is never kept on the server
                except OSError:
                    pass
        raise ScheduleParserError("Could not read the chosen file.")

    def schedule_colors(entries=None):
        entries = entries if entries is not None else schedule_store.list(user_data["username"])
        return assign_subject_colors([e["subject"] for e in entries])

    def refresh_schedule():
        if ui.get("host") is not None and nav_state["tab"] == 3 and nav_state["course"] is None:
            swap(build_schedule_page(), animate=False)

    def duration_text(entry):
        minutes = to_minutes(entry["end"]) - to_minutes(entry["start"])
        hours, mins = divmod(minutes, 60)
        return (f"{hours}h {mins:02d}m" if hours and mins else f"{hours}h" if hours else f"{mins} min")

    def entry_when(entry):
        if entry.get("date"):
            return f"{datetime.strptime(entry['date'], '%Y-%m-%d'):%a %d %b}"
        return entry["day"]

    def open_entry_dialog(entry, color):
        def delete(_):
            schedule_store.delete(user_data["username"], entry["id"])
            page.pop_dialog()
            show_snack("Removed from your schedule.")
            refresh_schedule()

        page.show_dialog(ice_dialog(
            entry["subject"],
            ft.Column([
                ft.Container(height=8, bgcolor=color, border=line(1, P["line_strong"]), border_radius=6),
                txt(f"{entry_when(entry)} · {fmt_time(entry['start'])} – {fmt_time(entry['end'])}", 14),
                txt(f"{duration_text(entry)}" + (f" · {entry['room']}" if entry["room"] else ""), 13, P["muted"]),
                txt(entry["instructor"], 13, font=F_BODY, visible=bool(entry.get("instructor"))),
                ft.Row([chip(dict(SCHEDULE_VIEWS)[entry["category"]].upper(), P["accent"], P["accent_ink"]),
                        chip(entry["kind"].upper(), P["surface_soft"]) if entry.get("kind") else ft.Container()],
                       spacing=8)],
                tight=True, spacing=10, width=320),
            [close_button(), ice_button("Delete", delete, variant="secondary",
                                        icon=ft.Icons.DELETE_OUTLINE_ROUNDED, height=42)]))

    def class_row(entry, colors, overlap, is_now):
        color = colors.get(entry["subject"], P["accent"])
        meta = [ft.Icon(ft.Icons.TIMER_OUTLINED, size=15, color=P["muted"]), txt(duration_text(entry), 12, P["muted"], F_BODY_B)]
        if entry["room"]:
            meta += [ft.Icon(ft.Icons.PLACE_OUTLINED, size=15, color=P["muted"]), txt(entry["room"], 12, P["muted"], F_BODY_B)]
        title_row = [
            ft.Container(width=4, height=22, bgcolor=color, border_radius=2),
            ft.Text(entry["subject"], size=16, color=P["text"], font_family=F_DISPLAY_2, expand=True,
                    max_lines=2, overflow=ft.TextOverflow.ELLIPSIS),
        ]
        if entry.get("kind"):
            title_row.append(chip(entry["kind"].upper(), P["surface_soft"]))
        if is_now:
            title_row.append(chip("NOW", P["accent"], P["accent_ink"], glow=True))
        if overlap:
            title_row.append(chip("OVERLAP", P["accent"], P["accent_ink"], glow=True))
        card = glass_box(ft.Column([ft.Row(title_row, vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=8),
                                    ft.Row(meta, spacing=6, wrap=True)], spacing=8),
                         padding=12, glow=is_now)
        times = ft.Container(
            content=ft.Column([txt(fmt_time(entry["start"]), 13, font=F_BODY_X),
                               txt(fmt_time(entry["end"]), 11, P["muted"], F_BODY_B)], spacing=1),
            width=72, padding=ft.Padding(left=0, top=6, right=0, bottom=0))
        spine = ft.Container(
            content=press(card, lambda _, e=entry, c=color: open_entry_dialog(e, c)), expand=True,
            border=ft.Border(left=ft.BorderSide(2, P["line_strong"])), padding=ft.Padding(left=12, top=0, right=0, bottom=0))
        return ft.Row([times, spine], vertical_alignment=ft.CrossAxisAlignment.START, spacing=0)

    def break_row(minutes):
        card = ft.Container(
            content=ft.Row([ft.Icon(ft.Icons.FREE_BREAKFAST_ROUNDED, size=18, color=P["muted"]),
                            txt(format_break(minutes), 13, P["text"], F_BODY_X),
                            txt("free slot", 12, P["muted"], F_BODY)], spacing=8),
            bgcolor=P["surface_soft"], border=line(1, P["line"]), border_radius=14,
            padding=ft.Padding(left=12, top=9, right=12, bottom=9))
        return ft.Row([ft.Container(width=72),
                       ft.Container(content=card, expand=True,
                                    border=ft.Border(left=ft.BorderSide(2, P["line_strong"])),
                                    padding=ft.Padding(left=12, top=0, right=0, bottom=0))], spacing=0)

    def timeline_column(day_entries, colors, highlight_now=False):
        now = datetime.now()
        now_min = now.hour * 60 + now.minute
        rows = []
        for item in build_timeline(day_entries):
            if item["type"] == "break":
                rows.append(break_row(item["minutes"]))
            else:
                e = item["entry"]
                live = highlight_now and to_minutes(e["start"]) <= now_min < to_minutes(e["end"])
                rows.append(class_row(e, colors, item["overlap"], live))
        return ft.Column(rows, spacing=10)

    def schedule_empty(view):
        label = dict(SCHEDULE_VIEWS)[view]
        return empty_state(f"No {label.lower()} schedule yet.\nUpload a screenshot of your timetable "
                           "or add classes by hand.", "doodles/pencil.svg")

    def build_weekly_body(entries, colors):
        if not entries:
            return schedule_empty("weekly")
        by_day = {d: [e for e in entries if e["day"] == d] for d in DAYS}
        today_name = DAYS[(date.today().weekday() + 1) % 7]
        selected = sched["day"] or (today_name if by_day[today_name]
                                    else next((d for d in DAYS if by_day[d]), today_name))
        chips = []
        for d in DAYS:
            on = d == selected
            parts = [txt(d[:3], 13, P["accent_ink"] if on else P["text"], F_BODY_X)]
            parts.append(ft.Container(width=6, height=6, border_radius=3,
                                      bgcolor=(P["accent_ink"] if on else P["accent"]) if by_day[d] else None))
            box = ft.Container(
                content=ft.Column(parts, spacing=2, horizontal_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor=P["accent"] if on else P["surface"],
                border=line(1, P["accent"] if on else P["line"]),
                border_radius=14, padding=ft.Padding(left=12, top=8, right=12, bottom=6),
                shadow=neon_glow(alpha=0.25, blur=14, spread=0) if on else None)
            chips.append(press(box, lambda _, d=d: select_weekday(d)))
        shown = by_day[selected]
        return ft.Column(
            [ft.Row(chips, scroll=ft.ScrollMode.HIDDEN, spacing=10),
             ft.Row([heading(selected, 20),
                     chip(f"{len(shown)} class{'es' if len(shown) != 1 else ''}", P["accent"], P["accent_ink"], glow=True)],
                    vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=10),
             timeline_column(shown, colors, highlight_now=selected == today_name) if shown
             else ft.Container(content=txt("Nothing scheduled — enjoy the free day!", 14, P["muted"]),
                               padding=16)],
            spacing=14)

    def build_exam_body(entries, colors, view):
        if not entries:
            return schedule_empty(view)
        groups = {}
        for e in entries:
            groups.setdefault(e["date"] or e["day"], []).append(e)
        dated = sorted(k for k in groups if k[:1].isdigit())
        undated = sorted((k for k in groups if not k[:1].isdigit()), key=DAYS.index)
        blocks = []
        for key in dated + undated:
            title, tag = key, None
            if key[:1].isdigit():
                d = datetime.strptime(key, "%Y-%m-%d").date()
                title = f"{d:%A %d %b}"
                delta = (d - date.today()).days
                tag = ("Today" if delta == 0 else "Tomorrow" if delta == 1 else
                       f"in {delta} days" if delta > 1 else f"{-delta} days ago")
            blocks.append(ft.Row([heading(title, 18),
                                  chip(tag, P["accent"], P["accent_ink"], glow=True) if tag else ft.Container()],
                                 vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=10))
            blocks.append(timeline_column(groups[key], colors, highlight_now=key == date.today().isoformat()))
        return ft.Column(blocks, spacing=14)

    def build_schedule_body():
        all_entries = schedule_store.list(user_data["username"])
        colors = assign_subject_colors([e["subject"] for e in all_entries])
        view = sched["view"]
        entries = [e for e in all_entries if e["category"] == view]
        return (build_weekly_body(entries, colors) if view == "weekly"
                else build_exam_body(entries, colors, view))

    def select_weekday(day_name):
        sched["day"] = day_name
        ui["sched_switcher"].content = build_schedule_body()
        page.update()

    def view_chips():
        chips = []
        for key, label in SCHEDULE_VIEWS:
            on = key == sched["view"]
            box = ft.Container(
                content=txt(label, 13, P["accent_ink"] if on else P["text"], F_BODY_X),
                bgcolor=P["accent"] if on else P["surface"],
                border=line(1, P["accent"] if on else P["line"]),
                border_radius=22, padding=ft.Padding(left=16, top=9, right=16, bottom=9),
                shadow=neon_glow(alpha=0.25, blur=14, spread=0) if on else None)
            chips.append(press(box, lambda _, k=key: select_schedule_view(k)))
        return chips

    def select_schedule_view(key):
        sched.update(view=key, day=None)
        ui["sched_chips"].controls = view_chips()
        ui["sched_switcher"].content = build_schedule_body()
        page.update()

    def open_review_dialog(entries, skipped):
        colors = assign_subject_colors([e["subject"] for e in entries])
        rows = ft.Column(spacing=8, tight=True, scroll=ft.ScrollMode.AUTO)
        count = txt("", 12, P["muted"], F_BODY)

        def rebuild():
            rows.controls = [
                ft.Row([ft.Container(width=10, height=42, bgcolor=colors.get(e["subject"], P["accent"]),
                                     border=line(1, P["line_strong"]), border_radius=5),
                        ft.Column([txt(e["subject"] + (f" · {e['kind']}" if e.get("kind") else ""), 14, font=F_BODY_X),
                                   txt(f"{entry_when(e)} · {fmt_time(e['start'])} – {fmt_time(e['end'])}"
                                       + (f" · {e['room']}" if e["room"] else ""), 11, P["muted"], F_BODY)],
                                  spacing=1, expand=True),
                        chip(dict(SCHEDULE_VIEWS)[e["category"]].upper(), P["surface_soft"]),
                        ft.IconButton(icon=ft.Icons.CLOSE_ROUNDED, icon_size=18, icon_color=P["text"],
                                      tooltip="Remove", on_click=lambda _, e=e: remove(e))],
                       vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=8)
                for e in entries]
            count.value = (f"{len(entries)} found. Remove anything that looks wrong."
                           + (f" {skipped} row(s) could not be read — use a larger, full-width "
                              "screenshot or add them with +." if skipped else ""))

        def remove(e):
            entries.remove(e)
            rebuild()
            page.update()

        def save(_):
            if not entries:
                page.pop_dialog()
                return
            schedule_store.replace(user_data["username"], entries)
            cats = {e["category"] for e in entries}
            if sched["view"] not in cats:
                sched.update(view=sorted(cats, key=[k for k, _ in SCHEDULE_VIEWS].index)[0], day=None)
            page.pop_dialog()
            show_snack(f"Saved {len(entries)} entr{'ies' if len(entries) != 1 else 'y'} to your schedule.")
            refresh_schedule()

        rebuild()
        page.show_dialog(ice_dialog(
            "Check your schedule",
            ft.Column([count, ft.Container(rows, height=min(64 * len(entries) + 8, 340))],
                      tight=True, spacing=10, width=380),
            [close_button("Cancel"), ice_button("Save to schedule", save, height=42)]))

    def open_parser_help_dialog(message):
        page.show_dialog(ice_dialog(
            "Screenshot reading isn't set up",
            ft.Column([
                txt(message, 13, font=F_BODY),
                txt("Option 1 (any layout): paste your Google AI Studio key in Profile → Gemini AI Key "
                    "(or set the GEMINI_API_KEY environment variable).\n"
                    "Option 2 (offline, reads the university's timetable table): install Tesseract with its "
                    "Arabic language pack, then run  pip install pytesseract numpy.",
                    12, P["muted"], F_BODY),
                txt("Tip: use a full-width screenshot, at least 1000 px wide, so the Arabic text stays sharp.",
                    12, P["muted"], F_BODY),
                txt("You can always add classes by hand with the + button.", 12, P["muted"], F_BODY)],
                tight=True, spacing=10, width=360),
            [close_button(), ice_button("Add manually", lambda _: (page.pop_dialog(), open_manual_entry_dialog()),
                                        height=42)]))

    async def upload_schedule_screenshot():
        hint = sched["view"]
        try:
            data = await read_picked_image()
        except Exception as ex:
            show_snack(f"Could not open that image: {ex}")
            return
        if data is None:
            return
        page.show_dialog(ice_dialog(
            "Reading your schedule…",
            ft.Row([ft.ProgressRing(width=26, height=26, stroke_width=3, color=accent()),
                    txt("This can take a few seconds.", 13, P["muted"], F_BODY)], spacing=14)))
        try:
            known = [c["title"].split("_")[0].strip() for c in courses_list]
            entries, skipped = await asyncio.to_thread(
                parse_schedule_image, data, None, hint, known, active_gemini_key(), active_gemini_model()
            )
        except ScheduleParserUnavailable as ex:
            page.pop_dialog()
            open_parser_help_dialog(str(ex))
            return
        except ScheduleParserError as ex:
            page.pop_dialog()
            open_parser_help_dialog(str(ex))
            return
        except Exception as ex:
            page.pop_dialog()
            open_parser_help_dialog(f"Something went wrong while reading the image: {ex}")
            return
        page.pop_dialog()
        open_review_dialog(entries, skipped)

    def open_manual_entry_dialog(_=None):
        chosen_view = {"v": sched["view"]}
        today_name = DAYS[(date.today().weekday() + 1) % 7]
        chosen_day = {"d": sched["day"] or today_name}
        subject_f = ice_field("Subject (e.g. Physics 1)", ft.Icons.MENU_BOOK_ROUNDED)
        date_f = ice_field("Date (YYYY-MM-DD or DD/MM/YYYY)", ft.Icons.EVENT_ROUNDED)
        day_f = ice_field("Weekday (optional if Date is set)", ft.Icons.CALENDAR_VIEW_DAY_ROUNDED)
        start_f = ice_field("Start (e.g. 9:00 AM or 09:00)", ft.Icons.PLAY_ARROW_ROUNDED)
        end_f = ice_field("End (optional for exams; e.g. 11:00 AM)", ft.Icons.STOP_ROUNDED)
        room_f = ice_field("Room / hall (optional)", ft.Icons.PLACE_OUTLINED)
        kind_f = ice_field("Type: Lecture / Section / Lab (optional)", ft.Icons.LABEL_OUTLINE_ROUNDED)
        error = txt("", 12, P["status_alert"])

        cat_row = ft.Row(spacing=8, scroll=ft.ScrollMode.HIDDEN)
        day_chips_row = ft.Row(spacing=6, scroll=ft.ScrollMode.HIDDEN)
        date_holder = ft.Container(date_f, visible=(chosen_view["v"] != "weekly"))
        day_holder = ft.Container(day_f, visible=(chosen_view["v"] != "weekly"))

        def refresh_cat_chips():
            cat_row.controls = []
            for key, label in SCHEDULE_VIEWS:
                on = key == chosen_view["v"]
                box = ft.Container(
                    content=txt(label, 12, P["accent_ink"] if on else P["text"], F_BODY_X),
                    bgcolor=P["accent"] if on else P["surface_soft"],
                    border=line(1, P["accent"] if on else P["line"]),
                    border_radius=16, padding=ft.Padding(left=12, top=6, right=12, bottom=6),
                )
                cat_row.controls.append(press(box, lambda _, k=key: set_cat(k)))

        def refresh_day_chips():
            day_chips_row.visible = (chosen_view["v"] == "weekly")
            day_chips_row.controls = []
            for d in DAYS:
                on = d == chosen_day["d"]
                box = ft.Container(
                    content=txt(d[:3], 12, P["accent_ink"] if on else P["text"], F_BODY_X),
                    bgcolor=P["accent"] if on else P["surface_soft"],
                    border=line(1, P["accent"] if on else P["line"]),
                    border_radius=12, padding=ft.Padding(left=10, top=6, right=10, bottom=6),
                )
                day_chips_row.controls.append(press(box, lambda _, d=d: set_day(d)))

        def set_cat(k):
            chosen_view["v"] = k
            date_holder.visible = (k != "weekly")
            day_holder.visible = (k != "weekly")
            day_chips_row.visible = (k == "weekly")
            refresh_cat_chips()
            refresh_day_chips()
            page.update()

        def set_day(d):
            chosen_day["d"] = d
            refresh_day_chips()
            page.update()

        refresh_cat_chips()
        refresh_day_chips()

        def save(_):
            v = chosen_view["v"]
            subj = (subject_f.value or "").strip()
            if not subj:
                error.value = "Enter a subject name."
                page.update()
                return
            st, en = parse_time(start_f.value), parse_time(end_f.value)
            if not st:
                error.value = "Enter a valid start time (e.g. 9:00 AM or 14:00)."
                page.update()
                return
            if (end_f.value or "").strip() and not en:
                error.value = "Enter a valid end time (e.g. 11:00 AM or 16:00)."
                page.update()
                return
            if v != "weekly" and not ((date_f.value or "").strip() or (day_f.value or "").strip()):
                error.value = "Enter a date (e.g. 2026-12-20 or 20/12/2026) or a weekday."
                page.update()
                return
            if v != "weekly" and (date_f.value or "").strip() and _parse_schedule_date(date_f.value) is None:
                error.value = "Date format not recognized — use YYYY-MM-DD or DD/MM/YYYY."
                page.update()
                return
            raw = {
                "subject": subj,
                "day": chosen_day["d"] if v == "weekly" else day_f.value,
                "start": start_f.value,
                "end": end_f.value,
                "room": room_f.value,
                "kind": kind_f.value,
                "date": date_f.value if v != "weekly" else "",
                "category": v,
            }
            entries, _skipped = clean_entries([raw], v)
            if not entries:
                error.value = "End time must be after start time."
                page.update()
                return
            schedule_store.add(user_data["username"], entries[0])
            sched.update(view=v, day=entries[0]["day"] if v == "weekly" else None)
            page.pop_dialog()
            show_snack("Added to your schedule.")
            refresh_schedule()

        page.show_dialog(ice_dialog(
            "Add to Schedule",
            ft.Column(
                [cat_row, subject_f, day_chips_row, date_holder, day_holder,
                 start_f, end_f, room_f, kind_f, error],
                tight=True, spacing=10, width=350, scroll=ft.ScrollMode.AUTO,
            ),
            [close_button("Cancel"), ice_button("Add", save, height=42)], scrollable=True))

    def build_schedule_page():
        wide = is_wide_screen()
        pad_x = 26 if wide else 18
        ui["sched_chips"] = ft.Row(view_chips(), spacing=10, scroll=ft.ScrollMode.HIDDEN)
        ui["sched_switcher"] = ft.AnimatedSwitcher(
            content=build_schedule_body(), transition=ft.AnimatedSwitcherTransition.FADE,
            duration=220 if prefs["motion"] else 1, reverse_duration=140 if prefs["motion"] else 1)
        upload = ice_button("Upload Schedule Screenshot",
                            lambda _: page.run_task(upload_schedule_screenshot),
                            icon=ft.Icons.UPLOAD_FILE_ROUNDED, height=46)
        add_btn = round_button(ft.Icons.ADD_ROUNDED, open_manual_entry_dialog, size=46, tooltip="Add manually")
        title_block = ft.Column([display_heading("Schedule", 28),
                                 txt("Your classes and exams, Arctic-organized.", 13, P["muted"])], spacing=2)
        if wide:
            toolbar = ft.Row([ui["sched_chips"], ft.Container(expand=True), upload, add_btn],
                             spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER)
            controls = [title_block, toolbar, ui["sched_switcher"]]
        else:
            upload.expand = 1
            controls = [title_block, ui["sched_chips"], ft.Row([upload, add_btn], spacing=12), ui["sched_switcher"]]
        return ft.ListView(
            controls,
            spacing=16, expand=True, padding=ft.Padding(left=pad_x, top=22, right=pad_x, bottom=96 if wide else 110))

    # ------------------------------------------------------------------
    # Responsive Navigation (Desktop Glass Sidebar / Mobile Floating Pill) & Floating AI
    # ------------------------------------------------------------------
    NAV = [("Overview", ft.Icons.DASHBOARD_ROUNDED), ("Courses", ft.Icons.MENU_BOOK_ROUNDED),
           ("Profile", ft.Icons.PERSON_ROUNDED),
           ("Schedule", ft.Icons.CALENDAR_VIEW_WEEK_ROUNDED)]

    def set_nav(index):
        for i, item in enumerate(ui.get("nav", [])):
            on = i == index
            kind = item[0]
            if kind == "side":
                _, box, icon, label = item
                box.bgcolor = P["accent"] if on else rgba(ICE_STEEL, 0.0)
                box.border = line(1, P["accent"] if on else rgba(ICE_SKY, 0.0))
                box.shadow = neon_glow(alpha=0.26, blur=16, spread=0) if on else None
                icon.color = P["accent_ink"] if on else P["muted"]
                label.color = P["accent_ink"] if on else P["text"]
            else:
                _, indicator, icon, label = item
                indicator.scale = 1 if on else 0.6
                indicator.opacity = 1 if on else 0
                icon.color = P["accent_ink"] if on else P["muted"]
                label.color = P["accent_ink"] if on else P["muted"]
        page.update()

    def go_tab(index):
        previous = nav_state["tab"]
        same = index == previous and nav_state["course"] is None
        nav_state.update(tab=index, course=None)
        countdown_labels["course"].clear()
        set_nav(index)
        if same:
            return
        swap(builders[index](), direction=1 if index >= previous else -1)

    def build_sidebar_nav(selected):
        ui["nav"], rows = [], []
        for i, (label, icon_name) in enumerate(NAV):
            on = i == selected
            icon = ft.Icon(icon_name, size=20, color=P["accent_ink"] if on else P["muted"])
            text = ft.Text(label, size=14, color=P["accent_ink"] if on else P["text"], font_family=F_BODY_X)
            box = ft.Container(
                content=ft.Row([icon, text], spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor=P["accent"] if on else rgba(ICE_STEEL, 0.0),
                border=line(1, P["accent"] if on else rgba(ICE_SKY, 0.0)),
                border_radius=14,
                padding=ft.Padding(left=14, top=12, right=14, bottom=12),
                shadow=neon_glow(alpha=0.26, blur=16, spread=0) if on else None,
                animate=anim(180),
            )
            ui["nav"].append(("side", box, icon, text))
            rows.append(press(box, lambda _, i=i: go_tab(i)))

        first = (user_data["name"].split() or ["Student"])[0]
        user_card = ft.Container(
            content=ft.Row([
                avatar_image(38, border=1),
                ft.Column([
                    txt(first, 13, P["text"], F_BODY_X, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                    txt(f"ID {user_data['username']}", 11, P["muted"], F_BODY),
                ], spacing=1, expand=True),
            ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            bgcolor=P["surface_soft"], border=line(1, P["line"]), border_radius=16, padding=10,
        )
        brand = ft.Column([
            display_heading("Arcturus", 24, P["accent"]),
            txt("EAE&AT Portal", 11, P["muted"], F_BODY_B),
        ], spacing=2)
        return ft.Container(
            content=ft.Column([brand, ft.Column(rows, spacing=8), ft.Container(expand=True), user_card], spacing=18),
            width=232,
            margin=ft.Margin(left=16, top=16, right=0, bottom=16),
            padding=16,
            bgcolor=P["surface"],
            blur=ft.Blur(18, 18),
            border=line(1, P["line_strong"]),
            border_radius=24,
            clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
            shadow=soft_shadow(),
        )

    def build_mobile_nav(selected):
        ui["nav"], items = [], []
        for i, (label, icon_name) in enumerate(NAV):
            on = i == selected
            indicator = ft.Container(
                width=74, height=52, bgcolor=P["accent"], border=line(1, P["accent"]), border_radius=16,
                shadow=neon_glow(alpha=0.28, blur=16, spread=0), scale=1 if on else 0.6, opacity=1 if on else 0,
                animate_scale=anim(300, ft.AnimationCurve.EASE_OUT_BACK), animate_opacity=anim(200))
            icon = ft.Icon(icon_name, size=22, color=P["accent_ink"] if on else P["muted"])
            text = ft.Text(label, size=10, color=P["accent_ink"] if on else P["muted"], font_family=F_BODY_X)
            ui["nav"].append(("mob", indicator, icon, text))
            items.append(ft.GestureDetector(
                content=ft.Container(alignment=ft.Alignment.CENTER, content=ft.Stack([indicator,
                                  ft.Container(content=ft.Column([icon, text], spacing=2,
                                                                 alignment=ft.MainAxisAlignment.CENTER,
                                                                 horizontal_alignment=ft.CrossAxisAlignment.CENTER),
                                               width=74, height=52, alignment=ft.Alignment.CENTER)],
                                 width=74, height=52)),
                on_tap=lambda _, i=i: go_tab(i), mouse_cursor=ft.MouseCursor.CLICK, expand=1))
        return ft.Container(
            content=ft.Row(items, alignment=ft.MainAxisAlignment.SPACE_AROUND),
            bgcolor=P["surface_strong"], blur=ft.Blur(18, 18),
            border=line(1, P["line_strong"]),
            border_radius=24,
            margin=ft.Margin(left=14, top=0, right=14, bottom=14),
            padding=ft.Padding(left=8, top=8, right=8, bottom=8),
            clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
            shadow=neon_glow(alpha=0.14, blur=20, spread=0))

    def build_ai_fab():
        btn = ft.Container(
            content=ft.Icon(ft.Icons.AUTO_AWESOME_ROUNDED, size=26, color=P["accent_ink"]),
            width=56, height=56,
            bgcolor=P["accent"],
            border=line(1, P["accent"]),
            border_radius=28,
            alignment=ft.Alignment.CENTER,
            shadow=neon_glow(alpha=0.38, blur=22, spread=2),
            tooltip="Arcturus AI Study Assistant",
        )
        return press(btn, open_ai_assistant_dialog)

    builders = [build_assignments_page, build_courses_page, build_profile_page, build_schedule_page]

    def build_app_interface(start_tab=0):
        nav_state.update(tab=start_tab, course=None)
        for labels in countdown_labels.values():
            labels.clear()
        page.appbar = None
        wide = is_wide_screen()
        layout_state["wide"] = wide
        host = ft.Container(
            content=builders[start_tab](), expand=True, opacity=1, offset=ft.Offset(0, 0),
            animate_opacity=anim(160, ft.AnimationCurve.EASE_OUT),
            animate_offset=anim(240, ft.AnimationCurve.EASE_OUT_CUBIC))
        ui["host"] = host
        if wide:
            shell = ft.Row([build_sidebar_nav(start_tab), host], spacing=0, expand=True)
            fab_box = ft.Container(content=build_ai_fab(), right=26, bottom=24)
        else:
            shell = ft.Stack([
                ft.Container(content=host, left=0, top=0, right=0, bottom=0),
                ft.Container(content=build_mobile_nav(start_tab), left=0, right=0, bottom=0),
            ], expand=True)
            fab_box = ft.Container(content=build_ai_fab(), right=18, bottom=98)
        mount(ft.Stack([ft.Container(content=shell, left=0, top=0, right=0, bottom=0), fab_box], expand=True))
        start_ticker()

    def logout_action(_):
        nonlocal session, course_error, deadline_error
        session.close()
        session = requests.Session()
        courses_list.clear()
        course_error = ""
        upcoming_deadlines.clear()
        deadline_error = ""
        ai_state["messages"].clear()
        for labels in countdown_labels.values():
            labels.clear()
        user_data.update({"username": "", "name": "Student"})
        page.run_task(clear_credentials)
        ui.pop("host", None)
        cal.update(selected=None, anchor=date.today(), mode="week")
        apply_user_settings(None)
        build_login_screen()

    def build_login_screen():
        nonlocal username_input, password_input, status_text, login_button, login_spinner, remember_input
        page.appbar = None
        username_input = ice_field("Student ID", ft.Icons.PERSON_OUTLINE_ROUNDED)
        password_input = ice_field("Password", ft.Icons.LOCK_OUTLINE_ROUNDED, password=True,
                                   on_submit=login_action)
        username_input.expand = True
        password_input.expand = True
        status_text = txt("Use your university Moodle credentials.", 13, P["muted"], F_BODY,
                          text_align=ft.TextAlign.CENTER)
        login_spinner = ft.ProgressRing(width=22, height=22, stroke_width=3, color=accent(), visible=False)
        remember_input = (ft.Checkbox(
            label="Remember me (stored securely on this device)", value=False, active_color=P["accent"],
            check_color=P["accent_ink"], label_style=ft.TextStyle(font_family=F_BODY_B, size=13, color=P["text"]))
            if secure is not None else None)
        login_button = ice_button("Sign in", login_action, icon=ft.Icons.ARROW_FORWARD_ROUNDED, height=52)
        login_button.expand = True

        def bubble(src, tint):
            return ft.Container(content=doodle(src, 32), width=54, height=54, bgcolor=tint,
                                border=line(1, P["line_strong"]), border_radius=27,
                                alignment=ft.Alignment.CENTER,
                                shadow=neon_glow(alpha=0.22, blur=14, spread=0))

        hero = glass_box(
            ft.Column(
                [ft.Row([bubble("doodles/atom.svg", ICE_CYAN), bubble("doodles/flask.svg", ICE_SKY),
                         bubble("doodles/truss.svg", ICE_STEEL), bubble("doodles/calculator.svg", ICE_CYAN)],
                        spacing=10),
                 display_heading("Arcturus", 40, P["accent"]),
                 txt("Your EAEAT Moodle, frosted & organised.", 14, P["muted"], F_BODY_B)], spacing=12),
            padding=ft.Padding(left=24, top=26, right=24, bottom=24), glow=True)
        form = glass_box(
            ft.Column(
                [heading("Sign in", 22),
                 ft.Row([username_input]),
                 ft.Row([password_input]),
                 *([remember_input] if remember_input is not None else []),
                 ft.Row([login_button]),
                 ft.Row([login_spinner, status_text], alignment=ft.MainAxisAlignment.CENTER,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=10)],
                spacing=16, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
            padding=24)
        card_column = ft.Container(
            content=ft.Column([hero, form], spacing=18, tight=True),
            width=min(440, max((page.width or 900) - 40, 280)),
        )
        mount(ft.Container(
            content=ft.Column(
                [card_column],
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                alignment=ft.MainAxisAlignment.CENTER,
                scroll=ft.ScrollMode.AUTO,
            ),
            alignment=ft.Alignment.CENTER,
            expand=True,
            padding=20,
        ))

    build_login_screen()
    page.run_task(auto_login)


if __name__ == "__main__":
    # python main.py          -> desktop window
    # python main.py --web    -> website on http://localhost:8550 (or $PORT / FLET_WEB=1)
    is_web = ("--web" in sys.argv) or os.environ.get("FLET_WEB", "").strip().lower() in ("1", "true", "yes")
    port = int(os.environ.get("PORT", 8550))
    ft.run(
        main,
        port=port,
        assets_dir=ASSETS_DIR,
        upload_dir=UPLOAD_DIR,
        view=ft.AppView.WEB_BROWSER if is_web else ft.AppView.FLET_APP,
    )