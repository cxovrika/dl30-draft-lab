#!/usr/bin/env python3
"""
Incremental DreamLeague Season 30 (OpenDota leagueid=20635) syncer.
Fetches newly completed CM matches, caches raw payloads in data/matches_cache.json,
resolves exact P1-P5 positions using data/rosters.json + GPM/lane fallback,
and compiles data/dl30.json for the live Tournament Meta, Team Scout, and Draft Simulator UI.
"""

import argparse
import datetime
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = ROOT
LEAGUE_ID = 20635

# Patch 7.42 CM step -> phase map (1-indexed orders 1..24)
PHASE_BY_ORDER = {
    1: 1, 2: 1, 3: 1, 4: 1, 5: 1, 6: 1, 7: 1, 8: 1, 9: 1,
    10: 2, 11: 2, 12: 2, 13: 2, 14: 2, 15: 2, 16: 2, 17: 2, 18: 2,
    19: 3, 20: 3, 21: 3, 22: 3, 23: 3, 24: 3,
}

# Prefer IPv4 where IPv6 routes to OpenDota hang
_orig_getaddrinfo = socket.getaddrinfo
def _ipv4_getaddrinfo(*args, **kwargs):
    res = _orig_getaddrinfo(*args, **kwargs)
    v4 = [r for r in res if r[0] == socket.AF_INET]
    return v4 or res
socket.getaddrinfo = _ipv4_getaddrinfo


def fetch_json(url, retries=3):
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "dl30-draft-lab/1.0"})
            with urllib.request.urlopen(req, timeout=25) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < retries - 1:
                time.sleep(2.5 * (attempt + 1))
                continue
            raise
        except Exception:
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise


def slugify(name):
    s = re.sub(r"[^a-z0-9]+", "_", (name or "unknown").lower()).strip("_")
    return s or "unknown"


def make_tag(name):
    words = re.findall(r"[A-Za-z0-9]+", name or "")
    if not words:
        return "TBD"
    if len(words) == 1:
        return words[0][:4].upper()
    if words[0].lower() == "team" and len(words) >= 2:
        return words[1][:4].upper()
    return "".join(w[0] for w in words[:4]).upper()


def load_rosters():
    path = os.path.join(DATA_DIR, "rosters.json")
    return json.load(open(path, "r", encoding="utf-8"))


def load_heroes():
    path = os.path.join(DATA_DIR, "heroes.json")
    heroes = json.load(open(path, "r", encoding="utf-8"))
    by_id = {h["id"]: h["h"] for h in heroes}
    return heroes, by_id


def resolve_team_identity(raw_name, team_players, rosters):
    """Map an OpenDota side to its canonical DL30 team name & tag."""
    acc_map = rosters.get("account_positions", {})
    name_map = rosters.get("name_positions", {})
    teams_by_lower = {t["name"].lower(): t for t in rosters.get("teams", [])}

    # 1. Exact team name match
    if raw_name and raw_name.strip().lower() in teams_by_lower:
        t = teams_by_lower[raw_name.strip().lower()]
        return t["name"], t["tag"]

    # 2. Roster overlap vote (handles rebrands / temporary lobby tags like Royal Bear -> RISE)
    votes = Counter()
    for p in team_players:
        aid = str(p.get("account_id") or "")
        if aid in acc_map:
            votes[acc_map[aid]["team"]] += 2
            continue
        for fld in ("name", "personaname"):
            nm = (p.get(fld) or "").strip().lower()
            if nm in name_map:
                votes[name_map[nm]["team"]] += 1
                break
    if votes:
        top_team, score = votes.most_common(1)[0]
        if score >= 3 and top_team.lower() in teams_by_lower:
            t = teams_by_lower[top_team.lower()]
            return t["name"], t["tag"]

    clean = (raw_name or "Unknown Team").strip()
    return clean, make_tag(clean)


