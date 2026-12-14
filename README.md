<div align="center">
  <img src="assets/icon.png" alt="Arcturus Logo" width="110" />
  <h1>Arcturus · EAEAT Student Companion</h1>
  <p><strong>A fast, Arctic Ice Moodle companion app for EAEAT engineering students — built for Android, Windows, and Web.</strong></p>

  <p>
    <a href="https://github.com/aliahmd-07/Arcturus/releases/latest">
      <img src="https://img.shields.io/badge/Download-Android%20%26%20Windows%20(Latest)-C1E8FF?style=for-the-badge&logo=github&logoColor=021024" alt="Download Latest Release" />
    </a>
  </p>

  <p>
    <img src="https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python" />
    <img src="https://img.shields.io/badge/Flet-1.x-052659?style=flat-square&logo=flutter&logoColor=C1E8FF" alt="Flet" />
    <img src="https://img.shields.io/badge/Platform-Android%20%7C%20Windows%20%7C%20Web-5483B3?style=flat-square" alt="Platforms" />
    <img src="https://img.shields.io/badge/License-MIT-7DA0CA?style=flat-square" alt="License" />
  </p>
</div>

---

## ✨ Key Features

| Feature | Description |
|---|---|
| **Live Overview & Next Class Banner** | See your current class, next lecture/hall countdown, free breaks, academic progress `%`, and interactive Day/Week/Month deadline calendar in one screen. |
| **10-Minute Auto-Sync & `NEW` Badges** | Automatically checks EAEAT Moodle every 10 minutes while open, highlights newly uploaded files/assignments, and pops up `"New in your courses"`. |
| **Smart Course Hub & Study Progress** | Automatic AR/EN categorization (`Lectures`, `Labs & Sheets`, `References`, `Question Banks`, `Past Exams`, `Other`), global search across all courses, **Studied** checkboxes, and per-course `%` progress bars. |
| **Quick-Open Files (No Clutter)** | Tap any lecture or sheet to open immediately in Google Drive / PDF Viewer without cluttering Downloads—or tap the explicit `↓` icon to save into your organized `Downloads/EAEAT` folder. |
| **3-Tier Schedule Reader + Exam Filter** | Upload Arabic/English timetable or Final Exam screenshots (Gemini Vision + OCR fallback) with automatic filtering to your enrolled Moodle courses. |
| **Arcturus AI Study Assistant (AR/EN)** | Context-aware study advisor that reads your deadlines, today's classes, and free breaks to plan study blocks in **Arabic** or **English** (with offline Smart Priority fallback). |
| **Stay Signed In & Arctic Ice Themes** | Built-in device login persistence (`SharedPreferences`), Dark Midnight Ice & eye-friendly Arctic Frost Light mode, and responsive desktop/split-screen/mobile layouts. |

---

## 🏗️ Project Architecture

```text
Arcturus/
├── main.py         # Flet 1.x UI shell, navigation, dialogs, and entry point
├── config.py       # App constants, mobile-safe paths, and text/time helpers
├── theme.py        # Arctic Ice dark/light palettes, fonts, and course metadata
├── storage.py      # Atomic JSON stores (settings, reminders, schedules, studied items)
├── moodle.py       # EAEAT Moodle scraping, AR/EN sorting, caching, .ics export, file proxy
├── ai.py           # Gemini API client with fast fallback + AI Study Assistant
├── schedule.py     # 3-tier timetable screenshot reader & timeline/break builder
├── assets/         # Custom icon, splash screen, fonts, avatars, and course doodles
├── pyproject.toml  # Flet 1.x Android & Windows build configuration
├── Dockerfile      # Container deployment for web/PWA hosting
└── .github/workflows/build.yml  # Automated cloud APK & Windows builds
```

---

## 🚀 Getting Started

### Run Locally (Desktop or Web)
```bash
pip install -r requirements.txt
python main.py          # Desktop app
python main.py --web    # Local web app on http://localhost:8550
```

### Download Pre-Built Android `.apk` & Windows App
Every push to `main` triggers **GitHub Actions → Build Arcturus Apps** ([`.github/workflows/build.yml`](.github/workflows/build.yml)), producing ready-to-install artifacts for **Android** and **Windows** automatically.

### Privacy & Security
- All Moodle logins connect **directly from your device** to `eaeatlms.mans.edu.eg`—no third-party server stores your university password.
- No personal `GEMINI_API_KEY`, schedules, or course caches are committed to this repository (enforced via `.gitignore`). Students can paste their own free Google AI Studio key inside **Profile → Gemini AI Key**.

---

## 📄 License
Distributed under the [MIT License](LICENSE).
