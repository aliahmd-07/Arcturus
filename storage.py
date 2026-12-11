"""Atomic per-student JSON storage for settings, reminders, progress, events, and schedules."""

import json
import os
import re
import threading
import uuid
from datetime import datetime, timedelta

from config import STORE_DIR, _AR_DIGITS

REMINDERS_FILE = os.path.join(STORE_DIR, "reminders.json")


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
            parent = os.path.dirname(self.path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except OSError:
            pass


class ReminderStore(_JsonFile):
    """{key: {title, due, offsets: [hours], fired: [hours]}}"""

    def __init__(self, path=REMINDERS_FILE):
        super().__init__(path)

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
                fired = [h for h in offsets if due - timedelta(hours=h) <= now]
                data[key] = {
                    "title": title,
                    "due": due.isoformat(),
                    "offsets": sorted(offsets),
                    "fired": fired,
                }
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


def short_offset(hours):
    """Format an offset in hours into compact '1w 2d', '3h 30m', '45m'."""
    total_mins = max(int(round(float(hours) * 60)), 1)
    w, rem = divmod(total_mins, 7 * 24 * 60)
    d, rem = divmod(rem, 24 * 60)
    h, m = divmod(rem, 60)
    parts = []
    if w:
        parts.append(f"{w}w")
    if d:
        parts.append(f"{d}d")
    if h:
        parts.append(f"{h}h")
    if m:
        parts.append(f"{m}m")
    return " ".join(parts) or "0m"


def describe_offset(hours):
    return f"{short_offset(hours)} before"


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


class StudiedStore(_JsonFile):
    """Per-student studied lecture/lab/sheet URLs for per-course progress bars."""

    def __init__(self, path=None):
        super().__init__(path or os.path.join(STORE_DIR, "studied_materials.json"))

    def studied_urls(self, user):
        if not user:
            return set()
        with self._lock:
            return set(self._load().get(user, []))

    def is_studied(self, user, url):
        return url in self.studied_urls(user)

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
    """The student's own reminders shown next to Moodle deadlines."""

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
            tasks.append({
                "title": item["title"], "kind": "Reminder", "course": "My reminder",
                "url": f"custom:{item['id']}", "due": due, "approx": False,
                "date": "", "day_ts": None, "custom": True,
            })
        return tasks

    def add(self, user, title, due):
        with self._lock:
            data = self._load()
            data.setdefault(user, []).append(
                {"id": uuid.uuid4().hex[:10], "title": title, "due": due.isoformat()}
            )
            self._save(data)

    def delete(self, user, url):
        event_id = url.split(":", 1)[-1]
        with self._lock:
            data = self._load()
            data[user] = [e for e in data.get(user, []) if e["id"] != event_id]
            self._save(data)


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
