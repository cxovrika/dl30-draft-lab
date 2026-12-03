# DreamLeague Season 30 — Live Draft Lab

Live, strictly **DreamLeague Season 30** (`leagueid = 20635`, Patch 7.42a) scouting and Captain's Mode draft simulation tool covering all **24 participating teams**.

- **Live Site:** https://cxovrika.github.io/dl30-draft-lab/
- **Team Scout (`index.html`):** P1–P5 player hero pools, top pick/ban quadrants, Hero Analytics, compact 4-col Hero Combos (Hero+Pos), and Match Log for all 24 teams.
- **Draft Simulator (`simulator.html`):** Combined compact Ally & Opp P1–P5 Pools default tab, Hero Grid (127) 2nd tab, Singles-only suggestions, bipartite flex-pick solver, and live combo disruption previews.
- **Tournament Meta (`meta.html`):** Live DreamLeague S30 hero contest/winrate table, Radiant/Dire & 1st/2nd Pick splits, 24-team directory, and latest completed maps.

## Automatic Updates
A GitHub Actions workflow (`.github/workflows/sync.yml`) runs **once per hour** (`17 * * * *`) to fetch newly completed matches from OpenDota (`GET /api/leagues/20635/matches`), resolves P1–P5 positions via `rosters.json` + GPM fallback, updates `dl30.json` and `all_742.json`, and redeploys GitHub Pages automatically.

You can also trigger an immediate sync anytime via **Actions → Sync DreamLeague S30 & Deploy Pages → Run workflow**.
