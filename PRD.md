# PRD.md — Campus (EAEAT Moodle Dashboard)

## 1. Product Overview
**Campus** is an EAEAT engineering student dashboard built in Python with **Flet 1.1** (`main.py`). It scrapes EAEAT Moodle directly (no mobile API token available) to provide offline-cached course materials, live deadline countdowns, class schedules, and an AI study advisor.

## 2. Existing Working Foundation (Keep Intact)
- **Moodle Sync & Offline Cache:** Encrypted login, local JSON caching (`cache_*.json`), expired-session read-only fallback, and 10-minute background auto-sync with `NEW` file badges.
- **Course Hub:** English course names (`course_names.json`), doodles (`assets/`), and automatic AR/EN keyword sorting (`Lectures`, `Labs & Sheets`, `References`, `Question Banks`, `Past Exams`, `Other`).
- **Schedule & Profile:** Day-to-Day, Midterm, and Final timelines with the 3-tier screenshot reader, plus Profile settings.
- **Deferred Scope (Do Not Touch Now):** Multi-student credential login for shared web/ngrok links (`--web`) is deferred to a future phase; keep existing auth/proxy code untouched for now.

## 3. Current Upgrade Deliverables
1. **Arctic Ice Glassmorphism Redesign (`DESIGN.md`):**
   - Transition the entire UI to Dark Frosted Glass using strictly the 5-color palette (`#021024`, `#052659`, `#5483B3`, `#7DA0CA`, `#C1E8FF`) with `#C1E8FF` neon outer glow on active elements, plus an inverted Light Mode using the exact same 5 colors.
2. **Upgraded Main Dashboard (`Overview`):**
   - **University Progress Card:** Visual progress bars/indicators showing assignment completion rate, pending tasks, and academic status.
   - **Calendar + Live Countdowns:** Interactive day/week/month calendar highlighting due dates alongside assignment cards with live `Days : Hours : Mins : Secs` countdowns and reminders.
   - **Embedded Gemini AI Study Assistant:** A built-in glass chat widget powered by `GEMINI_API_KEY` (`GEMINI_MODEL`) that reads active deadlines, overdue tasks, courses, and today's schedule to answer prioritization questions (*"What's due soon?"*, *"What should I study first?"*).