def assign_positions(team_players, rosters):
    """
    Guarantee every player on a 5-man team gets a unique position 1..5:
      Tier 1: rosters.json account_id match
      Tier 2: rosters.json player name match
      Tier 3: OpenDota lane_role + GPM ranking for any unassigned slots (stand-ins / new accounts)
    Returns list of dicts with keys: hero_id, name, pos, k, d, a, gpm.
    """
    acc_map = rosters.get("account_positions", {})
    name_map = rosters.get("name_positions", {})

    assigned = {}  # idx -> (pos, display_name)
    used_pos = set()

    # Tier 1: account_id
    for idx, p in enumerate(team_players):
        aid = str(p.get("account_id") or "")
        if aid in acc_map:
            info = acc_map[aid]
            pos = info["pos"]
            if pos not in used_pos:
                assigned[idx] = (pos, info["name"])
                used_pos.add(pos)

    # Tier 2: name match
    for idx, p in enumerate(team_players):
        if idx in assigned:
            continue
        for fld in ("name", "personaname"):
            nm = (p.get(fld) or "").strip()
            if nm.lower() in name_map:
                info = name_map[nm.lower()]
                pos = info["pos"]
                if pos not in used_pos:
                    assigned[idx] = (pos, info["name"])
                    used_pos.add(pos)
                    break

    # Tier 3: unassigned players -> use lane_role if available, then GPM descending onto remaining positions
    unassigned = [i for i in range(len(team_players)) if i not in assigned]
    rem_pos = sorted(p for p in (1, 2, 3, 4, 5) if p not in used_pos)
    if unassigned and rem_pos:
        # Sort unassigned by GPM descending (highest farm -> lowest remaining pos number: 1, 2, 3, 4, 5)
        # Boost mid lane_role==2 slightly when pos 2 is open
        def sort_key(i):
            p = team_players[i]
            gpm = p.get("gold_per_min") or 0
            nw = p.get("net_worth") or 0
            return (gpm, nw)
        unassigned.sort(key=sort_key, reverse=True)
        for idx, pos in zip(unassigned, rem_pos):
            p = team_players[idx]
            disp = (p.get("name") or p.get("personaname") or f"Player{pos}").strip()
            assigned[idx] = (pos, disp)

    out = []
    for idx, p in enumerate(team_players):
        pos, disp = assigned.get(idx, (0, (p.get("name") or p.get("personaname") or "?").strip()))
        out.append({
            "hero_id": p.get("hero_id"),
            "name": disp,
            "pos": pos,
            "k": int(p.get("kills") or 0),
            "d": int(p.get("deaths") or 0),
            "a": int(p.get("assists") or 0),
            "gpm": int(p.get("gold_per_min") or 0),
        })
    return out


