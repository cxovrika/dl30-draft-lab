# DreamLeague S30 Live Draft Lab — Project Handoff & Context

## First Step (If User Uploaded `dl30-draft-lab.zip`)
If the user uploaded `dl30-draft-lab.zip` into this repo-connected chat instead of pushing from their PC:
1. Extract `dl30-draft-lab.zip` directly over the cloned `cxovrika/dl30-draft-lab` repo root (the zip contains a top-level `dl30-draft-lab/` folder with all 18 flat files + `.github/workflows/sync.yml`).
2. Verify `git status`, commit (`feat: Patch 7.42 backfill (max 15g/team) + 3-way scope toggle`), and `git push origin main` — GitHub Actions will automatically sync & deploy `https://cxovrika.github.io/dl30-draft-lab/`.

## Overview
Live scouting and Captain's Mode draft simulator built for **GamerLegion** (and coaches/analysts) for **DreamLeague Season 30** (`leagueid = 20635`, Patch `7.42a`, 24 teams, started Dec 2, 2026).

- **Repo:** `https://github.com/cxovrika/dl30-draft-lab`
- **Live Site (GitHub Pages via Actions):** `https://cxovrika.github.io/dl30-draft-lab/`

## Architecture (Flat Repo Layout)
All files live cleanly at the repo root (except `.github/workflows/sync.yml`):
- `index.html` — **Team Scout** (all 24 DL30 teams: `Pools & Overview`, `Hero Analytics`, compact 4-col `Hero Combos`, `Match Log`)
- `simulator.html` — **Draft Simulator** (Patch 7.42 24-step CM, bipartite flex-pick solver, live role pressure, combo impact preview)
- `meta.html` — **Tournament Meta** (KPI strip, 24-team directory, sortable Hero Meta table, Recent Maps feed)
- `common.js` & `theme.css` — Shared Dark/Light theme toggle + **3-way navbar data scope switcher** (`DL30 | All 7.42 | Pre-DL30`, persisted in `localStorage`, defaults to `All 7.42`)
- `sync_dl30.py` + `.github/workflows/sync.yml` — Runs every **20 minutes** (+ manual `workflow_dispatch`), pulls new `leagueid = 20635` matches from OpenDota, updates `matches_cache.json`, compiles `dl30.json` + `all_742.json` (+ frozen `pre_dl30.json`), commits if changed, and deploys to GitHub Pages via `actions/deploy-pages@v4`.
- `rosters.json` — Verified `account_id` / name → `P1–P5` mapping for all 24 DL30 teams (110/120 exact `account_id`s + name aliases + GPM fallback so zero players ever get `pos: 0`).
- `pre_dl30_cache.json` — Frozen pre-DL30 Patch `7.42` (`patch >= 61`, `>= 2026-11-18T21:28:07Z`) matches (93 unique maps across 19 active DL30 teams; strictly capped at **max 15 most recent maps per team** inside `sync_dl30.py`).
- `heroes.json`, `hero_icons.json`, `tailwindcss.js` — Bundled locally (zero external CDN dependencies).

## Established UX Preferences (From GamerLegion Assistant Coach Feedback)
1. **Keep it visually clean & scannable — zero fluff:** No big promo headers, no long prose walls, no warning/hybrid-scout note banners, no extra scenario preset bars.
2. **Draft Simulator:**
   - **Combined compact `Ally & Opp Pools` (side-by-side P1–P5)** is the **default 1st tab**; **`Hero Grid (127)`** is the **2nd tab**.
   - **Singles-only suggestions** (6 hero cards per step; no Duo/Mix toggles in the GL coach-facing simulator).
   - Default matchup: `GamerLegion` vs `RISE` (also supports `?ally=<slug>&opp=<slug>` URL params).
3. **Team Scout / Hero Combos:**
   - Locked to **Hero + Position (`P1–P5`)** — no extra scope/mode dropdown clutter.
   - Compact **4-column single-row chip grid** so combos fit with minimal scrolling.
4. **Navbar Data Scope Switch:**
   - Single compact segmented pill in the sticky top navbar: `[ DL30 | All 7.42 | Pre-DL30 ]` (default `All 7.42`), switches datasets live in-place without resetting active drafts.

## Known Technical Notes & Future Tuning Ideas
- **OpenDota IPv4:** Force `AF_INET` in Python `urllib` (IPv6 routes to OpenDota hang on some runners); `sync_dl30.py` already handles this.
- **Impostor Team ID Guard:** Lowercase `og` (`team_id = 9239282`) is NOT `OG` (`team_id = 2586976`); `1win` (`10182357`) = `1w Team`; `Inner Circle x Insanity` (`10251974`) = `IC x Insanity`. All handled in `sync_dl30.py`.
- **Suggestion Engine Tuning Insights (from 5-map Liquid vs Yandex BLAST SLAM IX Grand Final backtest — 42.5% Top-6 overall, 54.3% P1 Bans, 50.0% P2 Picks):**
  - *Perma-banned heroes (`pn = 0`, high `ob`)* like Chen/Batrider/Enigma are currently underweighted because `pn = 0` gives 0 combo/WR score (and `ob < 3` is filtered out). Boosting `ob` weight and adding a P1 "slipped through bans" bonus is a high-impact next improvement if requested.
  - *Mid-series adaptation:* 37.5% of Games 2–5 bans in a BO5 target heroes the opponent just played earlier in the same series.
