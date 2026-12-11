"""Arctic Ice Glassmorphism 5-color palette, fonts, and course display metadata."""

import json
import os
import re

import flet as ft

from config import STORE_DIR, normalize_text

FONT_FILES = {
    "Syne-ExtraBold": "fonts/Syne-ExtraBold.ttf",
    "Syne-Bold": "fonts/Syne-Bold.ttf",
    "Jakarta-Medium": "fonts/Jakarta-Medium.ttf",
    "Jakarta-Bold": "fonts/Jakarta-Bold.ttf",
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
ERROR_RED = "#FF4D6D"      # Error highlight for invalid login feedback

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
        "outer": "#E4EFFA",
        "bg": "#EDF5FC",
        "surface": "#F7FBFF",
        "surface_strong": "#FFFFFF",
        "surface_soft": rgba(ICE_STEEL, 0.11),
        "line": rgba(ICE_STEEL, 0.24),
        "line_strong": rgba(ICE_STEEL, 0.45),
        "text": ICE_OBSIDIAN,
        "text_body": ICE_NAVY,
        "muted": ICE_STEEL,
        "accent": ICE_NAVY,
        "accent_ink": "#F7FBFF",
        "secondary": ICE_STEEL,
        "glow": rgba(ICE_STEEL, 0.35),
        "blob_a": rgba(ICE_SKY, 0.18),
        "blob_b": rgba(ICE_CYAN, 0.35),
        "card_shadow": rgba(ICE_NAVY, 0.08),
        "status_alert": ERROR_RED,
    },
}

COURSE_CODE_NAMES = {
    "ENG 031117": "Statics",
    "ENG 033117": "Engineering Drawing",
    "BAS 011117": "Math 1",
    "BAS 023117": "Chemistry",
    "BAS 021117": "Physics 1",
    "GEN 011117": "English",
}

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


COURSE_DOODLES = [
    ("static", "truss"), ("dynamic", "gear"), ("draw", "pencil"), ("math", "calculator"),
    ("calcul", "calculator"), ("algebra", "calculator"), ("stat", "chart"), ("probab", "chart"),
    ("chem", "flask"), ("phys", "atom"), ("english", "speech"), ("lang", "speech"),
    ("program", "laptop"), ("comput", "laptop"), ("elect", "bolt"), ("circuit", "bolt"),
]
DOODLE_TINTS = [ICE_CYAN, ICE_SKY, ICE_STEEL, ICE_NAVY]

SUBJECT_PALETTE = [ICE_CYAN, ICE_SKY, ICE_STEEL, ICE_NAVY]
SUBJECT_KEYWORD_COLORS = [
    ("english", ICE_CYAN), ("math", ICE_SKY), ("physic", ICE_STEEL), ("chem", ICE_NAVY),
    ("static", ICE_CYAN), ("draw", ICE_SKY), ("dynamic", ICE_STEEL), ("statist", ICE_NAVY),
]


def course_doodle(english_name):
    low = (english_name or "").lower()
    for keyword, doodle in COURSE_DOODLES:
        if keyword in low:
            return f"doodles/{doodle}.svg"
    return "doodles/book.svg"
