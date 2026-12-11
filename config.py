"""Shared configuration, storage paths, and text/time utilities for Arcturus."""

import os
import re
import shutil
import time
import uuid
from datetime import timedelta

BASE_URL = "https://eaeatlms.mans.edu.eg/moodle2027"
LOGIN_URL = f"{BASE_URL}/login/index.php"
DEFAULT_STUDENT_NAME = "Student"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STORE_DIR = os.environ.get("FLET_APP_STORAGE_DATA") or BASE_DIR
TEMP_DIR = os.environ.get("FLET_APP_STORAGE_TEMP") or STORE_DIR

ASSETS_DIR = os.path.join(BASE_DIR, "assets")
WEB_DOWNLOADS_DIR = os.path.join(ASSETS_DIR, "downloads")
WEB_LINK_LIFETIME = timedelta(minutes=30)
try:
    os.makedirs(WEB_DOWNLOADS_DIR, exist_ok=True)
except OSError:
    WEB_DOWNLOADS_DIR = os.path.join(TEMP_DIR, "downloads")
    os.makedirs(WEB_DOWNLOADS_DIR, exist_ok=True)

UPLOAD_DIR = os.path.join(TEMP_DIR, "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

NEW_BADGE_DAYS = 7
REFRESH_MINUTES = 10

SCHEDULE_VIEWS = [("weekly", "Day-to-Day"), ("midterm", "Midterm"), ("final", "Final")]
DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]

_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def normalize_text(text):
    text = (text or "").lower().translate(_AR_DIGITS)
    text = re.sub(r"[\u064B-\u065F\u0640]", "", text)
    text = re.sub("[أإآ]", "ا", text)
    return text.replace("ة", "ه").replace("ى", "ي")


def to_minutes(hhmm):
    return int(hhmm[:2]) * 60 + int(hhmm[3:])


def fmt_time(hhmm):
    hour, minute = int(hhmm[:2]), int(hhmm[3:])
    return f"{hour % 12 or 12}:{minute:02d} {'PM' if hour >= 12 else 'AM'}"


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
