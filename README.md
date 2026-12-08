# Arcturus · EAEAT Student Companion

**Arcturus** is an Arctic Ice Glassmorphism Moodle companion app for EAEAT engineering students built with **Python + Flet 1.x**.

Your personal files (`settings.json`, `schedules.json`, `cache_*.json`, etc.) stay safely in your original dev folder—this repository contains only clean, shareable source code.

---

## 1. Build Real Apps Automatically on GitHub (Zero Android SDK Needed Locally)
1. Create a new repository on GitHub (e.g. `arcturus`).
2. Upload/push everything inside this `Arcturus` folder to the `main` branch.
3. Open the **Actions** tab on GitHub → run or wait for **Build Arcturus Apps** to finish.
4. Download:
   - `arcturus-android-apk-*` → Real Android `.apk` you can install & share on WhatsApp/Telegram.
   - `arcturus-windows-*` → Packaged Windows desktop build.

---

## 2. Optional Web / PWA Host (for iPhone & Browser Testing)
- Uses `Dockerfile` + `render.yaml` (`FLET_WEB=1`, `PORT`, `FLET_SECRET_KEY`).
- Local web test:
  ```bash
  set FLET_SECRET_KEY=replace-with-a-random-secret
  python main.py --web
  ```
- **API key safety:** Do not hardcode your personal `GEMINI_API_KEY` into public `.apk`/`.exe` builds. Students get Smart Priority Mode out of the box and can paste their own free Google AI Studio key in **Profile → Gemini AI Key**.
