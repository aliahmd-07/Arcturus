# DESIGN.md — Arctic Ice Glassmorphism System (Strict 5-Color Palette)

## 1. Locked 5-Color Palette (DO NOT ADD OTHER COLORS)
- `#021024` — Midnight Obsidian (Dark base / Light primary ink)
- `#052659` — Deep Navy (Dark glass surface / Ambient radial glow)
- `#5483B3` — Steel Blue (Glass borders / Secondary controls)
- `#7DA0CA` — Sky Periwinkle (Muted labels / Progress tracks / Icons)
- `#C1E8FF` — Ice Neon Cyan (Primary dark text / Active pills / Neon glow source)

## 2. Frosted Glass & Neon Glow Rules
- **Default Dark Mode (Midnight Ice):**
  - Base background: `#021024` with soft radial ambient glow blobs in `#052659` and `#5483B3` (opacity `0.25`).
  - Glass Cards: `#052659` at `0.45` opacity, `ft.Blur(18, 18)`, `border_radius=20`, and `1px` border in `#7DA0CA` at `0.25` opacity.
  - **Neon Glow Effect:** Active tabs, primary CTA buttons, countdown digits, and AI chat accents use `#C1E8FF` fill/text paired with a soft diffused outer `BoxShadow` (`color="#C1E8FF"` at `0.28` opacity, `blur_radius=18`, `spread_radius=1`).
- **Optional Light Mode (Arctic Frost — Inverted Same Palette):**
  - Base background: `#C1E8FF` (softened frost tint), translucent white-ice cards with `#5483B3` hairline borders, and `#021024` / `#052659` for high-contrast typography.

## 3. Typography & Layout
- **Fonts:** `Syne` (Bold/ExtraBold) for titles, progress metrics, and countdown digits; `Plus Jakarta Sans` for body text.
- **Main Dashboard Overview:** Academic progress summary card + Calendar + Assignments with live countdowns + Embedded Gemini AI Study Assistant card (`GEMINI_API_KEY`).
- **UI Language:** Strictly English-only UI labels (scraped Arabic course/file names display cleanly inside cards).