#!/usr/bin/env python3
"""
Incremental DreamLeague Season 30 (OpenDota leagueid=20635) syncer.
Compiles 3 live data scopes sharing the exact same schema:
  - dl30.json     : Strictly DreamLeague Season 30 maps (leagueid=20635)
  - pre_dl30.json : Pre-DL30 Patch 7.42 maps (max 15 most recent maps per DL30 team)
  - all_742.json  : DreamLeague S30 + Pre-DL30 Patch 7.42 combined (no duplicates)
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
MAX_PRE_PER_TEAM = 15
MAX_P741_PER_TEAM = 10

PHASE_BY_ORDER = {
    1: 1, 2: 1, 3: 1, 4: 1, 5: 1, 6: 1, 7: 1, 8: 1, 9: 1,
    10: 2, 11: 2, 12: 2, 13: 2, 14: 2, 15: 2, 16: 2, 17: 2, 18: 2,
    19: 3, 20: 3, 21: 3, 22: 3, 23: 3, 24: 3,
}

# Known OpenDota team_ids for DreamLeague S30 teams (guarantees exact team attribution on Patch 7.41 & 7.42)
KNOWN_TEAM_IDS = {
    2163: "Team Liquid",
    9823272: "Team Yandex",
    10182357: "1w Team",
    9824702: "PARIVISION",
    9467224: "Aurora Gaming",
    9964962: "GamerLegion",
    2586976: "OG",
    8261500: "Xtreme Gaming",
    10282069: "CyberHero",
    15: "LGD Gaming",
    10331139: "DO KONCA",
    36: "Natus Vincere",
    9691969: "Team Nemesis",
    10331884: "Froglings",
    10291652: "LEGION",
    10020555: "PlayTime",
    10251974: "IC x Insanity",
    7119388: "Team Spirit",
    10149530: "HULIGANI",
    9640842: "Team Tidebound",
    9928636: "Team Lynx",
    5017210: "Team Resilience",
    2576071: "Yellow Submarine",
    10348482: "RISE",
    10292188: "RISE",  # Royal Bear (RISE 4-core on Patch 7.41)
}

TEAM_NAME_ALIASES = {
    "1win": "1w Team",
    "1w team": "1w Team",
    "inner circle x insanity": "IC x Insanity",
    "ic x insanity": "IC x Insanity",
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
    return json.load(open(os.path.join(DATA_DIR, "rosters.json"), "r", encoding="utf-8"))


def load_heroes():
    heroes = json.load(open(os.path.join(DATA_DIR, "heroes.json"), "r", encoding="utf-8"))
    return heroes, {h["id"]: h["h"] for h in heroes}


def resolve_team_identity(raw_name, raw_tid, team_players, rosters):
    """Map an OpenDota side to (canonical_name, tag, is_dl30_team)."""
    acc_map = rosters.get("account_positions", {})
    name_map = rosters.get("name_positions", {})
    teams_by_lower = {t["name"].lower(): t for t in rosters.get("teams", [])}

    # 1. Known OpenDota team_id match (prevents lowercase 'og' tid=9239282 colliding with OG tid=2586976)
    if raw_tid in KNOWN_TEAM_IDS:
        canon = KNOWN_TEAM_IDS[raw_tid]
        t = teams_by_lower[canon.lower()]
        return t["name"], t["tag"], True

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
        if score >= 4 and top_team.lower() in teams_by_lower:
            t = teams_by_lower[top_team.lower()]
            return t["name"], t["tag"], True

    # 3. Exact canonical name or alias (only if not a known impostor team_id like lowercase 'og' 9239282)
    clean_raw = (raw_name or "").strip()
    low = clean_raw.lower()
    if raw_tid != 9239282:
        mapped = TEAM_NAME_ALIASES.get(low)
        if mapped and mapped.lower() in teams_by_lower:
            t = teams_by_lower[mapped.lower()]
            return t["name"], t["tag"], True
        if low in teams_by_lower:
            t = teams_by_lower[low]
            return t["name"], t["tag"], True

    clean = clean_raw or "Opponent"
    return clean, make_tag(clean), False


def assign_positions(team_players, rosters):
    acc_map = rosters.get("account_positions", {})
    name_map = rosters.get("name_positions", {})

    assigned = {}
    used_pos = set()

    for idx, p in enumerate(team_players):
        aid = str(p.get("account_id") or "")
        if aid in acc_map:
            info = acc_map[aid]
            pos = info["pos"]
            if pos not in used_pos:
                assigned[idx] = (pos, info["name"])
                used_pos.add(pos)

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

    unassigned = [i for i in range(len(team_players)) if i not in assigned]
    rem_pos = sorted(p for p in (1, 2, 3, 4, 5) if p not in used_pos)
    if unassigned and rem_pos:
        unassigned.sort(key=lambda i: (team_players[i].get("gold_per_min") or 0, team_players[i].get("net_worth") or 0), reverse=True)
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


def compile_scope(dl30_matches, pre_matches, rosters, heroes_list, hero_by_id, scope_key, scope_desc, max_pre_per_team=MAX_PRE_PER_TEAM, patch_label="7.42a"):
    """
    Build a complete dataset for one of:
      - scope_key='dl30': only dl30_matches
      - scope_key='pre' : only pre_matches (strictly <= max_pre_per_team most recent per DL30 team)
      - scope_key='all' : all dl30_matches + <= max_pre_per_team most recent pre_matches per DL30 team
      - scope_key='p741': only Patch 7.41 pre_matches (strictly <= max_pre_per_team most recent per DL30 team)
    """
    teams_acc = {}
    preferred_order = []
    for t in rosters.get("teams", []):
        tid = slugify(t["name"])
        preferred_order.append(tid)
        teams_acc[tid] = {
            "id": tid, "name": t["name"], "tag": t["tag"],
            "games": 0, "wins": 0, "losses": 0,
            "rad_g": 0, "rad_w": 0, "dire_g": 0, "dire_w": 0,
            "fp_g": 0, "fp_w": 0, "sp_g": 0, "sp_w": 0,
            "dur_sum": 0,
            "roster": {str(p["pos"]): p["name"] for p in t["players"]},
            "heroes": defaultdict(lambda: {"pn": 0, "pw": 0, "pl": 0, "p1": 0, "p1_fp": 0, "p1_sp": 0, "p1_w": 0, "p1_l": 0, "p3": 0, "bn": 0, "ob": 0, "vn": 0, "vw": 0, "vl": 0, "pos": Counter()}),
            "pools_raw": {str(pos): defaultdict(lambda: {"n": 0, "w": 0, "l": 0, "k": 0, "d": 0, "a": 0, "gpm": 0}) for pos in range(1, 6)},
            "duos_raw": {},
            "trios_raw": {},
            "matches": [],
        }

    # Combine match pool with source tag ('dl30' vs 'pre' vs 'p741'), deduplicated by match_id
    combined = {}
    if scope_key in ("pre", "all", "p741"):
        src_name = "p741" if scope_key == "p741" else "pre"
        for mid, m in pre_matches.items():
            combined[str(mid)] = (src_name, m)
    if scope_key in ("dl30", "all"):
        for mid, m in dl30_matches.items():
            combined[str(mid)] = ("dl30", m)

    # First pass: validate & parse every match cleanly (newest first so per-team pre-cap picks most recent!)
    parsed = []
    for src_tag, m in sorted(combined.values(), key=lambda x: (x[1].get("start_time") or 0, x[1].get("match_id") or 0), reverse=True):
        pb = sorted(m.get("picks_bans") or [], key=lambda x: x.get("order", 0))
        players = m.get("players") or []
        if len(pb) < 20 or len(players) < 10 or m.get("radiant_win") is None or (m.get("duration") or 0) < 300:
            continue
        rad_raw = [p for p in players if (p.get("player_slot") or 0) < 128]
        dire_raw = [p for p in players if (p.get("player_slot") or 0) >= 128]
        if len(rad_raw) != 5 or len(dire_raw) != 5:
            continue

        rad_tid_raw = m.get("radiant_team_id") or (m.get("radiant_team") or {}).get("team_id")
        dire_tid_raw = m.get("dire_team_id") or (m.get("dire_team") or {}).get("team_id")
        rad_name_raw = (m.get("radiant_team") or {}).get("name") or m.get("radiant_name") or "Radiant"
        dire_name_raw = (m.get("dire_team") or {}).get("name") or m.get("dire_name") or "Dire"

        rad_name, rad_tag, rad_is_dl30 = resolve_team_identity(rad_name_raw, rad_tid_raw, rad_raw, rosters)
        dire_name, dire_tag, dire_is_dl30 = resolve_team_identity(dire_name_raw, dire_tid_raw, dire_raw, rosters)

        if not rad_is_dl30 and not dire_is_dl30:
            continue

        parsed.append({
            "src": src_tag, "m": m, "pb": pb,
            "rad_name": rad_name, "rad_tag": rad_tag, "rad_slug": slugify(rad_name), "rad_dl30": rad_is_dl30,
            "dire_name": dire_name, "dire_tag": dire_tag, "dire_slug": slugify(dire_name), "dire_dl30": dire_is_dl30,
            "rad_assigned": assign_positions(rad_raw, rosters),
            "dire_assigned": assign_positions(dire_raw, rosters),
        })

    # Determine per-team accepted pre-DL30 match_ids (newest max_pre_per_team per DL30 team!)
    pre_counts = Counter()
    team_accept_mids = defaultdict(set)
    active_meta_mids = set()

    for rec in parsed:
        mid = rec["m"]["match_id"]
        used_in_any_team = False
        for side_dl30, slug in ((rec["rad_dl30"], rec["rad_slug"]), (rec["dire_dl30"], rec["dire_slug"])):
            if not side_dl30 or slug not in teams_acc:
                continue
            if rec["src"] == "dl30":
                team_accept_mids[slug].add(mid)
                used_in_any_team = True
            elif pre_counts[slug] < max_pre_per_team:
                pre_counts[slug] += 1
                team_accept_mids[slug].add(mid)
                used_in_any_team = True
        if used_in_any_team:
            active_meta_mids.add(mid)

    # Second pass: accumulate stats chronologically (oldest -> newest)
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

    for rec in reversed(parsed):
        m = rec["m"]
        mid = m["match_id"]
        if mid not in active_meta_mids:
            continue

        pb = rec["pb"]
        rad_assigned = rec["rad_assigned"]
        dire_assigned = rec["dire_assigned"]
        rad_by_hid = {p["hero_id"]: p for p in rad_assigned}
        dire_by_hid = {p["hero_id"]: p for p in dire_assigned}

        rad_win = bool(m["radiant_win"])
        rad_fp = (pb[0].get("team", 0) == 0)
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
                if ph == 1: mh["p1_picks"] += 1
                elif ph == 2: mh["p2_picks"] += 1
                else: mh["p3_picks"] += 1
                pinfo = (rad_by_hid if is_rad_pick else dire_by_hid).get(hid)
                if pinfo and pinfo["pos"]:
                    mh["pos"][str(pinfo["pos"])] += 1
            else:
                mh["bans"] += 1
                if ph == 1: mh["p1_bans"] += 1

        side_specs = [
            (0, rec["rad_slug"], rec["dire_name"], rec["dire_tag"], "radiant", rad_fp, rad_win, rad_assigned, rad_by_hid, dire_by_hid, f"{rad_score}-{dire_score}"),
            (1, rec["dire_slug"], rec["rad_name"], rec["rad_tag"], "dire", not rad_fp, not rad_win, dire_assigned, dire_by_hid, rad_by_hid, f"{dire_score}-{rad_score}"),
        ]
        for side_num, slug, opp_name, opp_tag, map_side, is_fp, won, assigned, by_hid, opp_by_hid, score_txt in side_specs:
            if mid not in team_accept_mids.get(slug, set()):
                continue
            team = teams_acc[slug]
            team["games"] += 1
            if won: team["wins"] += 1
            else: team["losses"] += 1
            if map_side == "radiant":
                team["rad_g"] += 1
                if won: team["rad_w"] += 1
            else:
                team["dire_g"] += 1
                if won: team["dire_w"] += 1
            if is_fp:
                team["fp_g"] += 1
                if won: team["fp_w"] += 1
            else:
                team["sp_g"] += 1
                if won: team["sp_w"] += 1
            team["dur_sum"] += dur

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

                rec_pb = {"o": o, "p": ph, "t": "P" if is_pick else "B", "by": "team" if is_ours else "opp", "h": hname}
                if is_ours and is_pick:
                    hs["pn"] += 1
                    if won: hs["pw"] += 1
                    else: hs["pl"] += 1
                    if ph == 1:
                        hs["p1"] += 1
                        if o == 8: hs["p1_fp"] += 1
                        elif o == 9: hs["p1_sp"] += 1
                        if won: hs["p1_w"] += 1
                        else: hs["p1_l"] += 1
                    elif ph == 3: hs["p3"] += 1
                    pinfo = by_hid.get(hid)
                    if pinfo and pinfo["pos"]:
                        pos = pinfo["pos"]
                        hs["pos"][str(pos)] += 1
                        rec_pb["pos"] = pos
                        rec_pb["pl"] = pinfo["name"]
                        rec_pb["kda"] = f"{pinfo['k']}/{pinfo['d']}/{pinfo['a']}"
                        pr = team["pools_raw"][str(pos)][hname]
                        pr["n"] += 1
                        if won: pr["w"] += 1
                        else: pr["l"] += 1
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
                    hs["vn"] += 1
                    if not won: hs["vw"] += 1
                    else: hs["vl"] += 1
                    opinfo = opp_by_hid.get(hid)
                    if opinfo and opinfo["pos"]:
                        rec_pb["pos"] = opinfo["pos"]
                draft_compact.append(rec_pb)

            picked_items.sort(key=lambda it: (it["pos"], it["h"]))
            for i in range(len(picked_items)):
                for j in range(i + 1, len(picked_items)):
                    pair = [picked_items[i], picked_items[j]]
                    k = "|".join(f"{it['pos']}:{it['h']}" for it in pair)
                    if k not in team["duos_raw"]:
                        team["duos_raw"][k] = {"items": pair, "n": 0, "w": 0, "l": 0}
                    team["duos_raw"][k]["n"] += 1
                    if won: team["duos_raw"][k]["w"] += 1
                    else: team["duos_raw"][k]["l"] += 1
                    for k_idx in range(j + 1, len(picked_items)):
                        trio = [picked_items[i], picked_items[j], picked_items[k_idx]]
                        tk = "|".join(f"{it['pos']}:{it['h']}" for it in trio)
                        if tk not in team["trios_raw"]:
                            team["trios_raw"][tk] = {"items": trio, "n": 0, "w": 0, "l": 0}
                        team["trios_raw"][tk]["n"] += 1
                        if won: team["trios_raw"][tk]["w"] += 1
                        else: team["trios_raw"][tk]["l"] += 1

            team["matches"].append({
                "id": mid, "src": rec["src"], "date": date_str, "ts": start_ts,
                "opp": opp_name, "opp_tag": opp_tag,
                "side": map_side, "fp": is_fp, "win": won,
                "score": score_txt, "dur": dur,
                "draft": draft_compact,
            })

        pb_pick_order = {(x.get("team"), x.get("hero_id")): int(x.get("order", 0)) + 1 for x in pb if x.get("is_pick")}
        rad_picks_ord = sorted([
            {"h": hero_by_id.get(p["hero_id"], ""), "o": pb_pick_order.get((0, p["hero_id"]), 0), "pos": p["pos"]}
            for p in rad_assigned
        ], key=lambda z: (z["o"] or 99, z["pos"]))
        dire_picks_ord = sorted([
            {"h": hero_by_id.get(p["hero_id"], ""), "o": pb_pick_order.get((1, p["hero_id"]), 0), "pos": p["pos"]}
            for p in dire_assigned
        ], key=lambda z: (z["o"] or 99, z["pos"]))
        rad_bans_ord = [
            {"h": hero_by_id.get(x.get("hero_id"), ""), "o": int(x.get("order", 0)) + 1}
            for x in pb if not x.get("is_pick") and x.get("team") == 0 and hero_by_id.get(x.get("hero_id"))
        ]
        dire_bans_ord = [
            {"h": hero_by_id.get(x.get("hero_id"), ""), "o": int(x.get("order", 0)) + 1}
            for x in pb if not x.get("is_pick") and x.get("team") == 1 and hero_by_id.get(x.get("hero_id"))
        ]

        recent_matches.append({
            "id": mid, "src": rec["src"], "date": date_str, "ts": start_ts,
            "rad": rec["rad_name"], "rad_tag": rec["rad_tag"],
            "dire": rec["dire_name"], "dire_tag": rec["dire_tag"],
            "rad_win": rad_win, "fp_rad": rad_fp, "score": f"{rad_score}-{dire_score}", "dur": dur,
            "rad_picks": [p["h"] for p in rad_picks_ord],
            "dire_picks": [p["h"] for p in dire_picks_ord],
            "rad_picks_ord": rad_picks_ord,
            "dire_picks_ord": dire_picks_ord,
            "rad_bans": rad_bans_ord,
            "dire_bans": dire_bans_ord,
        })

    final_teams = {}
    active_teams = 0
    for tid in preferred_order:
        t = teams_acc[tid]
        if t["games"] > 0:
            active_teams += 1

        heroes_clean = {
            hname: {
                "pn": st["pn"], "pw": st["pw"], "pl": st["pl"],
                "p1": st["p1"], "p1_fp": st["p1_fp"], "p1_sp": st["p1_sp"],
                "p1_w": st["p1_w"], "p1_l": st["p1_l"], "p3": st["p3"],
                "bn": st["bn"], "ob": st["ob"],
                "vn": st["vn"], "vw": st["vw"], "vl": st["vl"],
                "pos": dict(st["pos"]),
            }
            for hname, st in t["heroes"].items()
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

        duos_clean = sorted([c for c in t["duos_raw"].values() if c["n"] >= 2], key=lambda c: (-c["n"], -(c["w"] / max(1, c["n"]))))
        trios_clean = sorted([c for c in t["trios_raw"].values() if c["n"] >= 2], key=lambda c: (-c["n"], -(c["w"] / max(1, c["n"]))))

        final_teams[tid] = {
            "id": tid, "name": t["name"], "tag": t["tag"],
            "period": f"{scope_desc} ({t['games']}g)",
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

    meta_heroes_list = [
        {
            "h": hname, "total": mh["picks"] + mh["bans"], "picks": mh["picks"], "bans": mh["bans"],
            "wins": mh["wins"], "losses": mh["picks"] - mh["wins"],
            "p1_picks": mh["p1_picks"], "p1_bans": mh["p1_bans"],
            "p2_picks": mh["p2_picks"], "p3_picks": mh["p3_picks"],
            "pos": dict(mh["pos"]),
        }
        for hname, mh in meta_heroes.items() if (mh["picks"] + mh["bans"]) > 0
    ]
    meta_heroes_list.sort(key=lambda x: (-x["total"], -x["picks"], x["h"]))

    return {
        "meta": {
            "league_id": LEAGUE_ID,
            "league_name": "DreamLeague Season 30",
            "patch": patch_label,
            "scope": scope_key,
            "scope_desc": scope_desc,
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


def fetch_text(url, retries=4):
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "dl30-draft-lab/1.0"})
            with urllib.request.urlopen(req, timeout=25) as resp:
                return resp.read().decode("utf-8", errors="ignore")
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < retries - 1:
                time.sleep(5.0 * (attempt + 1))
                continue
            raise
        except Exception:
            if attempt < retries - 1:
                time.sleep(2.5 * (attempt + 1))
                continue
            raise


def fetch_d2pt_stats(hero_by_id):
    """Fetch Patch 7.42a <8500 MMR (7000-8500, last 8d) overall + Pos 1-5 winrates from Dota2ProTracker."""
    pages = [
        ("all", "https://dota2protracker.com/meta"),
        ("1", "https://dota2protracker.com/meta?position=pos%201"),
        ("2", "https://dota2protracker.com/meta?position=pos%202"),
        ("3", "https://dota2protracker.com/meta?position=pos%203"),
        ("4", "https://dota2protracker.com/meta?position=pos%204"),
        ("5", "https://dota2protracker.com/meta?position=pos%205"),
    ]
    entry_re = re.compile(
        r'\{hero_id:(\d+),hero_name:"([^"]+)",npc:"[^"]+",position:"([^"]+)",mmr:(\d+),period:"([^"]+)"'
        r'.*?tier:"([^"]*)".*?matches:(\d+).*?wins:(\d+),win_rate:([0-9.]+)',
        re.S,
    )
    # Match each hero object individually without crossing into next hero_id
    chunk_re = re.compile(r'\{hero_id:\d+,hero_name:"[^"]+"[^\}]{0,700}?meta_score:')
    heroes_out = defaultdict(dict)
    mmr_seen = 7000
    period_seen = "8"

    for idx, (pkey, url) in enumerate(pages):
        if idx > 0:
            time.sleep(2.8)
        html = fetch_text(url)
        matched = 0
        for chunk in chunk_re.findall(html):
            m = entry_re.search(chunk)
            if not m:
                continue
            hid = int(m.group(1))
            hname = hero_by_id.get(hid) or m.group(2)
            mmr_seen = int(m.group(4))
            period_seen = m.group(5)
            tier = m.group(6)
            matches = int(m.group(7))
            wins = int(m.group(8))
            wr_raw = float(m.group(9))
            wr_pct = round(wr_raw * 100.0, 1) if wr_raw <= 1.0 else round(wr_raw, 1)
            if matches <= 0:
                continue
            # Keep the entry with the highest match count per (hero, pos)
            prev = heroes_out[hname].get(pkey)
            if not prev or matches > prev["m"]:
                heroes_out[hname][pkey] = {"wr": wr_pct, "m": matches, "w": wins, "tier": tier}
                matched += 1
        print(f"  D2PT {pkey:3s}: parsed {matched} heroes")

    if len(heroes_out) < 80:
        raise RuntimeError(f"D2PT parsed too few heroes ({len(heroes_out)})")

    return {
        "meta": {
            "source": "Dota2ProTracker",
            "mmr": f"{mmr_seen}-8500",
            "period": f"{period_seen}d",
            "patch": "7.42a",
            "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "hero_count": len(heroes_out),
        },
        "heroes": dict(sorted(heroes_out.items())),
    }


def should_refresh_d2pt(path, max_age_hours=3.0):
    if not os.path.exists(path):
        return True
    try:
        d = json.load(open(path, "r", encoding="utf-8"))
        iso = (d.get("meta") or {}).get("updated_at")
        if not iso:
            return True
        dt = datetime.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
        age_h = (datetime.datetime.now(datetime.timezone.utc) - dt).total_seconds() / 3600.0
        return age_h >= max_age_hours
    except Exception:
        return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--force-rebuild", action="store_true", help="Force rebuilding dl30.json, pre_dl30.json, p741.json, and all_742.json")
    parser.add_argument("--force-d2pt", action="store_true", help="Force refreshing d2pt.json from Dota2ProTracker")
    parser.add_argument("--max-new", type=int, default=45, help="Max new DL30 match details to fetch per run")
    args = parser.parse_args()

    rosters = load_rosters()
    heroes_list, hero_by_id = load_heroes()

    dl30_cache_path = os.path.join(DATA_DIR, "matches_cache.json")
    pre_cache_path = os.path.join(DATA_DIR, "pre_dl30_cache.json")
    p741_cache_path = os.path.join(DATA_DIR, "p741_cache.json")
    dl30_out = os.path.join(DATA_DIR, "dl30.json")
    pre_out = os.path.join(DATA_DIR, "pre_dl30.json")
    p741_out = os.path.join(DATA_DIR, "p741.json")
    all_out = os.path.join(DATA_DIR, "all_742.json")
    d2pt_out = os.path.join(DATA_DIR, "d2pt.json")

    dl30_cache = json.load(open(dl30_cache_path, "r", encoding="utf-8")) if os.path.exists(dl30_cache_path) else {}
    pre_cache = json.load(open(pre_cache_path, "r", encoding="utf-8")) if os.path.exists(pre_cache_path) else {}
    p741_cache = json.load(open(p741_cache_path, "r", encoding="utf-8")) if os.path.exists(p741_cache_path) else {}
    print(f"Caches loaded: DL30={len(dl30_cache)}, Pre-DL30 7.42={len(pre_cache)}, Patch 7.41={len(p741_cache)}")

    league_matches = fetch_json(f"https://api.opendota.com/api/leagues/{LEAGUE_ID}/matches")
    print(f"OpenDota league {LEAGUE_ID}: {len(league_matches)} matches listed")

    new_ids = [
        m["match_id"] for m in sorted(league_matches, key=lambda x: x.get("match_id", 0))
        if str(m["match_id"]) not in dl30_cache
    ]

    fetched = 0
    for mid in new_ids[:args.max_new]:
        try:
            detail = fetch_json(f"https://api.opendota.com/api/matches/{mid}")
            compact = {
                "match_id": detail.get("match_id"),
                "leagueid": detail.get("leagueid"),
                "patch": detail.get("patch"),
                "start_time": detail.get("start_time"),
                "duration": detail.get("duration"),
                "radiant_win": detail.get("radiant_win"),
                "radiant_score": detail.get("radiant_score"),
                "dire_score": detail.get("dire_score"),
                "radiant_team_id": detail.get("radiant_team_id"),
                "dire_team_id": detail.get("dire_team_id"),
                "radiant_name": detail.get("radiant_name"),
                "dire_name": detail.get("dire_name"),
                "radiant_team": {"team_id": (detail.get("radiant_team") or {}).get("team_id"), "name": (detail.get("radiant_team") or {}).get("name")},
                "dire_team": {"team_id": (detail.get("dire_team") or {}).get("team_id"), "name": (detail.get("dire_team") or {}).get("name")},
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
                dl30_cache[str(mid)] = compact
                fetched += 1
                print(f"  + fetched DL30 match {mid}")
            time.sleep(0.35)
        except Exception as exc:
            print(f"  ! error fetching {mid}: {exc}", file=sys.stderr)

    if fetched > 0 or not os.path.exists(dl30_cache_path):
        open(dl30_cache_path, "w", encoding="utf-8").write(json.dumps(dl30_cache, separators=(",", ":")))

    if args.force_rebuild or not os.path.exists(pre_out):
        pre_data = compile_scope({}, pre_cache, rosters, heroes_list, hero_by_id, "pre", "Pre-DL30 Patch 7.42 (max 15g/team)")
        open(pre_out, "w", encoding="utf-8").write(json.dumps(pre_data, separators=(",", ":")))
        print(f"Wrote {pre_out}: {pre_data['meta']['total_maps']} maps, {pre_data['meta']['total_teams_active']} active teams")

    if p741_cache and (args.force_rebuild or not os.path.exists(p741_out)):
        p741_data = compile_scope(
            {}, p741_cache, rosters, heroes_list, hero_by_id,
            "p741", "Patch 7.41 (max 10g/team)",
            max_pre_per_team=MAX_P741_PER_TEAM, patch_label="7.41",
        )
        open(p741_out, "w", encoding="utf-8").write(json.dumps(p741_data, separators=(",", ":")))
        print(f"Wrote {p741_out}: {p741_data['meta']['total_maps']} maps, {p741_data['meta']['total_teams_active']} active teams")

    if fetched > 0 or args.force_rebuild or not os.path.exists(dl30_out) or not os.path.exists(all_out):
        dl30_data = compile_scope(dl30_cache, {}, rosters, heroes_list, hero_by_id, "dl30", "DreamLeague S30 Only")
        all_data = compile_scope(dl30_cache, pre_cache, rosters, heroes_list, hero_by_id, "all", "DreamLeague S30 + Pre-DL30 7.42")
        open(dl30_out, "w", encoding="utf-8").write(json.dumps(dl30_data, separators=(",", ":")))
        open(all_out, "w", encoding="utf-8").write(json.dumps(all_data, separators=(",", ":")))
        print(f"Wrote dl30.json ({dl30_data['meta']['total_maps']}m) & all_742.json ({all_data['meta']['total_maps']}m)")
    else:
        print("No new DL30 matches; outputs unchanged.")

    if args.force_d2pt or should_refresh_d2pt(d2pt_out, max_age_hours=3.0):
        try:
            d2pt_data = fetch_d2pt_stats(hero_by_id)
            open(d2pt_out, "w", encoding="utf-8").write(json.dumps(d2pt_data, separators=(",", ":")))
            print(f"Wrote {d2pt_out}: {d2pt_data['meta']['hero_count']} heroes ({d2pt_data['meta']['mmr']}, {d2pt_data['meta']['period']})")
        except Exception as exc:
            print(f"  ! D2PT refresh skipped ({exc}); keeping existing d2pt.json if present", file=sys.stderr)


if __name__ == "__main__":
    main()
