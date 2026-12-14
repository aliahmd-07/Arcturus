"""Arcturus — Flet 1.x UI entry point for the EAEAT student companion."""

import asyncio
import hashlib
import os
import re
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import flet as ft
import requests
from bs4 import BeautifulSoup

try:  # optional: encrypted storage for 'Remember me'
    from flet_secure_storage import SecureStorage
except ImportError:  # pragma: no cover
    SecureStorage = None

try:  # native OS notifications on Android / Windows / iOS
    from flet_notifications import Notifications
except ImportError:  # pragma: no cover
    Notifications = None

from ai import (
    GEMINI_DEFAULT_MODEL,
    StudyAssistantError,
    _RETIRED_GEMINI_MODELS,
    ask_study_assistant,
    build_study_context,
    offline_study_advice,
)
from config import (
    ASSETS_DIR,
    BASE_URL,
    DAYS,
    LOGIN_URL,
    REFRESH_MINUTES,
    SCHEDULE_VIEWS,
    TEMP_DIR,
    UPLOAD_DIR,
    _AR_DIGITS,
    fmt_time,
    normalize_text,
    to_minutes,
)
from moodle import (
    CAT_EXAMS,
    CAT_LABS,
    CAT_LECTURES,
    CAT_OTHER,
    CAT_QBANK,
    CAT_REFS,
    CATEGORY_LABELS,
    FileTooLarge,
    MoodleFileProxy,
    _safe_filename,
    build_ics,
    collect_recent_items,
    download_moodle_file,
    extract_course_content,
    extract_courses,
    extract_deadlines,
    extract_student_name,
    fetch_activity_details,
    fetch_due_datetime,
    fetch_folder_files,
    fetch_page_text,
    gcal_template_url,
    is_new,
    load_course_cache,
    mark_opened,
    merge_deadlines,
    month_grid,
    parse_course_page,
    prefetch_courses,
    resolve_deadline_dates,
    resolve_external_link,
    shift_month,
    sort_by_deadline,
    update_course_cache,
    week_start,
)
from schedule import (
    ScheduleParserError,
    ScheduleParserUnavailable,
    _parse_schedule_date,
    assign_subject_colors,
    build_timeline,
    clean_entries,
    format_break,
    parse_schedule_image,
    parse_time,
)
from storage import (
    CustomEventStore,
    ReminderStore,
    ScheduleStore,
    SettingsStore,
    StudiedStore,
    TaskProgressStore,
    describe_offset,
    short_offset,
)
from theme import (
    DOODLE_TINTS,
    ERROR_RED,
    F_BODY,
    F_BODY_B,
    F_BODY_X,
    F_DISPLAY,
    F_DISPLAY_2,
    FONT_FILES,
    ICE_CYAN,
    ICE_NAVY,
    ICE_OBSIDIAN,
    ICE_SKY,
    ICE_STEEL,
    PALETTES,
    contrast_ink,
    course_code,
    course_doodle,
    english_course_title,
    rgba,
)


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
    studied_store = StudiedStore()
    ui_state = {"course_tab": 0, "show_past": False, "search": ""}
    cal = {"selected": None, "anchor": date.today(), "mode": "week"}
    ai_state = {"messages": [], "busy": False}
    nav_state = {"tab": 0, "course": None}
    layout_state = {"tier": None}
    ui = {}  # live references: host, nav indicators, calendar pieces, frame...
    session_alive = {"on": True}
    proxy = MoodleFileProxy(lambda: session)  # Feature 1: authenticated file proxy

    def on_session_close(_):
        session_alive.update(on=False)
        proxy.close()  # delete the files we published for this visitor

    page.on_close = on_session_close
    share_service = ft.Share()
    paths_service = ft.StoragePaths()
    shared_prefs = ft.SharedPreferences()
    haptic = ft.HapticFeedback()
    try:
        notif_service = Notifications() if Notifications is not None else None
    except Exception:
        notif_service = None
    try:
        secure = SecureStorage() if SecureStorage is not None else None
    except Exception:
        secure = None
    countdown_labels = {"dashboard": [], "course": []}  # (updater, due) pairs
    ticker_state = {"running": False}
    sync_state = {"last": None, "busy": False}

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

    def layout_tier():
        w = page.width
        if not w:
            return "wide" if not page.web else "mobile"
        if w >= 1080:
            return "wide"
        if w >= 760:
            return "medium"
        return "mobile"

    def is_wide_screen():
        return layout_tier() != "mobile"

    def is_bento_screen():
        return layout_tier() == "wide"

    def glass_box(content=None, bg=None, radius=20, padding=14, border_color=None, glow=False, blur=0, **kw):
        surface = bg or (
            P["surface"] if blur else (rgba(ICE_NAVY, 0.62) if P["is_dark"] else P["surface"])
        )
        return ft.Container(
            content=content,
            bgcolor=surface,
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
        acts = list(actions or [])
        if len(acts) >= 2:
            for a in acts:
                a.expand = 1
            acts = [ft.Row(acts, spacing=10)]
        return ft.AlertDialog(
            bgcolor=ICE_NAVY if P["is_dark"] else P["surface_strong"],
            shape=ft.RoundedRectangleBorder(radius=20, side=ft.BorderSide(1, P["line_strong"])),
            title=heading(title, 20), content=content, actions=acts,
            scrollable=scrollable, actions_padding=ft.Padding(left=16, top=6, right=16, bottom=16))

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
        tier = layout_tier()
        wrapper.bgcolor = P["bg"]
        wrapper.padding = 0
        frame.bgcolor = P["bg"]
        frame.expand = True
        frame.width = None
        frame.border_radius = 0
        frame.border = None
        frame.shadow = None
        page.bgcolor = P["bg"]
        if layout_state["tier"] is not None and tier != layout_state["tier"]:
            layout_state["tier"] = tier
            if ui.get("host") is not None and user_data.get("username"):
                build_app_interface(start_tab=nav_state["tab"])
                return
        layout_state["tier"] = tier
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
        safe_inner = ft.SafeArea(content=inner, expand=True)
        staged = ft.Stack(
            [ambient_backdrop(), ft.Container(content=safe_inner, left=0, top=0, right=0, bottom=0)],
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

    def set_login_error(message=None):
        err_box = ui.get("login_error_box")
        err_txt = ui.get("login_error_text")
        if password_input is not None:
            password_input.border_color = ERROR_RED if message else P["line_strong"]
            password_input.focused_border_color = ERROR_RED if message else P["accent"]
        if err_box is not None and err_txt is not None:
            err_txt.value = message or ""
            err_box.visible = bool(message)

    async def shake_login_form():
        try:
            await haptic.vibrate()
        except Exception:
            pass
        form_box = ui.get("login_form")
        if form_box is None or not prefs["motion"]:
            return
        for dx in (-0.04, 0.04, -0.025, 0.025, -0.012, 0.0):
            form_box.offset = ft.Offset(dx, 0)
            try:
                form_box.update()
            except Exception:
                return
            await asyncio.sleep(0.055)

    async def store_credentials(username, password, remember):
        cred_store = secure if secure is not None else shared_prefs
        try:
            if remember:
                await cred_store.set("arcturus_moodle_user", username)
                await cred_store.set("arcturus_moodle_pass", password)
            else:
                await cred_store.remove("arcturus_moodle_user")
                await cred_store.remove("arcturus_moodle_pass")
        except Exception:
            pass

    async def clear_credentials():
        for cred_store in (secure, shared_prefs):
            if cred_store is None:
                continue
            try:
                await cred_store.remove("arcturus_moodle_user")
                await cred_store.remove("arcturus_moodle_pass")
                await cred_store.remove("moodle_user")
                await cred_store.remove("moodle_pass")
            except Exception:
                pass

    async def auto_login():
        """Sign in automatically with credentials saved on this device."""
        saved_user, saved_pass = None, None
        for cred_store in (secure, shared_prefs):
            if cred_store is None:
                continue
            try:
                saved_user = await cred_store.get("arcturus_moodle_user") or await cred_store.get("moodle_user")
                saved_pass = await cred_store.get("arcturus_moodle_pass") or await cred_store.get("moodle_pass")
                if saved_user and saved_pass:
                    break
            except Exception:
                continue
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
            set_login_error("Enter your Student ID and password to continue.")
            set_status("", P["muted"])
            page.update()
            page.run_task(shake_login_form)
            return
        set_login_error(None)
        set_status("Connecting securely to Moodle…", P["muted"])
        set_login_loading(True)
        remember = bool(remember_input is None or remember_input.value)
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
                set_login_error("Wrong Student ID or Password. Please check and try again.")
                set_status("", P["muted"])
                is_loading = False
                set_login_loading(False)
                page.run_task(shake_login_form)
                return

            dashboard_res = session.get(f"{BASE_URL}/my/", timeout=20)
            dashboard_res.raise_for_status()
            dashboard_soup = BeautifulSoup(dashboard_res.text, "html.parser")
            if ("login/index.php" in dashboard_res.url
                    and dashboard_soup.select_one("form#login, input[name='username']") is not None):
                set_login_error("Login failed: Moodle returned to the sign-in page.")
                set_status("", P["muted"])
                is_loading = False
                set_login_loading(False)
                page.run_task(shake_login_form)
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
            sync_state["last"] = datetime.now()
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

    async def download_and_open(url, title, save_to_downloads=False):
        show_snack(f"{'Saving' if save_to_downloads else 'Opening'} {title}…")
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
            if save_to_downloads:
                base = (await paths_service.get_downloads_directory()
                        or await paths_service.get_application_documents_directory())
                target_dir = os.path.join(base, "EAEAT")
            else:
                target_dir = os.path.join(TEMP_DIR, "preview_cache")
                os.makedirs(target_dir, exist_ok=True)
                now_ts = time.time()
                for old_name in os.listdir(target_dir):
                    old_path = os.path.join(target_dir, old_name)
                    try:
                        if os.path.isfile(old_path) and now_ts - os.path.getmtime(old_path) > 86400:
                            os.remove(old_path)
                    except OSError:
                        pass
            path = await asyncio.to_thread(download_moodle_file, session, url, target_dir)
            if save_to_downloads:
                show_snack(f"Saved to {path}")
            await open_local_file(path)
        except Exception as ex:
            show_snack(f"Could not open file: {ex}")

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
                    if updater(due - now):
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

    def sync_status_text():
        if sync_state["busy"]:
            return "Syncing with Moodle…"
        if sync_state["last"]:
            return f"Auto-sync {REFRESH_MINUTES}m · Last synced {sync_state['last']:%I:%M %p}"
        return f"Auto-sync every {REFRESH_MINUTES} min"

    def fetch_course_updates():
        if not user_data["username"]:
            return []
        try:
            events_res = session.get(f"{BASE_URL}/calendar/view.php?view=upcoming", timeout=20)
            if events_res.ok:
                events_soup = BeautifulSoup(events_res.text, "html.parser")
                fresh_cal = extract_deadlines(events_soup)
                if fresh_cal:
                    merge_deadlines(upcoming_deadlines, fresh_cal)
        except requests.RequestException:
            pass
        course_tasks, new_items = prefetch_courses(
            session, user_data["username"], list(courses_list))
        if course_tasks:
            merge_deadlines(upcoming_deadlines, course_tasks)
            resolve_deadline_dates(session, upcoming_deadlines)
        return new_items

    async def sync_now(manual=False):
        if sync_state["busy"] or not user_data["username"]:
            return
        sync_state["busy"] = True
        if ui.get("sync_label") is not None:
            ui["sync_label"].value = sync_status_text()
            try:
                page.update()
            except Exception:
                pass
        try:
            new_items = await asyncio.to_thread(fetch_course_updates)
            sync_state["last"] = datetime.now()
        except Exception as ex:
            sync_state["busy"] = False
            if ui.get("sync_label") is not None:
                ui["sync_label"].value = sync_status_text()
                try:
                    page.update()
                except Exception:
                    pass
            if manual:
                show_snack(f"Sync failed: {ex}")
            return
        sync_state["busy"] = False
        refresh_dashboard()
        if ui.get("sync_label") is not None:
            ui["sync_label"].value = sync_status_text()
            try:
                page.update()
            except Exception:
                pass
        if new_items:
            show_new_content_alert(new_items)
        elif manual:
            show_snack("Courses and deadlines are up to date.")

    async def auto_refresh_loop():
        while session_alive["on"]:
            await asyncio.sleep(REFRESH_MINUTES * 60)
            if not session_alive["on"] or not user_data["username"]:
                continue
            await sync_now(manual=False)

    def start_ticker():
        if not ticker_state["running"]:
            ticker_state["running"] = True
            page.run_task(ticker)
            page.run_task(auto_refresh_loop)

    async def schedule_os_notification(key, title, fire_at, due=None):
        if notif_service is None:
            return
        nid = int(hashlib.sha1(key.encode("utf-8")).hexdigest()[:7], 16)
        try:
            await notif_service.cancel(nid)
        except Exception:
            pass
        if fire_at is None:
            return
        try:
            granted = await notif_service.request_permissions()
            if granted is False:
                return
            due_hint = f" · due {due:%a %d %b, %I:%M %p}" if due else ""
            await notif_service.schedule(
                id=nid,
                title=f"Arcturus · {title}",
                body=f"Reminder for {title}{due_hint}",
                scheduled_time=fire_at,
            )
        except Exception:
            pass

    def open_custom_hours_dialog(task, on_saved):
        due = task["due"]
        key = user_prefix() + task["url"]
        selected = reminder_store.get_selected(key)
        presets = (24, 48, 72)
        init_mins = int(round(float(selected) * 60)) if (selected and selected not in presets) else 0
        init_w, rem = divmod(init_mins, 7 * 24 * 60)
        init_d, rem = divmod(rem, 24 * 60)
        init_h, init_m = divmod(rem, 60)

        def unit_box(label, initial):
            fld = ft.TextField(
                value=str(initial) if initial else "",
                hint_text="0",
                keyboard_type=ft.KeyboardType.NUMBER,
                text_align=ft.TextAlign.CENTER,
                border_color=P["line_strong"], border_width=1, focused_border_color=P["accent"],
                border_radius=12, filled=True, fill_color=P["surface_soft"], cursor_color=P["accent"],
                text_style=ft.TextStyle(font_family=F_DISPLAY, size=18, color=P["accent"]),
                hint_style=ft.TextStyle(font_family=F_DISPLAY, size=18, color=P["muted"]),
                content_padding=ft.Padding(left=4, top=12, right=4, bottom=12),
            )
            col = ft.Column(
                [fld, txt(label, 11, P["muted"], F_BODY_X, text_align=ft.TextAlign.CENTER)],
                spacing=5, horizontal_alignment=ft.CrossAxisAlignment.CENTER, expand=1,
            )
            return fld, col

        w_f, w_col = unit_box("Weeks", init_w)
        d_f, d_col = unit_box("Days", init_d)
        h_f, h_col = unit_box("Hours", init_h)
        m_f, m_col = unit_box("Mins", init_m)
        err = txt("", 12, ERROR_RED, F_BODY_B)

        def _parse_int(fld):
            raw = (fld.value or "").translate(_AR_DIGITS).strip()
            if not raw:
                return 0
            if not raw.isdigit():
                return None
            return int(raw)

        def save(_):
            vals = [_parse_int(f) for f in (w_f, d_f, h_f, m_f)]
            if any(v is None for v in vals):
                err.value = "Use whole numbers only (0 or higher)."
                page.update()
                return
            w_v, d_v, h_v, m_v = vals
            total_mins = (w_v * 7 * 24 * 60) + (d_v * 24 * 60) + (h_v * 60) + m_v
            if total_mins == 0:
                reminder_store.set_single(key, task["title"], due, None)
                page.run_task(schedule_os_notification, key, task["title"], None, due)
                page.pop_dialog()
                show_snack("Reminder cleared.")
                on_saved()
                return
            hours_val = round(total_mins / 60.0, 4)
            if hours_val == int(hours_val):
                hours_val = int(hours_val)
            fire_at = reminder_store.set_single(key, task["title"], due, hours_val)
            page.run_task(schedule_os_notification, key, task["title"], fire_at, due)
            page.pop_dialog()
            show_snack(f"Notification set for {fire_at:%a %d %b, %I:%M %p}.")
            on_saved()

        page.show_dialog(ice_dialog(
            "Custom reminder",
            ft.Column([
                txt(task["title"], 14, P["text"], F_BODY_X),
                txt("Notify me this long from now (leave all 0 to clear):", 12, P["muted"], F_BODY),
                ft.Row([w_col, d_col, h_col, m_col], spacing=8),
                err,
            ], tight=True, spacing=12, width=340),
            [close_button("Cancel"), ice_button("Save", save, height=42)]))

    # ------------------------------------------------------------------
    # Page transitions between screens (instant single-frame swap)
    # ------------------------------------------------------------------
    def swap(content, direction=1, animate=True):
        host = ui.get("host")
        if host is None:
            return
        if isinstance(host, ft.AnimatedSwitcher):
            host.duration = (180 if (animate and prefs["motion"]) else 1)
            host.reverse_duration = (120 if (animate and prefs["motion"]) else 1)
        host.content = content
        try:
            host.update()
        except Exception:
            pass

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
        compact_cd = not is_wide_screen()
        digits = {k: ft.Text("00", size=18 if compact_cd else 21, color=P["accent"], font_family=F_DISPLAY) for k in "dhms"}

        def digit_box(k, label):
            return ft.Column(
                [ft.Container(content=digits[k], width=48 if compact_cd else 58, height=46 if compact_cd else 54,
                              alignment=ft.Alignment.CENTER,
                              bgcolor=P["surface_soft"], border=line(1, P["line_strong"]),
                              border_radius=12,
                              shadow=neon_glow(alpha=0.14, blur=12, spread=0)),
                 txt(label, 10 if compact_cd else 11, P["muted"], F_BODY_X)],
                spacing=4, horizontal_alignment=ft.CrossAxisAlignment.CENTER)

        def colon():
            return ft.Container(content=txt(":", 18 if compact_cd else 22, P["accent"], F_DISPLAY),
                                margin=ft.Margin(left=0, top=0, right=0, bottom=16))

        last_snap = {"badge": None, "sec": None}

        def updater(delta, force=False):
            changed = False
            if state["done"]:
                badge_key = ("Done", True)
                if force or badge_key != last_snap["badge"]:
                    last_snap["badge"] = badge_key
                    urgency_text.value = "Done"
                    urgency_text.color = P["accent_ink"]
                    urgency.bgcolor = P["accent"]
                    urgency.border = line(1, P["accent"])
                    urgency.shadow = neon_glow(alpha=0.22, blur=12, spread=0)
                    changed = True
            else:
                bg, fg, glow_on = urgency_style(delta)
                label = short_remaining(delta)
                badge_key = (label, bg, fg, glow_on)
                if force or badge_key != last_snap["badge"]:
                    last_snap["badge"] = badge_key
                    urgency_text.value = label
                    urgency_text.color = fg
                    urgency.bgcolor = bg
                    urgency.border = line(1, P["accent"] if glow_on else P["line_strong"])
                    urgency.shadow = neon_glow(alpha=0.24, blur=12, spread=0) if glow_on else None
                    changed = True
            if state["open"] or force:
                t = max(int(delta.total_seconds()), 0)
                if force or t != last_snap["sec"]:
                    last_snap["sec"] = t
                    d, r = divmod(t, 86400)
                    h, r = divmod(r, 3600)
                    m, s = divmod(r, 60)
                    digits["d"].value, digits["h"].value = f"{d:02d}", f"{h:02d}"
                    digits["m"].value, digits["s"].value = f"{m:02d}", f"{s:02d}"
                    changed = True
            return changed

        if due:
            updater(due - datetime.now(), force=True)
            countdown_labels[group].append((updater, due))
            countdown_row = ft.Row(
                [digit_box("d", "Days"), colon(), digit_box("h", "Hours"), colon(),
                 digit_box("m", "Mins"), colon(), digit_box("s", "Secs")],
                alignment=ft.MainAxisAlignment.CENTER, spacing=6)
        else:
            countdown_row = txt("No due date found for this item.", 13, P["muted"])

        # --- single-select reminder (1 / 2 / 3 days or custom FROM NOW) --------------
        bell = ft.Icon(ft.Icons.NOTIFICATIONS_ACTIVE_ROUNDED, size=18, color=P["accent"], visible=False)
        done_badge = chip("DONE", P["accent"], P["accent_ink"], size=10, glow=True)
        done_badge.visible = state["done"] and not due
        chips_row = ft.Row(wrap=True, spacing=8, run_spacing=8)
        rem_caption = txt("", 12, P["muted"])

        def rebuild_chips():
            selected = reminder_store.get_selected(key)
            fire_at = reminder_store.get_fire_at(key)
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
                chips.append(make(label, selected == hours, lambda _, h=hours: toggle_preset(h)))
            is_custom_sel = selected is not None and selected not in (24, 48, 72)
            chips.append(make("Custom" + (f" ({short_offset(selected)})" if is_custom_sel else ""),
                              is_custom_sel, lambda _: open_custom_hours_dialog(task, after_custom)))
            chips_row.controls = chips
            bell.visible = selected is not None
            if passed:
                rem_caption.value = "Passed — no reminders needed."
            elif fire_at is not None:
                rem_caption.value = f"Notify on {fire_at:%a %d %b, %I:%M %p}"
            else:
                rem_caption.value = "Notify me in (pick one):"

        def after_custom():
            rebuild_chips()
            page.update()

        def toggle_preset(hours):
            if passed or not due:
                show_snack("This deadline has already passed.")
                return
            selected = reminder_store.get_selected(key)
            new_hours = None if selected == hours else hours
            fire_at = reminder_store.set_single(key, task["title"], due, new_hours)
            page.run_task(schedule_os_notification, key, task["title"], fire_at, due)
            rebuild_chips()
            if fire_at is not None:
                show_snack(f"Notification set for {fire_at:%a %d %b, %I:%M %p}.")
            else:
                show_snack("Reminder turned off.")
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
                updater(due - datetime.now(), force=True)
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
            body.append(rem_caption)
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
            if state["open"] and due:
                updater(due - datetime.now(), force=True)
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
        wide_cal = is_bento_screen()
        for m_key, m_label in (("day", "Day"), ("week", "Week"), ("month", "Month")):
            on = mode == m_key
            pill = ft.Container(
                content=txt(m_label, 11, P["accent_ink"] if on else P["muted"], F_BODY_X,
                            text_align=ft.TextAlign.CENTER),
                bgcolor=P["accent"] if on else None,
                border_radius=14,
                padding=ft.Padding(left=10, top=6, right=10, bottom=6),
                alignment=ft.Alignment.CENTER,
                shadow=neon_glow(alpha=0.22, blur=10, spread=0) if on else None,
            )
            gd = press(pill, lambda _, k=m_key: set_calendar_mode(k))
            if not wide_cal:
                gd.expand = 1
            mode_pills.append(gd)
        ui["cal_modes"].controls = mode_pills

        ui["cal_day"].visible = mode == "day"
        ui["cal_strip"].visible = mode == "week"
        ui["cal_month"].visible = mode == "month"
        if mode == "day":
            ui["cal_day"].content = build_day_focus_panel(anchor, counts)
        elif mode == "week":
            ui["cal_strip"].controls = [day_cell(ws + timedelta(days=i), counts) for i in range(7)]
        else:
            grid = month_grid(anchor)
            rows = [ft.Row([ft.Container(content=txt(w, 11, P["muted"], F_BODY_X), expand=1,
                                         alignment=ft.Alignment.CENTER) for w in WEEKDAYS])]
            for r in range(6):
                rows.append(ft.Row([day_cell(d, counts, month=anchor.month, compact=True)
                                    for d in grid[r * 7:(r + 1) * 7]], spacing=2))
            ui["cal_month"].controls = rows

    def set_calendar_mode(mode):
        cal["mode"] = mode
        if mode == "day":
            cal["selected"] = cal["anchor"]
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
        wide_cal = is_bento_screen()
        ui["cal_title"] = ft.Text("", size=17 if not wide_cal else 18, color=P["text"], font_family=F_DISPLAY,
                                  max_lines=1, overflow=ft.TextOverflow.ELLIPSIS)
        ui["cal_modes"] = ft.Row(spacing=2, tight=wide_cal)
        mode_shell = ft.Container(
            content=ui["cal_modes"],
            bgcolor=P["surface_soft"], border=line(1, P["line"]), border_radius=16, padding=3,
        )
        ui["cal_day"] = ft.Container(visible=False)
        ui["cal_strip"] = ft.Row(spacing=2)
        ui["cal_month"] = ft.Column(spacing=2, visible=False)
        prev_btn = round_button(ft.Icons.CHEVRON_LEFT_ROUNDED, lambda _: move_calendar(-1), size=32)
        next_btn = round_button(ft.Icons.CHEVRON_RIGHT_ROUNDED, lambda _: move_calendar(1), size=32)
        if wide_cal:
            header = ft.Row(
                [ui["cal_title"], ft.Container(expand=True), mode_shell, prev_btn, next_btn],
                vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=6)
            card_items = [header, ui["cal_day"], ui["cal_strip"], ui["cal_month"]]
        else:
            top_row = ft.Row(
                [ft.Container(ui["cal_title"], expand=True), prev_btn, next_btn],
                vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=6)
            card_items = [top_row, mode_shell, ui["cal_day"], ui["cal_strip"], ui["cal_month"]]
        ui["cal_card"] = glass_box(
            ft.Column(card_items, spacing=10),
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
        prompt_field = ice_field(
            None, ft.Icons.AUTO_AWESOME_ROUNDED,
            hint_text="Ask in Arabic or English…",
            hint_style=ft.TextStyle(font_family=F_BODY, size=13, color=P["muted"]),
        )
        prompt_field.expand = True
        spinner = ft.ProgressRing(width=18, height=18, stroke_width=2.5, color=P["accent"], visible=False)
        status_label = txt("", 11, P["muted"], F_BODY, expand=True, max_lines=2, overflow=ft.TextOverflow.ELLIPSIS)

        key_field = ice_field("API Key", ft.Icons.KEY_ROUNDED, password=True,
                              hint_text="Paste Google AI Studio key")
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
                is_ar = bool(re.search(r"[\u0600-\u06FF]", m["text"]))
                long_user = is_user and len(m["text"]) > 36
                bubble = ft.Container(
                    content=ft.Text(
                        m["text"], size=13, selectable=True,
                        color=P["accent_ink"] if is_user else P["text"],
                        font_family=F_BODY_B if is_user else F_BODY,
                        rtl=is_ar,
                        text_align=ft.TextAlign.RIGHT if is_ar else ft.TextAlign.LEFT,
                    ),
                    bgcolor=P["accent"] if is_user else P["surface"],
                    border=line(1, P["accent"] if is_user else P["line_strong"]),
                    border_radius=14,
                    padding=ft.Padding(left=12, top=9, right=12, bottom=9),
                    margin=ft.Margin(left=0, top=0, right=0 if is_user else 12, bottom=0),
                    expand=(not is_user) or long_user,
                )
                row_items = [ft.Container(width=40), bubble] if long_user else [bubble]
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
            for q in ("What's due soon?", "What should I study first?", "Plan study blocks", "Plan my day")
        ]

        refresh_key_banner()
        render_messages()
        dialog_w = min(520, max((page.width or 900) - 48, 280))
        clear_btn = ice_button("Clear", clear_chat, variant="secondary", height=42)
        close_btn = close_button()
        clear_btn.expand = 1
        close_btn.expand = 1
        page.show_dialog(ice_dialog(
            "Arcturus AI Study Assistant",
            ft.Container(
                content=ft.Column([
                    ft.Row([status_label, spinner], spacing=8,
                           vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    key_banner,
                    ft.Row(quick_prompts, wrap=True, spacing=6, run_spacing=6),
                    chat_holder,
                    ft.Row([
                        prompt_field,
                        round_button(ft.Icons.SEND_ROUNDED, lambda _: submit_question(),
                                     bg=P["accent"], size=46, tooltip="Send", glow=True),
                    ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    ft.Row([clear_btn, close_btn], spacing=10),
                ], spacing=10, tight=True),
                width=dialog_w,
            ),
            [],
            scrollable=True,
        ))

    def open_add_reminder_dialog(_=None):
        base = cal["selected"] or date.today()
        title_f = ice_field("Title", ft.Icons.EDIT_NOTE_ROUNDED, hint_text="What should we remind you about?")
        date_f = ice_field("Date", ft.Icons.CALENDAR_TODAY_ROUNDED, hint_text="YYYY-MM-DD")
        time_f = ice_field("Time (24h)", ft.Icons.ACCESS_TIME_ROUNDED, hint_text="HH:MM")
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

    def build_next_class_banner():
        now = datetime.now()
        now_min = now.hour * 60 + now.minute
        today_name = DAYS[(date.today().weekday() + 1) % 7]
        today_iso = date.today().isoformat()
        all_sched = schedule_store.list(user_data["username"])
        today_items = [
            e for e in all_sched
            if (e.get("category") == "weekly" and e.get("day") == today_name)
            or (e.get("category") in ("midterm", "final") and e.get("date") == today_iso)
        ]
        today_items.sort(key=lambda e: to_minutes(e["start"]))
        if not today_items:
            return None
        current = next(
            (e for e in today_items if to_minutes(e["start"]) <= now_min < to_minutes(e["end"])),
            None,
        )
        upcoming = next(
            (e for e in today_items if to_minutes(e["start"]) > now_min),
            None,
        )
        if current:
            left_m = to_minutes(current["end"]) - now_min
            tag, title_s = "IN CLASS NOW", f"{current['subject']} ({current.get('kind') or 'Class'})"
            sub_s = f"Ends {fmt_time(current['end'])} ({left_m}m left)" + (f" · {current['room']}" if current.get("room") else "")
            icon_n, glow_on = ft.Icons.PLAY_CIRCLE_FILLED_ROUNDED, True
        elif upcoming:
            wait_m = to_minutes(upcoming["start"]) - now_min
            hrs, mins = divmod(wait_m, 60)
            wait_str = f"{hrs}h {mins}m" if hrs else f"{mins}m"
            tag = "FREE BREAK" if wait_m >= 45 else "NEXT UP"
            title_s = f"{upcoming['subject']} at {fmt_time(upcoming['start'])}"
            sub_s = f"In {wait_str}" + (f" · {upcoming['room']}" if upcoming.get("room") else "") + (" · Good time for a study block" if wait_m >= 45 else "")
            icon_n, glow_on = ft.Icons.SCHEDULE_ROUNDED, wait_m <= 30
        else:
            return None
        return press(
            glass_box(
                ft.Row([
                    ft.Container(
                        content=ft.Icon(icon_n, size=22, color=P["accent_ink"]),
                        width=42, height=42, bgcolor=P["accent"], border_radius=12,
                        alignment=ft.Alignment.CENTER,
                    ),
                    ft.Column([
                        ft.Row([chip(tag, P["accent"], P["accent_ink"], size=9, glow=glow_on)], spacing=6),
                        txt(title_s, 14, P["text"], F_BODY_X, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                        txt(sub_s, 12, P["muted"], F_BODY, max_lines=2),
                    ], spacing=2, expand=True),
                    ft.Icon(ft.Icons.CHEVRON_RIGHT_ROUNDED, size=20, color=P["muted"]),
                ], spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                padding=12, glow=glow_on,
            ),
            lambda _: go_tab(3),
        )

    def build_assignments_page():
        countdown_labels["dashboard"].clear()
        wide = is_wide_screen()
        bento_on = is_bento_screen()
        first = (user_data["name"].split() or ["there"])[0]
        ui["sync_label"] = txt(sync_status_text(), 11, P["muted"], F_BODY)
        refresh_btn = round_button(
            ft.Icons.REFRESH_ROUNDED,
            lambda _: page.run_task(sync_now, True),
            size=42,
            tooltip=f"Sync now (auto-refreshes every {REFRESH_MINUTES} min)",
        )
        header = ft.Row(
            [ft.Column([display_heading("Overview", 28),
                        txt(f"Hi {first}! Here's your academic pulse.", 13, P["muted"]),
                        ui["sync_label"]],
                       spacing=2, expand=True),
             refresh_btn,
             ft.GestureDetector(content=avatar_image(46), on_tap=lambda _: go_tab(2),
                                mouse_cursor=ft.MouseCursor.CLICK)],
            spacing=10,
            vertical_alignment=ft.CrossAxisAlignment.CENTER)
        add_btn = ice_button("Reminder", open_add_reminder_dialog, icon=ft.Icons.ADD_ROUNDED, height=44)
        sync_btn = ice_button("Calendar", open_sync_dialog, variant="secondary",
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
        next_banner = build_next_class_banner()
        progress_card = build_progress_card()
        calendar_card = build_calendar_card()
        render_list()

        if bento_on:
            left_col = ft.Column(
                [*([next_banner] if next_banner else []), progress_card,
                 ft.Row([add_btn, sync_btn], spacing=12), *new_section],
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

        pad_x = 24 if wide else 18
        return ft.ListView(
            [header, *([next_banner] if next_banner else []), progress_card, calendar_card,
             ft.Row([add_btn, sync_btn], spacing=12), *new_section, ui["list_holder"]],
            spacing=16, expand=True, padding=ft.Padding(left=pad_x, top=18, right=pad_x, bottom=96 if wide else 120))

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

    def course_study_progress(course, content=None):
        cache = content if content is not None else load_course_cache(user_data["username"], course["url"])
        if not cache:
            return 0, 0, 0.0
        urls = [i["url"] for items in cache["materials"].values() for i in items]
        total = len(urls)
        if not total:
            return 0, 0, 0.0
        studied = studied_store.studied_urls(user_data["username"])
        done = sum(1 for u in urls if u in studied)
        return done, total, done / total

    def search_all_materials(query):
        q = normalize_text(query)
        if not q:
            return []
        hits = []
        for course in courses_list:
            cache = load_course_cache(user_data["username"], course["url"])
            if not cache:
                continue
            cname = course_name(course["title"])
            for key, items in cache["materials"].items():
                label = CATEGORY_LABELS[key][0]
                for item in items:
                    hay = normalize_text(f"{item['name']} {item.get('section', '')} {cname} {label}")
                    if q in hay:
                        hits.append((course, label, item))
        return hits[:25]

    def build_courses_page():
        wide = is_wide_screen()
        pad_x = 26 if wide else 18
        search_field = ice_field(
            None, ft.Icons.SEARCH_ROUNDED,
            hint_text="Search lectures, sheets, labs across all courses…",
            hint_style=ft.TextStyle(font_family=F_BODY, size=13, color=P["muted"]),
        )
        search_field.value = ui_state.get("search", "")
        content_holder = ft.Container(expand=True)

        def build_grid():
            cards = []
            for index, course in enumerate(courses_list):
                name = course_name(course["title"])
                fresh = new_count(course)
                done_n, total_n, ratio = course_study_progress(course)
                pct = int(round(ratio * 100))
                tint = DOODLE_TINTS[index % len(DOODLE_TINTS)]
                badge = chip(f"{fresh} NEW", P["accent"], P["accent_ink"], glow=True) if fresh else ft.Container()
                prog_row = ft.Column([
                    ft.Row([
                        txt(f"{done_n}/{total_n} studied" if total_n else "Open to sync", 11, P["muted"], F_BODY),
                        ft.Container(expand=True),
                        txt(f"{pct}%" if total_n else "", 11, P["accent"], F_BODY_X),
                    ]),
                    ft.ProgressBar(value=ratio, bar_height=6, color=P["accent"],
                                   bgcolor=rgba(ICE_SKY, 0.22), border_radius=4),
                ], spacing=4)
                box = glass_box(
                    ft.Column(
                        [ft.Row([ft.Container(content=doodle(course_doodle(name), 40), width=56, height=56,
                                              bgcolor=ICE_CYAN if P["is_dark"] else rgba(ICE_NAVY, 0.08),
                                              border=line(1, P["line_strong"]), border_radius=28,
                                              shadow=neon_glow(tint, alpha=0.20, blur=12, spread=0),
                                              alignment=ft.Alignment.CENTER),
                                 ft.Container(expand=True), badge],
                                vertical_alignment=ft.CrossAxisAlignment.START),
                         ft.Text(name, size=17, color=P["text"], font_family=F_DISPLAY_2, max_lines=2,
                                 overflow=ft.TextOverflow.ELLIPSIS),
                         txt(course_code(course["title"]) or "Moodle course", 11, P["muted"], F_BODY),
                         prog_row],
                        spacing=8, alignment=ft.MainAxisAlignment.SPACE_BETWEEN),
                    padding=15)
                cards.append(press(box, lambda _, c=course: show_course(c)))
            return (ft.GridView(cards, max_extent=260 if wide else 210, child_aspect_ratio=0.92 if wide else 0.84,
                                spacing=16, run_spacing=16, expand=True,
                                padding=ft.Padding(left=pad_x, top=8, right=pad_x, bottom=96 if wide else 120))
                    if cards else empty_state(course_error or "Your enrolled Moodle courses will appear here."))

        def render_courses_body():
            q = (search_field.value or "").strip()
            ui_state["search"] = q
            if not q:
                content_holder.content = build_grid()
                return
            hits = search_all_materials(q)
            if not hits:
                content_holder.content = empty_state(f"No files matched '{q}'.")
                return
            rows = []
            for course, cat_lbl, item in hits:
                rows.append(press(
                    glass_box(
                        ft.Row([
                            ft.Icon(ft.Icons.INSERT_DRIVE_FILE_ROUNDED, size=20, color=P["accent"]),
                            ft.Column([
                                txt(item["name"], 14, P["text"], F_BODY_X, max_lines=2),
                                txt(f"{course_name(course['title'])} · {cat_lbl}", 11, P["muted"], F_BODY),
                            ], spacing=2, expand=True),
                            ft.Icon(ft.Icons.OPEN_IN_NEW_ROUNDED, size=18, color=P["muted"]),
                        ], spacing=10, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                        padding=12,
                    ),
                    lambda _, i=item: open_material(i),
                ))
            content_holder.content = ft.ListView(
                rows, spacing=12, expand=True,
                padding=ft.Padding(left=pad_x, top=8, right=pad_x, bottom=96 if wide else 120),
            )

        def on_search(_):
            render_courses_body()
            page.update()

        search_field.on_change = on_search
        render_courses_body()
        return ft.Column(
            [ft.Container(
                content=ft.Column([
                    display_heading("Courses", 28),
                    txt(f"{len(courses_list)} enrolled course{'s' if len(courses_list) != 1 else ''}",
                        13, P["muted"]),
                    ft.Container(search_field, padding=ft.Padding(left=0, top=8, right=0, bottom=0)),
                ], spacing=2),
                padding=ft.Padding(left=pad_x, top=22, right=pad_x, bottom=6)),
             content_holder],
            spacing=0, expand=True)

    def material_tile(item, course, content, on_studied_change=None):
        icon, color = {
            "folder": (ft.Icons.FOLDER_ROUNDED, ICE_CYAN),
            "link": (ft.Icons.PLAY_ARROW_ROUNDED, ICE_STEEL),
            "page": (ft.Icons.ARTICLE_ROUNDED, ICE_SKY),
        }.get(item["kind"], (ft.Icons.INSERT_DRIVE_FILE_ROUNDED, ICE_NAVY if not P["is_dark"] else ICE_SKY))
        icon_ink = contrast_ink(color)
        is_file = item["kind"] not in ("folder", "link", "page")
        action_icon = {"folder": ft.Icons.CHEVRON_RIGHT_ROUNDED, "page": ft.Icons.CHEVRON_RIGHT_ROUNDED,
                       "link": ft.Icons.OPEN_IN_NEW_ROUNDED}.get(item["kind"], ft.Icons.OPEN_IN_NEW_ROUNDED)
        subtitle = " · ".join(v for v in (item["section"].strip(), item["badge"]) if v)
        new_chip = chip("NEW", P["accent"], P["accent_ink"], glow=True)
        new_chip.visible = is_new(content, item["url"])

        def on_check(e):
            studied_store.toggle(user_data["username"], item["url"])
            if on_studied_change:
                on_studied_change()
            page.update()

        chk = ft.Checkbox(
            value=studied_store.is_studied(user_data["username"], item["url"]),
            active_color=P["accent"], check_color=P["accent_ink"],
            on_change=on_check, tooltip="Mark as studied",
        )
        trailing = [new_chip]
        if is_file and not page.web:
            trailing.append(ft.IconButton(
                icon=ft.Icons.DOWNLOAD_ROUNDED, icon_size=20, icon_color=P["muted"],
                tooltip="Save to EAEAT folder",
                on_click=lambda _, i=item: page.run_task(download_and_open, i["url"], i["name"], True),
            ))
        trailing.append(ft.Icon(action_icon, size=20, color=P["text"]))
        box = glass_box(
            ft.Row([chk,
                    ft.Container(content=ft.Icon(icon, size=20, color=icon_ink), width=40, height=40,
                                 bgcolor=color, border=line(1, P["line_strong"]), border_radius=12,
                                 alignment=ft.Alignment.CENTER),
                    ft.Column([txt(item["name"], 14, font=F_BODY_X, max_lines=3),
                               txt(subtitle, 11, P["muted"], F_BODY, visible=bool(subtitle))],
                              spacing=2, expand=True),
                    *trailing],
                   spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER), padding=10)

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

        c_prog_bar = ft.ProgressBar(value=0, bar_height=7, color=P["accent"],
                                    bgcolor=rgba(ICE_SKY, 0.22), border_radius=5)
        c_prog_lbl = txt("", 11, P["muted"], F_BODY_B)

        def update_course_progress():
            done_n, total_n, ratio = course_study_progress(course, content)
            pct = int(round(ratio * 100))
            c_prog_bar.value = ratio
            c_prog_lbl.value = f"{done_n} of {total_n} materials studied · {pct}%" if total_n else "No materials yet"

        update_course_progress()

        def list_panel(controls, empty_text):
            if not controls:
                return empty_state(empty_text)
            return ft.ListView(controls, spacing=14, expand=True,
                               padding=ft.Padding(left=pad_x, top=10, right=pad_x, bottom=96 if wide else 120))

        order = [CAT_LECTURES, CAT_LABS, CAT_REFS, CAT_QBANK, CAT_EXAMS]
        for key in order:
            items = content["materials"][key]
            sections.append((CATEGORY_LABELS[key][0], len(items),
                             sum(is_new(content, i["url"]) for i in items),
                             list_panel([material_tile(i, course, content, update_course_progress) for i in items],
                                        "Nothing here yet.")))
        tasks = content["tasks"]
        sections.append(("Assignments", len(tasks), sum(is_new(content, t["url"]) for t in tasks),
                         list_panel([build_task_card(t, "course", is_new(content, t["url"])) for t in tasks],
                                    "No assignments in this course.")))
        others = content["materials"][CAT_OTHER]
        if others:
            sections.append(("Other", len(others), sum(is_new(content, i["url"]) for i in others),
                             list_panel([material_tile(i, course, content, update_course_progress) for i in others], "")))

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
        prog_box = ft.Container(
            ft.Column([c_prog_lbl, c_prog_bar], spacing=5),
            padding=ft.Padding(left=pad_x, top=0, right=pad_x, bottom=0),
        )
        return ft.Column(
            [ft.Container(header, padding=ft.Padding(left=pad_x, top=18, right=pad_x, bottom=0)),
             prog_box,
             ft.Container(tabs_row, padding=ft.Padding(left=pad_x, top=2, right=pad_x, bottom=2)),
             switcher],
            spacing=10, expand=True)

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
    async def _apply_setting_smooth(values):
        await asyncio.sleep(0.22)
        settings_store.update(user_data["username"], **values)
        apply_user_settings(user_data["username"])
        build_app_interface(start_tab=2)

    def change_setting(**values):
        page.run_task(_apply_setting_smooth, values)

    def build_profile_page():
        wide = is_wide_screen()
        bento_on = is_bento_screen()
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
                ft.Column([ft.Text(str(value), size=24, color=P["accent"], font_family=F_DISPLAY, max_lines=1),
                           txt(label, 10, P["muted"], F_BODY_X, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS)],
                          spacing=2),
                padding=12, glow=glow_on, expand=True)

        def info_row(label, value):
            return ft.Row([txt(label, 13, P["muted"], F_BODY, expand=True, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                           txt(value, 13, font=F_BODY_X, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS,
                               text_align=ft.TextAlign.RIGHT)], spacing=8)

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
            stat(due_soon, "DUE 7D"),
            stat(fresh, "NEW"),
        ], spacing=10)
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

        if bento_on:
            left_col = ft.Column([identity, stats_row, details_card], spacing=16, expand=5,
                                 horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
            right_col = ft.Column([avatar_card, theme_card, gemini_card, logout_btn], spacing=16, expand=6,
                                  horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
            return ft.ListView(
                [display_heading("Profile", 28),
                 ft.Row([left_col, right_col], spacing=18, vertical_alignment=ft.CrossAxisAlignment.START)],
                spacing=18, expand=True, padding=ft.Padding(left=26, top=24, right=26, bottom=96))

        pad_x = 24 if wide else 18
        return ft.ListView(
            [display_heading("Profile", 28), identity, stats_row, avatar_card,
             details_card, theme_card, gemini_card, logout_btn],
            spacing=16, expand=True, padding=ft.Padding(left=pad_x, top=20, right=pad_x, bottom=96 if wide else 120))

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
        all_parsed = list(entries)
        colors = assign_subject_colors([e["subject"] for e in all_parsed])
        rows = ft.Column(spacing=8, tight=True, scroll=ft.ScrollMode.AUTO)
        count = txt("", 12, P["muted"], F_BODY)
        has_exams = any(e.get("category") in ("midterm", "final") for e in all_parsed)
        enrolled_names = [normalize_text(course_name(c["title"])) for c in courses_list]

        def _matches_enrolled(subject):
            if not enrolled_names:
                return True
            s_norm = normalize_text(subject)
            # Roman numeral normalization (Math I -> Math 1, Physics II -> Physics 2)
            s_norm = re.sub(r"\bii\b", "2", re.sub(r"\bi\b", "1", s_norm))
            s_nums = re.findall(r"\d+", s_norm)
            for en in enrolled_names:
                en_nums = re.findall(r"\d+", en)
                if s_nums and en_nums and s_nums != en_nums:
                    continue
                en_words = [w for w in re.split(r"[^a-z0-9]+", en) if len(w) >= 3]
                if en_words and any(w in s_norm for w in en_words):
                    return True
            return False

        filter_state = {"only_enrolled": bool(has_exams and enrolled_names)}
        removed_ids = set()

        def active_entries():
            out = [e for e in all_parsed if e["id"] not in removed_ids]
            if filter_state["only_enrolled"]:
                filtered = [e for e in out if _matches_enrolled(e["subject"])]
                return filtered if filtered else out
            return out

        def rebuild():
            shown = active_entries()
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
                for e in shown]
            hidden_n = len([e for e in all_parsed if e["id"] not in removed_ids]) - len(shown)
            count.value = (
                f"{len(shown)} ready to save"
                + (f" ({hidden_n} non-enrolled hidden)" if hidden_n > 0 else "")
                + (f". {skipped} row(s) unreadable." if skipped else ".")
            )

        def toggle_filter(e):
            filter_state["only_enrolled"] = bool(e.control.value)
            rebuild()
            page.update()

        def remove(e):
            removed_ids.add(e["id"])
            rebuild()
            page.update()

        def save(_):
            chosen = active_entries()
            if not chosen:
                page.pop_dialog()
                return
            schedule_store.replace(user_data["username"], chosen)
            cats = {e["category"] for e in chosen}
            if sched["view"] not in cats:
                sched.update(view=sorted(cats, key=[k for k, _ in SCHEDULE_VIEWS].index)[0], day=None)
            page.pop_dialog()
            show_snack(f"Saved {len(chosen)} entr{'ies' if len(chosen) != 1 else 'y'} to your schedule.")
            refresh_schedule()

        filter_row = ft.Row([
            txt("My enrolled courses only", 12, P["text"], F_BODY_B, expand=True),
            ft.Switch(value=filter_state["only_enrolled"], on_change=toggle_filter,
                      active_track_color=P["accent"], thumb_color=P["accent_ink"],
                      inactive_track_color=P["surface_soft"]),
        ], vertical_alignment=ft.CrossAxisAlignment.CENTER, visible=bool(enrolled_names))

        rebuild()
        page.show_dialog(ice_dialog(
            "Check your schedule",
            ft.Column([filter_row, count, ft.Container(rows, height=min(64 * max(len(active_entries()), 1) + 8, 320))],
                      tight=True, spacing=10, width=380),
            [close_button("Cancel"), ice_button("Save", save, height=42)]))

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
            [close_button(),
             ice_button("Set API Key", lambda _: (page.pop_dialog(), go_tab(2)), variant="secondary", height=42),
             ice_button("Add manually", lambda _: (page.pop_dialog(), open_manual_entry_dialog()), height=42)]))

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
        subject_f = ice_field("Subject", ft.Icons.MENU_BOOK_ROUNDED, hint_text="e.g. Physics 1")
        date_f = ice_field("Date", ft.Icons.EVENT_ROUNDED, hint_text="YYYY-MM-DD or DD/MM/YYYY")
        day_f = ice_field("Weekday", ft.Icons.CALENDAR_VIEW_DAY_ROUNDED, hint_text="Optional if Date is set")
        start_f = ice_field("Start time", ft.Icons.PLAY_ARROW_ROUNDED, hint_text="e.g. 9:00 AM or 09:00")
        end_f = ice_field("End time", ft.Icons.STOP_ROUNDED, hint_text="Optional for exams; e.g. 11:00 AM")
        room_f = ice_field("Room / hall", ft.Icons.PLACE_OUTLINED, hint_text="Optional (e.g. SA2-19)")
        kind_f = ice_field("Type", ft.Icons.LABEL_OUTLINE_ROUNDED, hint_text="Lecture / Section / Lab")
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
        bento_on = is_bento_screen()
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
        if bento_on:
            toolbar = ft.Row([ui["sched_chips"], ft.Container(expand=True), upload, add_btn],
                             spacing=12, vertical_alignment=ft.CrossAxisAlignment.CENTER)
            controls = [title_block, toolbar, ui["sched_switcher"]]
        else:
            upload.expand = 1
            controls = [title_block, ui["sched_chips"], ft.Row([upload, add_btn], spacing=12), ui["sched_switcher"]]
        return ft.ListView(
            controls,
            spacing=16, expand=True, padding=ft.Padding(left=pad_x, top=22, right=pad_x, bottom=96 if wide else 120))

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
                _, orb, icon, label = item
                orb.offset = ft.Offset(0, -0.38 if on else 0.0)
                orb.scale = 1.08 if on else 0.92
                orb.bgcolor = P["accent"] if on else rgba(ICE_STEEL, 0.0)
                orb.border = line(3 if on else 0, P["bg"] if on else rgba(ICE_SKY, 0.0))
                orb.shadow = neon_glow(alpha=0.34, blur=16, spread=1) if on else None
                icon.color = P["accent_ink"] if on else P["muted"]
                label.color = P["accent"] if on else P["muted"]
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
            icon = ft.Icon(icon_name, size=22, color=P["accent_ink"] if on else P["muted"])
            orb = ft.Container(
                content=icon,
                width=46, height=46, border_radius=23,
                alignment=ft.Alignment.CENTER,
                bgcolor=P["accent"] if on else rgba(ICE_STEEL, 0.0),
                border=line(3 if on else 0, P["bg"] if on else rgba(ICE_SKY, 0.0)),
                shadow=neon_glow(alpha=0.34, blur=16, spread=1) if on else None,
                offset=ft.Offset(0, -0.38 if on else 0.0),
                scale=1.08 if on else 0.92,
                animate_offset=anim(280, ft.AnimationCurve.EASE_OUT_BACK),
                animate_scale=anim(240, ft.AnimationCurve.EASE_OUT_BACK),
                animate=anim(200),
            )
            text = ft.Text(label, size=10, color=P["accent"] if on else P["muted"], font_family=F_BODY_X)
            ui["nav"].append(("mob", orb, icon, text))
            items.append(ft.GestureDetector(
                content=ft.Container(
                    content=ft.Column([orb, text], spacing=0,
                                      alignment=ft.MainAxisAlignment.END,
                                      horizontal_alignment=ft.CrossAxisAlignment.CENTER),
                    height=64, alignment=ft.Alignment.BOTTOM_CENTER,
                ),
                on_tap=lambda _, i=i: go_tab(i), mouse_cursor=ft.MouseCursor.CLICK, expand=1))
        bar_bg = ft.Container(
            height=62,
            bgcolor=rgba(ICE_NAVY, 0.96) if P["is_dark"] else P["surface_strong"],
            border=line(1, P["line_strong"]),
            border_radius=24,
            shadow=neon_glow(alpha=0.14, blur=20, spread=0),
            left=14, right=14, bottom=12,
        )
        bar_items = ft.Container(
            content=ft.Row(items, alignment=ft.MainAxisAlignment.SPACE_AROUND),
            left=18, right=18, bottom=18,
        )
        return ft.Container(
            content=ft.Stack([bar_bg, bar_items]),
            height=90,
        )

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
        layout_state["tier"] = layout_tier()
        host = ft.AnimatedSwitcher(
            content=builders[start_tab](),
            transition=ft.AnimatedSwitcherTransition.FADE,
            duration=180 if prefs["motion"] else 1,
            reverse_duration=120 if prefs["motion"] else 1,
            expand=True,
        )
        ui["host"] = host
        if wide:
            shell = ft.Row([build_sidebar_nav(start_tab), host], spacing=0, expand=True)
            fab_box = ft.Container(content=build_ai_fab(), right=26, bottom=24)
        else:
            shell = ft.Stack([
                ft.Container(content=host, left=0, top=0, right=0, bottom=0),
                ft.Container(content=build_mobile_nav(start_tab), left=0, right=0, bottom=0),
            ], expand=True)
            fab_box = ft.Container(content=build_ai_fab(), right=18, bottom=104)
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
        sync_state.update(last=None, busy=False)
        sched.update(view="weekly", day=None)
        page.run_task(clear_credentials)
        ui.pop("host", None)
        ui.pop("sync_label", None)
        cal.update(selected=None, anchor=date.today(), mode="week")
        apply_user_settings(None)
        build_login_screen()

    def build_login_screen():
        nonlocal username_input, password_input, status_text, login_button, login_spinner, remember_input
        page.appbar = None
        def clear_err(_):
            if ui.get("login_error_box") is not None and ui["login_error_box"].visible:
                set_login_error(None)
                page.update()

        username_input = ice_field("Student ID", ft.Icons.PERSON_OUTLINE_ROUNDED, on_change=clear_err)
        password_input = ice_field("Password", ft.Icons.LOCK_OUTLINE_ROUNDED, password=True,
                                   on_submit=login_action, on_change=clear_err)
        username_input.expand = True
        password_input.expand = True
        status_text = txt("Use your university Moodle credentials.", 13, P["muted"], F_BODY,
                          text_align=ft.TextAlign.CENTER)
        login_spinner = ft.ProgressRing(width=22, height=22, stroke_width=3, color=accent(), visible=False)
        remember_input = ft.Checkbox(
            label="Stay signed in on this device", value=True, active_color=P["accent"],
            check_color=P["accent_ink"], label_style=ft.TextStyle(font_family=F_BODY_B, size=13, color=P["text"]),
        )
        err_text = txt("", 12, ERROR_RED, F_BODY_X, expand=True)
        err_box = ft.Container(
            content=ft.Row([
                ft.Icon(ft.Icons.ERROR_OUTLINE_ROUNDED, size=18, color=ERROR_RED),
                err_text,
            ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            bgcolor=rgba(ERROR_RED, 0.14),
            border=line(1.5, ERROR_RED),
            border_radius=12,
            padding=ft.Padding(left=12, top=10, right=12, bottom=10),
            visible=False,
        )
        ui["login_error_box"] = err_box
        ui["login_error_text"] = err_text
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
                 err_box,
                 remember_input,
                 ft.Row([login_button]),
                 ft.Row([login_spinner, status_text], alignment=ft.MainAxisAlignment.CENTER,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER, spacing=10)],
                spacing=14, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
            padding=24,
            offset=ft.Offset(0, 0),
            animate_offset=anim(55, ft.AnimationCurve.LINEAR),
        )
        ui["login_form"] = form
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
