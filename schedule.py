"""3-tier timetable screenshot reader (Gemini Vision, University Grid OCR, Text OCR) and timeline builder."""

import base64
import json
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from io import BytesIO

import requests

from ai import _gemini_post
from config import DAYS, SCHEDULE_VIEWS, _AR_DIGITS, normalize_text, to_minutes
from theme import COURSE_CODE_NAMES, SUBJECT_KEYWORD_COLORS, SUBJECT_PALETTE, course_code, english_course_title

_DAY_WORDS = {
    "sunday": 0, "sun": 0, "الاحد": 0, "monday": 1, "mon": 1, "الاثنين": 1, "الاتنين": 1,
    "tuesday": 2, "tue": 2, "tues": 2, "الثلاثاء": 2, "wednesday": 3, "wed": 3, "الاربعاء": 3,
    "thursday": 4, "thu": 4, "thur": 4, "thurs": 4, "الخميس": 4, "friday": 5, "fri": 5,
    "الجمعه": 5, "saturday": 6, "sat": 6, "السبت": 6,
}
MIN_BREAK_MINUTES = 10
MAX_IMAGE_BYTES = 8 * 1024 * 1024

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
                s_min, e_min = to_minutes(start), to_minutes(end)
                if 12 * 60 <= s_min < 13 * 60 and 60 <= e_min < 7 * 60:
                    end = f"{(e_min // 60) + 12:02d}:{e_min % 60:02d}"  # e.g. 12 -> 2 PM (14:00)
                else:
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
        "compute end from the stated duration or leave end empty; afternoon exam hours like '12 to 2' mean 12:00 to 14:00)\n"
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
        res, used_model = _gemini_post(body, key, model=model, timeout=(8, 24))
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

