"""Gemini API client with fast fallback and context-aware Arcturus AI Study Assistant."""

import os
import random
import time
from datetime import date, datetime

import requests

from config import DAYS, fmt_time, to_minutes
from moodle import format_remaining
from theme import course_code, english_course_title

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
    free_breaks = []
    for i in range(len(today_classes) - 1):
        end_cur = to_minutes(today_classes[i]["end"])
        start_nxt = to_minutes(today_classes[i + 1]["start"])
        gap = start_nxt - end_cur
        if gap >= 20:
            free_breaks.append(
                f"- {fmt_time(today_classes[i]['end'])}–{fmt_time(today_classes[i + 1]['start'])} ({gap} min free gap)"
            )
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
        "Today's free breaks for study time-blocking:\n" + ("\n".join(free_breaks) if free_breaks else "- Open day / no gaps between classes"),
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
        "or plan study blocks around today's classes and exams. Reply in the same language the student writes in "
        "(natural Arabic / Egyptian Arabic if they write in Arabic, or concise English if they write in English). "
        "Be practical, clear, and encouraging. Do not invent deadlines or courses not present in the context.\n\n"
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