def compile_dl30(raw_matches, rosters, heroes_list, hero_by_id):
    # Initialize all 24 scheduled DL30 teams so rosters are browsable even at 0 maps
    teams_acc = {}
    preferred_order = []
    for t in rosters.get("teams", []):
        tid = slugify(t["name"])
        preferred_order.append(tid)
        teams_acc[tid] = {
            "id": tid,
            "name": t["name"],
            "tag": t["tag"],
            "games": 0, "wins": 0, "losses": 0,
            "rad_g": 0, "rad_w": 0, "dire_g": 0, "dire_w": 0,
            "fp_g": 0, "fp_w": 0, "sp_g": 0, "sp_w": 0,
            "dur_sum": 0,
            "roster": {str(p["pos"]): p["name"] for p in t["players"]},
            "heroes": defaultdict(lambda: {"pn": 0, "pw": 0, "pl": 0, "p1": 0, "p3": 0, "bn": 0, "ob": 0, "vn": 0, "vw": 0, "vl": 0, "pos": Counter()}),
            "pools_raw": {str(pos): defaultdict(lambda: {"n": 0, "w": 0, "l": 0, "k": 0, "d": 0, "a": 0, "gpm": 0}) for pos in range(1, 6)},
            "duos_raw": {},
            "trios_raw": {},
            "matches": [],
        }

    def ensure_team(tname, ttag, assigned_players):
        tid = slugify(tname)
        if tid not in teams_acc:
            teams_acc[tid] = {
                "id": tid, "name": tname, "tag": ttag,
                "games": 0, "wins": 0, "losses": 0,
                "rad_g": 0, "rad_w": 0, "dire_g": 0, "dire_w": 0,
                "fp_g": 0, "fp_w": 0, "sp_g": 0, "sp_w": 0,
                "dur_sum": 0,
                "roster": {str(p["pos"]): p["name"] for p in assigned_players if p["pos"]},
                "heroes": defaultdict(lambda: {"pn": 0, "pw": 0, "pl": 0, "p1": 0, "p3": 0, "bn": 0, "ob": 0, "vn": 0, "vw": 0, "vl": 0, "pos": Counter()}),
                "pools_raw": {str(pos): defaultdict(lambda: {"n": 0, "w": 0, "l": 0, "k": 0, "d": 0, "a": 0, "gpm": 0}) for pos in range(1, 6)},
                "duos_raw": {},
                "trios_raw": {},
                "matches": [],
            }
        return teams_acc[tid]

    # Global tournament meta accumulators
    meta_heroes = defaultdict(lambda: {
        "h": "", "picks": 0, "bans": 0, "wins": 0,
        "p1_picks": 0, "p1_bans": 0, "p2_picks": 0, "p3_picks": 0,
        "pos": Counter(),
    })
    global_rad_w = 0
    global_fp_w = 0
    global_dur = 0
    recent_matches = []
    valid_maps = 0

    sorted_matches = sorted(raw_matches.values(), key=lambda m: (m.get("start_time") or 0, m.get("match_id") or 0))

    for m in sorted_matches:
        pb = sorted(m.get("picks_bans") or [], key=lambda x: x.get("order", 0))
        players = m.get("players") or []
        if len(pb) < 20 or len(players) < 10 or m.get("radiant_win") is None:
            continue
        # Skip short remakes (< 5 min)
        if (m.get("duration") or 0) < 300:
            continue

        rad_raw = [p for p in players if (p.get("player_slot") or 0) < 128]
        dire_raw = [p for p in players if (p.get("player_slot") or 0) >= 128]
        if len(rad_raw) != 5 or len(dire_raw) != 5:
            continue

        rad_name_raw = (m.get("radiant_team") or {}).get("name") or m.get("radiant_name") or "Radiant"
        dire_name_raw = (m.get("dire_team") or {}).get("name") or m.get("dire_name") or "Dire"

        rad_name, rad_tag = resolve_team_identity(rad_name_raw, rad_raw, rosters)
        dire_name, dire_tag = resolve_team_identity(dire_name_raw, dire_raw, rosters)

        rad_assigned = assign_positions(rad_raw, rosters)
        dire_assigned = assign_positions(dire_raw, rosters)

        rad_team = ensure_team(rad_name, rad_tag, rad_assigned)
        dire_team = ensure_team(dire_name, dire_tag, dire_assigned)

        rad_win = bool(m["radiant_win"])
        fp_team_num = pb[0].get("team", 0)  # 0=radiant, 1=dire
        rad_fp = (fp_team_num == 0)
        dur = int(m.get("duration") or 0)
        start_ts = int(m.get("start_time") or 0)
        date_str = datetime.datetime.fromtimestamp(start_ts, tz=datetime.timezone.utc).strftime("%b %d") if start_ts else ""
        rad_score = int(m.get("radiant_score") or 0)
        dire_score = int(m.get("dire_score") or 0)

        valid_maps += 1
        if rad_win:
            global_rad_w += 1
        if (rad_fp and rad_win) or ((not rad_fp) and (not rad_win)):
            global_fp_w += 1
        global_dur += dur

        rad_by_hid = {p["hero_id"]: p for p in rad_assigned}
        dire_by_hid = {p["hero_id"]: p for p in dire_assigned}

        # Update global hero meta
        for x in pb:
            hid = x.get("hero_id")
            hname = hero_by_id.get(hid)
            if not hname:
                continue
            o = int(x.get("order", 0)) + 1
            ph = PHASE_BY_ORDER.get(o, 3)
            mh = meta_heroes[hname]
            mh["h"] = hname
            if x.get("is_pick"):
                mh["picks"] += 1
                is_rad_pick = (x.get("team") == 0)
                if (is_rad_pick and rad_win) or ((not is_rad_pick) and (not rad_win)):
                    mh["wins"] += 1
                if ph == 1:
                    mh["p1_picks"] += 1
                elif ph == 2:
                    mh["p2_picks"] += 1
                else:
                    mh["p3_picks"] += 1
                pinfo = (rad_by_hid if is_rad_pick else dire_by_hid).get(hid)
                if pinfo and pinfo["pos"]:
                    mh["pos"][str(pinfo["pos"])] += 1
            else:
                mh["bans"] += 1
                if ph == 1:
                    mh["p1_bans"] += 1

        # Update per-team stats for BOTH sides
        side_specs = [
            (0, rad_team, dire_team, "radiant", rad_fp, rad_win, rad_assigned, rad_by_hid, f"{rad_score}-{dire_score}"),
            (1, dire_team, rad_team, "dire", not rad_fp, not rad_win, dire_assigned, dire_by_hid, f"{dire_score}-{rad_score}"),
        ]
        for side_num, team, opp, map_side, is_fp, won, assigned, by_hid, score_txt in side_specs:
            team["games"] += 1
            if won:
                team["wins"] += 1
            else:
                team["losses"] += 1
            if map_side == "radiant":
                team["rad_g"] += 1
                if won:
                    team["rad_w"] += 1
            else:
                team["dire_g"] += 1
                if won:
                    team["dire_w"] += 1
            if is_fp:
                team["fp_g"] += 1
                if won:
                    team["fp_w"] += 1
            else:
                team["sp_g"] += 1
                if won:
                    team["sp_w"] += 1
            team["dur_sum"] += dur

            # Update roster names with latest seen player names
            for p in assigned:
                if p["pos"] and str(p["pos"]) not in team["roster"]:
                    team["roster"][str(p["pos"])] = p["name"]

            draft_compact = []
            picked_items = []
            for x in pb:
                hid = x.get("hero_id")
                hname = hero_by_id.get(hid)
                if not hname:
                    continue
                o = int(x.get("order", 0)) + 1
                ph = PHASE_BY_ORDER.get(o, 3)
                is_ours = (x.get("team") == side_num)
                is_pick = bool(x.get("is_pick"))
                hs = team["heroes"][hname]

                rec = {"o": o, "p": ph, "t": "P" if is_pick else "B", "by": "team" if is_ours else "opp", "h": hname}
                if is_ours and is_pick:
                    hs["pn"] += 1
                    if won:
                        hs["pw"] += 1
                    else:
                        hs["pl"] += 1
                    if ph == 1:
                        hs["p1"] += 1
                    elif ph == 3:
                        hs["p3"] += 1
                    pinfo = by_hid.get(hid)
                    if pinfo and pinfo["pos"]:
                        pos = pinfo["pos"]
                        hs["pos"][str(pos)] += 1
                        rec["pos"] = pos
                        rec["pl"] = pinfo["name"]
                        rec["kda"] = f"{pinfo['k']}/{pinfo['d']}/{pinfo['a']}"
                        pr = team["pools_raw"][str(pos)][hname]
                        pr["n"] += 1
                        if won:
                            pr["w"] += 1
                        else:
                            pr["l"] += 1
                        pr["k"] += pinfo["k"]
                        pr["d"] += pinfo["d"]
                        pr["a"] += pinfo["a"]
                        pr["gpm"] += pinfo["gpm"]
                        picked_items.append({"h": hname, "pos": pos})
                elif is_ours and not is_pick:
                    hs["bn"] += 1
                elif (not is_ours) and not is_pick:
                    hs["ob"] += 1
                else:
                    # Opponent pick
                    hs["vn"] += 1
                    if not won:
                        # Opponent won with this hero vs team -> counter win!
                        hs["vw"] += 1
                    else:
                        hs["vl"] += 1
                draft_compact.append(rec)

            # Record Hero+Pos duos & trios
            picked_items.sort(key=lambda it: (it["pos"], it["h"]))
            for i in range(len(picked_items)):
                for j in range(i + 1, len(picked_items)):
                    pair = [picked_items[i], picked_items[j]]
                    k = "|".join(f"{it['pos']}:{it['h']}" for it in pair)
                    if k not in team["duos_raw"]:
                        team["duos_raw"][k] = {"items": pair, "n": 0, "w": 0, "l": 0}
                    team["duos_raw"][k]["n"] += 1
                    if won:
                        team["duos_raw"][k]["w"] += 1
                    else:
                        team["duos_raw"][k]["l"] += 1
                    for k_idx in range(j + 1, len(picked_items)):
                        trio = [picked_items[i], picked_items[j], picked_items[k_idx]]
                        tk = "|".join(f"{it['pos']}:{it['h']}" for it in trio)
                        if tk not in team["trios_raw"]:
                            team["trios_raw"][tk] = {"items": trio, "n": 0, "w": 0, "l": 0}
                        team["trios_raw"][tk]["n"] += 1
                        if won:
                            team["trios_raw"][tk]["w"] += 1
                        else:
                            team["trios_raw"][tk]["l"] += 1

            team["matches"].append({
                "id": m["match_id"], "date": date_str, "ts": start_ts,
                "opp": opp["name"], "opp_tag": opp["tag"],
                "side": map_side, "fp": is_fp, "win": won,
                "score": score_txt, "dur": dur,
                "draft": draft_compact,
            })

        recent_matches.append({
            "id": m["match_id"], "date": date_str, "ts": start_ts,
            "rad": rad_name, "rad_tag": rad_tag, "dire": dire_name, "dire_tag": dire_tag,
            "rad_win": rad_win, "fp_rad": rad_fp, "score": f"{rad_score}-{dire_score}", "dur": dur,
            "rad_picks": [hero_by_id.get(p["hero_id"], "") for p in sorted(rad_assigned, key=lambda z: z["pos"])],
            "dire_picks": [hero_by_id.get(p["hero_id"], "") for p in sorted(dire_assigned, key=lambda z: z["pos"])],
        })

    # Finalize teams dictionary cleanly
    final_teams = {}
    all_tids = list(preferred_order) + [k for k in sorted(teams_acc.keys()) if k not in preferred_order]
    active_teams = 0

    for tid in all_tids:
        t = teams_acc[tid]
        if t["games"] > 0:
            active_teams += 1

        heroes_clean = {}
        for hname, st in t["heroes"].items():
            heroes_clean[hname] = {
                "pn": st["pn"], "pw": st["pw"], "pl": st["pl"],
                "p1": st["p1"], "p3": st["p3"],
                "bn": st["bn"], "ob": st["ob"],
                "vn": st["vn"], "vw": st["vw"], "vl": st["vl"],
                "pos": dict(st["pos"]),
            }

        pools_clean = {}
        for pos_s in ("1", "2", "3", "4", "5"):
            entries = []
            for hname, pr in t["pools_raw"][pos_s].items():
                n = max(1, pr["n"])
                entries.append({
                    "h": hname, "n": pr["n"], "w": pr["w"], "l": pr["l"],
                    "kda": f"{pr['k']/n:.1f}/{pr['d']/n:.1f}/{pr['a']/n:.1f}",
                    "gpm": round(pr["gpm"] / n),
                })
            entries.sort(key=lambda e: (-e["n"], -e["w"], e["h"]))
            pools_clean[pos_s] = entries

        duos_clean = sorted(
            [c for c in t["duos_raw"].values() if c["n"] >= 2],
            key=lambda c: (-c["n"], -(c["w"] / max(1, c["n"]))),
        )
        trios_clean = sorted(
            [c for c in t["trios_raw"].values() if c["n"] >= 2],
            key=lambda c: (-c["n"], -(c["w"] / max(1, c["n"]))),
        )

        final_teams[tid] = {
            "id": tid, "name": t["name"], "tag": t["tag"],
            "period": f"DreamLeague S30 ({t['games']}g)" if t["games"] else "DreamLeague S30 (0g)",
            "games": t["games"], "wins": t["wins"], "losses": t["losses"],
            "rad_g": t["rad_g"], "rad_w": t["rad_w"], "dire_g": t["dire_g"], "dire_w": t["dire_w"],
            "fp_g": t["fp_g"], "fp_w": t["fp_w"], "sp_g": t["sp_g"], "sp_w": t["sp_w"],
            "avg_dur": round(t["dur_sum"] / t["games"]) if t["games"] else 0,
            "roster": t["roster"],
            "heroes": heroes_clean,
            "duos": duos_clean,
            "trios": trios_clean,
            "pools": pools_clean,
            "matches": list(reversed(t["matches"])),
        }

    meta_heroes_list = []
    for hname, mh in meta_heroes.items():
        total = mh["picks"] + mh["bans"]
        if total == 0:
            continue
        meta_heroes_list.append({
            "h": hname, "total": total, "picks": mh["picks"], "bans": mh["bans"],
            "wins": mh["wins"], "losses": mh["picks"] - mh["wins"],
            "p1_picks": mh["p1_picks"], "p1_bans": mh["p1_bans"],
            "p2_picks": mh["p2_picks"], "p3_picks": mh["p3_picks"],
            "pos": dict(mh["pos"]),
        })
    meta_heroes_list.sort(key=lambda x: (-x["total"], -x["picks"], x["h"]))

    return {
        "meta": {
            "league_id": LEAGUE_ID,
            "league_name": "DreamLeague Season 30",
            "patch": "7.42a",
            "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "total_maps": valid_maps,
            "total_teams_active": active_teams,
            "total_teams_roster": len(final_teams),
        },
        "heroes": [{"h": h["h"], "attr": h["attr"]} for h in heroes_list],
        "tournament_meta": {
            "total_maps": valid_maps,
            "rad_wins": global_rad_w,
            "dire_wins": valid_maps - global_rad_w,
            "fp_wins": global_fp_w,
            "sp_wins": valid_maps - global_fp_w,
            "avg_dur": round(global_dur / valid_maps) if valid_maps else 0,
            "heroes": meta_heroes_list,
            "recent_matches": list(reversed(recent_matches))[:60],
        },
        "teams": final_teams,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--test-fixture", help="Optional path to raw matches JSON for offline testing (writes to --out instead of data/dl30.json)")
    parser.add_argument("--out", help="Optional output path when using --test-fixture")
    parser.add_argument("--max-new", type=int, default=45, help="Max new match details to fetch per run (keeps cron fast & under rate limit)")
    args = parser.parse_args()

    rosters = load_rosters()
    heroes_list, hero_by_id = load_heroes()

    if args.test_fixture:
        raw = json.load(open(args.test_fixture, "r", encoding="utf-8"))
        if isinstance(raw, list):
            raw_map = {str(m["match_id"]): m for m in raw}
        else:
            raw_map = raw
        compiled = compile_dl30(raw_map, rosters, heroes_list, hero_by_id)
        out_path = args.out or "/tmp/dl30_test_out.json"
        open(out_path, "w", encoding="utf-8").write(json.dumps(compiled, separators=(",", ":")))
        print(f"[TEST] Compiled {compiled['meta']['total_maps']} maps across {compiled['meta']['total_teams_active']} active teams -> {out_path}")
        return

    cache_path = os.path.join(DATA_DIR, "matches_cache.json")
    out_path = os.path.join(DATA_DIR, "dl30.json")

    cache = json.load(open(cache_path, "r", encoding="utf-8")) if os.path.exists(cache_path) else {}
    print(f"Loaded cache: {len(cache)} matches")

    # Fetch league matches list from OpenDota
    league_matches = fetch_json(f"https://api.opendota.com/api/leagues/{LEAGUE_ID}/matches")
    print(f"OpenDota league {LEAGUE_ID}: {len(league_matches)} matches listed")

    # Fetch details for new match IDs (oldest first so partial runs stay chronological)
    new_ids = [
        m["match_id"] for m in sorted(league_matches, key=lambda x: x.get("match_id", 0))
        if str(m["match_id"]) not in cache
    ]

    fetched = 0
    for mid in new_ids[:args.max_new]:
        try:
            detail = fetch_json(f"https://api.opendota.com/api/matches/{mid}")
            # Store compact subset of fields needed by compiler (keeps git repo lightweight!)
            compact = {
                "match_id": detail.get("match_id"),
                "start_time": detail.get("start_time"),
                "duration": detail.get("duration"),
                "radiant_win": detail.get("radiant_win"),
                "radiant_score": detail.get("radiant_score"),
                "dire_score": detail.get("dire_score"),
                "radiant_name": detail.get("radiant_name"),
                "dire_name": detail.get("dire_name"),
                "radiant_team": detail.get("radiant_team"),
                "dire_team": detail.get("dire_team"),
                "picks_bans": detail.get("picks_bans") or [],
                "players": [
                    {
                        "player_slot": p.get("player_slot"),
                        "account_id": p.get("account_id"),
                        "name": p.get("name"),
                        "personaname": p.get("personaname"),
                        "hero_id": p.get("hero_id"),
                        "kills": p.get("kills"),
                        "deaths": p.get("deaths"),
                        "assists": p.get("assists"),
                        "gold_per_min": p.get("gold_per_min"),
                        "net_worth": p.get("net_worth"),
                        "lane_role": p.get("lane_role"),
                    }
                    for p in (detail.get("players") or [])
                ],
            }
            if len(compact["picks_bans"]) >= 20 and len(compact["players"]) == 10:
                cache[str(mid)] = compact
                fetched += 1
                print(f"  + fetched match {mid}")
            time.sleep(0.35)
        except Exception as exc:
            print(f"  ! error fetching {mid}: {exc}", file=sys.stderr)

    # Save updated cache if changed or missing
    if fetched > 0 or not os.path.exists(cache_path):
        open(cache_path, "w", encoding="utf-8").write(json.dumps(cache, separators=(",", ":")))

    # Only overwrite dl30.json if new matches arrived OR file doesn't exist yet
    # (prevents noisy empty commits every 20 minutes when 0 new games finished!)
    if fetched > 0 or not os.path.exists(out_path):
        compiled = compile_dl30(cache, rosters, heroes_list, hero_by_id)
        open(out_path, "w", encoding="utf-8").write(json.dumps(compiled, separators=(",", ":")))
        print(f"Wrote {out_path}: {compiled['meta']['total_maps']} maps, {compiled['meta']['total_teams_active']} active teams (fetched {fetched} new)")
    else:
        print("No new matches; data/dl30.json unchanged.")


if __name__ == "__main__":
    main()
