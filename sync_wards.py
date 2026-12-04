#!/usr/bin/env python3
"""
Incremental DreamLeague Season 30 warding replay syncer built on gem-dota.

Reads DL30 matches from matches_cache.json, downloads missing Valve .dem.bz2 replays
(up to --max-new per run), parses them in a single pass for:
  - Observer & Sentry wards with Z-elevation, authoritative m_bNPCVisibleState visibility,
    strict QB/Tango tree-cut verification (<=600u, +-4s), Twin Gate / Rosh distances,
    kill-leading attribution (<=25s), instant-deward autopsy (<=45s), and vision blackouts (>=90s)
  - 2s quantized hero trajectories (alive + smoked flags)
  - Standing/fallen tower lifespans
  - 2s tracked connected-component lane creep waves (filtering m_bIsWaitingToSpawn & EF_NODRAW)

Outputs:
  - wards/<match_id>.json : Full per-match replay bundle (~350-450 KB, loaded on demand)
  - wards_index.json      : Compact tournament-wide warding index (all matches, wards, cues, hotspots)
"""

from __future__ import annotations

import argparse
import bisect
import bz2
import datetime
import json
import math
import os
import re
import shutil
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
WARDS_DIR = ROOT / "wards"
INDEX_PATH = ROOT / "wards_index.json"
CACHE_PATH = ROOT / "matches_cache.json"

# Calibrated Patch 7.42 map square viewport (gem.catalog.map)
MAP_XMIN, MAP_XMAX = 7487.0, 25809.0
MAP_YMIN, MAP_YMAX = 7693.0, 26015.0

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
    10292188: "RISE",
}

TEAM_NAME_ALIASES = {
    "1win": "1w Team",
    "1w team": "1w Team",
    "inner circle x insanity": "IC x Insanity",
    "ic x insanity": "IC x Insanity",
}

DEFAULT_LANDMARKS = {
    "top_gate": {"x": 13555.0, "y": 24846.0},
    "bot_gate": {"x": 19186.0, "y": 7935.0},
    "rosh_pits": [
        {"name": "top_rosh", "x": 13190.0, "y": 18779.0},
        {"name": "bot_rosh", "x": 19214.0, "y": 13644.0},
    ],
    "watchers": [],
}

# Prefer IPv4 where IPv6 routes to OpenDota hang
_ORIG_GETADDRINFO = socket.getaddrinfo


def _patch_ipv4() -> None:
    def _ipv4_getaddrinfo(*args, **kwargs):
        res = _ORIG_GETADDRINFO(*args, **kwargs)
        v4 = [r for r in res if r[0] == socket.AF_INET]
        return v4 or res

    socket.getaddrinfo = _ipv4_getaddrinfo


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", (name or "unknown").lower()).strip("_")
    return s or "unknown"


def make_tag(name: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", name or "")
    if not words:
        return "TBD"
    if len(words) == 1:
        return words[0][:4].upper()
    if words[0].lower() == "team" and len(words) >= 2:
        return words[1][:4].upper()
    return "".join(w[0] for w in words[:4]).upper()


def canonical_team_name(team_id: int | None, raw_name: str | None, fallback: str) -> str:
    if team_id and int(team_id) in KNOWN_TEAM_IDS:
        return KNOWN_TEAM_IDS[int(team_id)]
    nm = (raw_name or "").strip()
    if nm:
        alias = TEAM_NAME_ALIASES.get(nm.lower())
        if alias:
            return alias
        return nm
    return fallback


def fetch_json(url: str, retries: int = 3, timeout: int = 25) -> dict[str, Any]:
    _patch_ipv4()
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "dl30-draft-lab/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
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
    return {}


def classify_elevation(z: float | None) -> str:
    if z is None:
        return "unknown"
    if z < 16460:
        return "river"
    if z < 16580:
        return "low"
    if z < 16700:
        return "high"
    return "cliff"


def world_to_q1000(x: float, y: float) -> tuple[int, int]:
    nx = int(round(1000.0 * (x - MAP_XMIN) / (MAP_XMAX - MAP_XMIN)))
    ny = int(round(1000.0 * (1.0 - (y - MAP_YMIN) / (MAP_YMAX - MAP_YMIN))))
    return max(0, min(1000, nx)), max(0, min(1000, ny))


def cluster_waves_cc(
    creeps: list[tuple[int, float, float]], radius: float = 750.0
) -> list[tuple[frozenset[int], float, float, int]]:
    """Connected-component clustering of same-team alive creeps."""
    n = len(creeps)
    visited = [False] * n
    r2 = radius * radius
    waves: list[tuple[frozenset[int], float, float, int]] = []
    for i in range(n):
        if visited[i]:
            continue
        stack = [i]
        visited[i] = True
        comp: list[int] = []
        while stack:
            u = stack.pop()
            comp.append(u)
            _, ux, uy = creeps[u]
            for v in range(n):
                if visited[v]:
                    continue
                _, vx, vy = creeps[v]
                if (vx - ux) ** 2 + (vy - uy) ** 2 <= r2:
                    visited[v] = True
                    stack.append(v)
        eids = frozenset(creeps[k][0] for k in comp)
        mx = sum(creeps[k][1] for k in comp) / len(comp)
        my = sum(creeps[k][2] for k in comp) / len(comp)
        waves.append((eids, mx, my, len(comp)))
    return waves


class WaveTracker:
    """Assigns stable wave IDs across 2s frames by entity-ID overlap (fallback: proximity)."""

    def __init__(self, max_dist: float = 1100.0) -> None:
        self._next_id = 1
        self._max_dist = max_dist
        self._prev: list[tuple[int, frozenset[int], float, float]] = []

    def update(
        self, components: list[tuple[frozenset[int], float, float, int]]
    ) -> list[list[int]]:
        used_prev: set[int] = set()
        new_prev: list[tuple[int, frozenset[int], float, float]] = []
        out: list[list[int]] = []
        for eids, mx, my, cnt in components:
            best_i = -1
            best_score = (0, -1e9)
            for pi, (wid, peids, px, py) in enumerate(self._prev):
                if pi in used_prev:
                    continue
                overlap = len(eids & peids)
                dist = math.hypot(mx - px, my - py)
                if overlap > 0 or dist <= self._max_dist:
                    score = (overlap, -dist)
                    if score > best_score:
                        best_score = score
                        best_i = pi
            if best_i >= 0:
                used_prev.add(best_i)
                wid = self._prev[best_i][0]
            else:
                wid = self._next_id
                self._next_id += 1
            new_prev.append((wid, eids, mx, my))
            qx, qy = world_to_q1000(mx, my)
            out.append([wid, qx, qy, cnt])
        self._prev = new_prev
        return out


def encode_unit_deltas(frames: list[list[list[int]]]) -> list[list[Any]]:
    """Compress per-unit frames into sparse deltas: [frame_idx, [[uid,qx,qy]|-uid, ...]]."""
    sparse: list[list[Any]] = []
    prev_by_id: dict[int, tuple[int, int]] = {}
    for fi, fr in enumerate(frames):
        cur_by_id = {u[0]: (u[1], u[2]) for u in fr}
        ev: list[Any] = []
        for uid, (qx, qy) in cur_by_id.items():
            if prev_by_id.get(uid) != (qx, qy):
                ev.append([uid, qx, qy])
        for uid in prev_by_id:
            if uid not in cur_by_id:
                ev.append(-uid)
        if ev:
            sparse.append([fi, ev])
        prev_by_id = cur_by_id
    return sparse


def build_canonical_meta(match_id: int, cached: dict[str, Any], od: dict[str, Any]) -> dict[str, Any]:
    src = cached or od or {}
    r_tid = src.get("radiant_team_id") or od.get("radiant_team_id")
    d_tid = src.get("dire_team_id") or od.get("dire_team_id")
    r_raw = (src.get("radiant_team") or {}).get("name") or src.get("radiant_name") or (od.get("radiant_team") or {}).get("name") or od.get("radiant_name")
    d_raw = (src.get("dire_team") or {}).get("name") or src.get("dire_name") or (od.get("dire_team") or {}).get("name") or od.get("dire_name")
    r_name = canonical_team_name(r_tid, r_raw, "Radiant")
    d_name = canonical_team_name(d_tid, d_raw, "Dire")
    r_tag = (src.get("radiant_team") or {}).get("tag") or make_tag(r_name)
    d_tag = (src.get("dire_team") or {}).get("tag") or make_tag(d_name)
    return {
        "radiant_name": r_name,
        "dire_name": d_name,
        "radiant_slug": slugify(r_name),
        "dire_slug": slugify(d_name),
        "radiant_tag": r_tag,
        "dire_tag": d_tag,
        "radiant_team_id": r_tid,
        "dire_team_id": d_tid,
        "league_name": "DreamLeague Season 30",
        "start_time": src.get("start_time") or od.get("start_time"),
        "duration": src.get("duration") or od.get("duration"),
        "radiant_win": src.get("radiant_win") if src.get("radiant_win") is not None else od.get("radiant_win"),
        "radiant_score": src.get("radiant_score") if src.get("radiant_score") is not None else od.get("radiant_score"),
        "dire_score": src.get("dire_score") if src.get("dire_score") is not None else od.get("dire_score"),
    }


def parse_dem_single_pass(
    dem_path: Path,
    match_id: int,
    cached_match: dict[str, Any],
    od_match: dict[str, Any],
) -> dict[str, Any]:
    """Single-pass gem-dota parse extracting wards, trajectories, towers, and tracked lane creeps."""
    import gem
    from gem.analysis.regions import region_of
    from gem.analysis.vision import OBSERVER_VISION_RADIUS
    from gem.combat.log import CombatLogEntry
    from gem.extractors._snapshots import _pos
    from gem.extractors.objectives import ObjectivesExtractor
    from gem.extractors.players import PlayerExtractor
    from gem.extractors.smoke_vision import SmokeExtractor, VisionModifierExtractor
    from gem.extractors.visibility import VisibilityExtractor
    from gem.extractors.wards import WardsExtractor
    from gem.parser import ReplayParser
    from gem.results.models import VisibilityState
    from gem.schema.sendtable.models import FieldAccessPlan
    from gem.state.entities import Entity, EntityOp

    ward_classes = frozenset({"CDOTA_NPC_Observer_Ward", "CDOTA_NPC_Observer_Ward_TrueSight"})
    creep_classes = frozenset({"CDOTA_BaseNPC_Creep_Lane", "CDOTA_BaseNPC_Creep_Siege"})
    neutral_class = "CDOTA_BaseNPC_Creep_Neutral"
    tower_class = "CDOTA_BaseNPC_Tower"
    landmark_classes = frozenset(
        {
            "CDOTA_Unit_Twin_Gate",
            "CDOTA_NPC_Lantern",
            "CDOTA_RoshanSpawner",
            "CDOTA_Unit_Roshan",
        }
    )

    z_fields = FieldAccessPlan(("CBodyComponent.m_cellZ", "CBodyComponent.m_vecZ", "m_lifeState", "m_iTeamNum"))
    unit_fields = FieldAccessPlan(("m_lifeState", "m_iTeamNum", "m_bIsWaitingToSpawn", "m_fEffects"))

    t0 = time.time()
    p = ReplayParser(dem_path)
    post_game_ticks: list[int] = []
    p.on_game_end(lambda tick: post_game_ticks.append(tick))

    player_ext = PlayerExtractor()
    obj_ext = ObjectivesExtractor()
    ward_ext = WardsExtractor()
    vis_ext = VisibilityExtractor(player_ext)
    smoke_ext = SmokeExtractor(player_ext)
    vmod_ext = VisionModifierExtractor(player_ext)

    player_ext.attach(p)
    vis_ext.attach(p)
    obj_ext.attach(p)
    ward_ext.attach(p)
    smoke_ext.attach(p)
    vmod_ext.attach(p)

    # Combined lightweight entity hook: ward Z/serial + landmarks + towers + individual live lane & neutral creeps
    prev_ward_ls: dict[int, int] = {}
    ward_spawns: list[dict[str, Any]] = []
    landmarks: dict[tuple[str, int], dict[str, Any]] = {}
    live_creeps: dict[int, tuple[int, int, float, float]] = {}  # idx -> (uid, team, x, y)
    live_neutrals: dict[int, tuple[int, float, float]] = {}     # idx -> (uid, x, y)
    unit_uid_map: dict[tuple[int, int], int] = {}
    next_unit_uid = 1
    towers: dict[int, dict[str, Any]] = {}
    wave_step_s = 2
    next_wave_s = 0
    rad_unit_frames: list[list[list[int]]] = []
    dire_unit_frames: list[list[list[int]]] = []
    neutral_unit_frames: list[list[list[int]]] = []

    def get_unit_uid(idx: int, serial: int) -> int:
        nonlocal next_unit_uid
        key = (idx, serial)
        uid = unit_uid_map.get(key)
        if uid is None:
            uid = next_unit_uid
            next_unit_uid += 1
            unit_uid_map[key] = uid
        return uid

    def read_z(entity: Entity) -> float | None:
        fields = entity._resolve_fields(z_fields)
        cz = entity._get_uint32_resolved(fields[0])
        vz = entity._get_float32_resolved(fields[1])
        if cz is None or vz is None:
            return None
        return round(cz * 128.0 + vz, 1)

    def on_entity(ent: Entity, op: EntityOp) -> None:
        cls = ent.get_class_name()
        idx = ent.get_index()

        if cls in creep_classes:
            if op.has(EntityOp.DELETED | EntityOp.LEFT):
                live_creeps.pop(idx, None)
                return
            fields = ent._resolve_fields(unit_fields)
            ls = ent._get_int32_resolved(fields[0])
            waiting = bool(ent._get_bool_resolved(fields[2]))
            effects = ent._get_int32_resolved(fields[3]) or 0
            if (ls is not None and ls != 0) or waiting or (effects & 32):
                live_creeps.pop(idx, None)
                return
            team = ent._get_int32_resolved(fields[1]) or 0
            if team not in (2, 3):
                return
            pos = _pos(ent)
            if pos is not None:
                uid = get_unit_uid(idx, ent.get_serial())
                live_creeps[idx] = (uid, team, pos[0], pos[1])
            return

        if cls == neutral_class:
            if op.has(EntityOp.DELETED | EntityOp.LEFT):
                live_neutrals.pop(idx, None)
                return
            fields = ent._resolve_fields(unit_fields)
            ls = ent._get_int32_resolved(fields[0])
            team = ent._get_int32_resolved(fields[1]) or 0
            waiting = bool(ent._get_bool_resolved(fields[2]))
            effects = ent._get_int32_resolved(fields[3]) or 0
            if (ls is not None and ls != 0) or waiting or (effects & 32) or team != 4:
                live_neutrals.pop(idx, None)
                return
            pos = _pos(ent)
            if pos is not None:
                uid = get_unit_uid(idx, ent.get_serial())
                live_neutrals[idx] = (uid, pos[0], pos[1])
            return

        if cls == tower_class:
            fields = ent._resolve_fields(unit_fields)
            ls = ent._get_int32_resolved(fields[0])
            team = ent._get_int32_resolved(fields[1]) or 0
            if idx not in towers and not op.has(EntityOp.DELETED):
                pos = _pos(ent)
                if pos is not None and team in (2, 3):
                    qx, qy = world_to_q1000(pos[0], pos[1])
                    towers[idx] = {"team": team, "qx": qx, "qy": qy, "death_tick": None}
            if idx in towers and towers[idx]["death_tick"] is None:
                if op.has(EntityOp.DELETED) or (ls is not None and ls != 0):
                    towers[idx]["death_tick"] = p.tick
            return

        if cls in landmark_classes:
            if (cls, idx) not in landmarks and not op.has(EntityOp.DELETED):
                pos = _pos(ent)
                if pos is not None:
                    landmarks[(cls, idx)] = {
                        "class": cls,
                        "entity_index": idx,
                        "team": ent.get_int32("m_iTeamNum"),
                        "x": round(pos[0], 1),
                        "y": round(pos[1], 1),
                        "z": read_z(ent),
                    }
            return

        if cls in ward_classes:
            if op.has(EntityOp.DELETED):
                prev_ward_ls.pop(idx, None)
                return
            fields = ent._resolve_fields(z_fields)
            ls = ent._get_int32_resolved(fields[2])
            if ls is None:
                ls = 0 if op.has(EntityOp.CREATED) else 2
            prev = prev_ward_ls.get(idx, 2)
            prev_ward_ls[idx] = ls
            if ls == 0 and prev != 0:
                pos = _pos(ent)
                z = read_z(ent)
                team = ent._get_int32_resolved(fields[3]) or 0
                wtype = "sentry" if "TrueSight" in cls else "observer"
                ward_spawns.append(
                    {
                        "tick": p.tick,
                        "ward_type": wtype,
                        "team": team,
                        "x": pos[0] if pos else None,
                        "y": pos[1] if pos else None,
                        "z": z,
                        "entity_index": idx,
                        "entity_serial": ent.get_serial(),
                    }
                )

    def on_tick(_net_tick: int) -> None:
        nonlocal next_wave_s
        if post_game_ticks:
            return
        rt = p.tick
        if p.game_start_tick is None or rt < p.game_start_tick:
            return
        clock = p.game_clock
        gs = clock.game_seconds_at(rt) if clock is not None else (rt - p.game_start_tick) / 30.0
        if gs is None or gs < next_wave_s:
            return
        while next_wave_s <= gs:
            r_fr: list[list[int]] = []
            d_fr: list[list[int]] = []
            for uid, tm, x, y in live_creeps.values():
                qx, qy = world_to_q1000(x, y)
                if tm == 2:
                    r_fr.append([uid, qx, qy])
                else:
                    d_fr.append([uid, qx, qy])
            n_fr: list[list[int]] = []
            for uid, x, y in live_neutrals.values():
                qx, qy = world_to_q1000(x, y)
                n_fr.append([uid, qx, qy])
            rad_unit_frames.append(r_fr)
            dire_unit_frames.append(d_fr)
            neutral_unit_frames.append(n_fr)
            next_wave_s += wave_step_s

    p._on_entity_filtered(
        on_entity,
        class_names=ward_classes | creep_classes | {neutral_class, tower_class} | landmark_classes,
    )
    p.on_tick_start(on_tick)

    combat_entries: list[CombatLogEntry] = []
    p.on_combat_log_entry(combat_entries.append)

    p.parse()
    wards_raw = ward_ext.finalize()
    smoke_events = smoke_ext.finalize()
    _ = vmod_ext.finalize()
    parse_s = round(time.time() - t0, 1)

    clock = p.game_clock
    meta = build_canonical_meta(match_id, cached_match, od_match)

    def tick_to_s(tick: int | None) -> float | None:
        if tick is None:
            return None
        if clock is not None:
            val = clock.game_seconds_at(tick)
            if val is not None:
                return round(float(val), 1)
        if p.game_start_tick is not None:
            return round((tick - p.game_start_tick) / 30.0, 1)
        return round(tick / 30.0, 1)

    def fmt_s(sec: float | None) -> str:
        if sec is None:
            return "—"
        sign = "-" if sec < 0 else ""
        s = abs(int(round(sec)))
        return f"{sign}{s // 60}:{s % 60:02d}"

    end_tick = post_game_ticks[0] if post_game_ticks else p.tick
    if not meta.get("duration"):
        meta["duration"] = int(round(tick_to_s(end_tick) or 2400))

    # Players + 1s position logs + hp maps
    players_out: list[dict[str, Any]] = []
    player_by_id: dict[int, dict[str, Any]] = {}
    player_by_npc: dict[str, dict[str, Any]] = {}
    player_pos_logs: dict[int, list[tuple[int, float, float]]] = {}
    player_pos_ticks: dict[int, list[int]] = {}
    player_hp_logs: dict[int, dict[int, int]] = {}

    od_players_by_pid: dict[int, dict[str, Any]] = {}
    for odp in (cached_match.get("players") or od_match.get("players") or []):
        ps = odp.get("player_slot", -1)
        if ps >= 0:
            pid = ps if ps < 128 else (ps - 128 + 5)
            od_players_by_pid[pid] = odp

    for pid in range(10):
        snaps = [s for s in player_ext.snapshots if s.player_id == pid]
        if not snaps:
            continue
        last = snaps[-1]
        hero_npc = last.npc_name or ""
        odp = od_players_by_pid.get(pid, {})
        name = odp.get("name") or odp.get("personaname") or f"P{pid}"
        pos_log: list[tuple[int, float, float]] = []
        hp_map: dict[int, int] = {}
        for s in snaps:
            if s.x is not None and s.y is not None:
                pos_log.append((s.tick, float(s.x), float(s.y)))
            hp_map[s.tick] = s.hp
        player_pos_logs[pid] = pos_log
        player_pos_ticks[pid] = [pt[0] for pt in pos_log]
        player_hp_logs[pid] = hp_map
        rec = {
            "player_id": pid,
            "player_name": name,
            "team": last.team,
            "hero_npc": hero_npc,
            "hero": gem.constants.hero_display(hero_npc) if hero_npc else "",
            "hero_short": hero_npc.replace("npc_dota_hero_", ""),
        }
        players_out.append(rec)
        player_by_id[pid] = rec
        if hero_npc:
            player_by_npc[hero_npc] = rec

    def hero_pos_at_tick(pid: int, tick: int) -> tuple[float, float] | None:
        ticks = player_pos_ticks.get(pid)
        log = player_pos_logs.get(pid)
        if not ticks or not log:
            return None
        i = bisect.bisect_left(ticks, tick)
        if i == 0:
            return log[0][1], log[0][2]
        if i >= len(ticks):
            return log[-1][1], log[-1][2]
        t0_, x0, y0 = log[i - 1]
        t1_, x1, y1 = log[i]
        if t1_ == t0_:
            return x0, y0
        alpha = (tick - t0_) / (t1_ - t0_)
        return x0 + (x1 - x0) * alpha, y0 + (y1 - y0) * alpha

    # Hero visibility index
    hero_vis_by_pid: dict[int, tuple[list[int], list[Any]]] = {}
    tmp_hv: dict[int, list[Any]] = defaultdict(list)
    for ev in vis_ext.events:
        tmp_hv[ev.player_id].append(ev)
    for pid, rows in tmp_hv.items():
        rows.sort(key=lambda e: e.tick)
        hero_vis_by_pid[pid] = ([e.tick for e in rows], rows)

    def get_hero_vis(pid: int, observing_team: int, tick: int) -> str:
        pair = hero_vis_by_pid.get(pid)
        if not pair:
            return "unknown"
        ticks, rows = pair
        i = bisect.bisect_right(ticks, tick)
        if i == 0:
            return "unknown"
        ev = rows[i - 1]
        st = ev.radiant_state if observing_team == 2 else ev.dire_state
        return VisibilityState(st).value

    ward_ent_vis: dict[tuple[int, int], list[Any]] = defaultdict(list)
    for ev in vis_ext.entity_events:
        if ev.class_name in ward_classes:
            ward_ent_vis[(ev.entity_index, ev.entity_serial)].append(ev)

    smoke_intervals_by_hero: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
    for sm in smoke_events:
        for part in sm.participants:
            rem = part.removed_tick or (part.applied_tick + 45 * 30)
            smoke_intervals_by_hero[part.hero_name].append((sm.team, part.applied_tick, rem))

    def is_hero_smoked(hero_npc: str, tick: int) -> bool:
        return any(a_t <= tick <= r_t for _, a_t, r_t in smoke_intervals_by_hero.get(hero_npc, []))

    # Combat log: tree-cut items & hero deaths
    tree_cuts_by_hero: dict[str, list[CombatLogEntry]] = defaultdict(list)
    hero_deaths: list[dict[str, Any]] = []
    for e in combat_entries:
        if e.log_type == "ITEM" and e.inflictor_name in (
            "item_quelling_blade",
            "item_tango",
            "item_tango_single",
            "item_bfury",
        ):
            tree_cuts_by_hero[e.attacker_name].append(e)
        elif (
            e.log_type == "DEATH"
            and e.target_is_hero
            and not e.target_is_illusion
            and not e.will_reincarnate
        ):
            vrec = player_by_npc.get(e.target_name)
            if vrec:
                ds = tick_to_s(e.tick)
                vpos = hero_pos_at_tick(vrec["player_id"], e.tick)
                k_npc = e.damage_source_name or e.attacker_name
                k_disp = (
                    gem.constants.hero_display(k_npc)
                    if k_npc.startswith("npc_dota_hero_")
                    else k_npc
                )
                hero_deaths.append(
                    {
                        "tick": e.tick,
                        "time_s": ds,
                        "time_str": fmt_s(ds),
                        "victim_pid": vrec["player_id"],
                        "victim": vrec["hero"],
                        "victim_player": vrec["player_name"],
                        "victim_team": vrec["team"],
                        "killer": k_disp,
                        "x": round(vpos[0], 1) if vpos else None,
                        "y": round(vpos[1], 1) if vpos else None,
                    }
                )

    landmarks_list = list(landmarks.values())
    twin_gates = [lm for lm in landmarks_list if lm["class"] == "CDOTA_Unit_Twin_Gate"]
    top_gate = max(twin_gates, key=lambda g: g["y"]) if twin_gates else DEFAULT_LANDMARKS["top_gate"]
    bot_gate = min(twin_gates, key=lambda g: g["y"]) if twin_gates else DEFAULT_LANDMARKS["bot_gate"]
    watchers = [lm for lm in landmarks_list if lm["class"] == "CDOTA_NPC_Lantern"]
    rosh_pits = DEFAULT_LANDMARKS["rosh_pits"]

    used_spawns: set[int] = set()

    def match_spawn_meta(w) -> dict[str, Any] | None:
        for i, sp in enumerate(ward_spawns):
            if i in used_spawns:
                continue
            if sp["tick"] == w.tick and sp["ward_type"] == w.ward_type and sp["team"] == w.team:
                if w.x is None or sp["x"] is None or math.hypot(w.x - sp["x"], w.y - sp["y"]) < 2.0:
                    used_spawns.add(i)
                    return sp
        return None

    rad_f = (8928.0, 9446.0)
    dire_f = (23536.0, 22976.0)
    diag_dx = dire_f[0] - rad_f[0]
    diag_dy = dire_f[1] - rad_f[1]
    diag_len2 = diag_dx * diag_dx + diag_dy * diag_dy

    def depth_for_team(team: int, x: float, y: float) -> float:
        t = ((x - rad_f[0]) * diag_dx + (y - rad_f[1]) * diag_dy) / diag_len2
        return round(t if team == 2 else (1.0 - t), 3)

    wards_out: list[dict[str, Any]] = []
    for idx, w in enumerate(wards_raw):
        sp = match_spawn_meta(w)
        z = sp["z"] if sp else None
        ent_idx = sp["entity_index"] if sp else None
        ent_ser = sp["entity_serial"] if sp else None

        placed_s = tick_to_s(w.tick)
        w_end_tick = w.killed_tick or w.expires_tick or end_tick
        end_s = tick_to_s(w_end_tick)
        life_s = round(end_s - placed_s, 1) if (placed_s is not None and end_s is not None) else None
        max_life = 360.0 if w.ward_type == "observer" else 420.0
        outcome = "killed" if w.killed_tick is not None else ("expired" if w.expires_tick is not None else "alive_end")
        enemy_team = 3 if w.team == 2 else 2

        reg = region_of(w.x, w.y) if (w.x is not None and w.y is not None) else "unknown"
        if reg == "radiant_half":
            map_side = "own_half" if w.team == 2 else "enemy_half"
        elif reg == "dire_half":
            map_side = "own_half" if w.team == 3 else "enemy_half"
        else:
            map_side = reg

        dist_top_gate = round(math.hypot(w.x - top_gate["x"], w.y - top_gate["y"])) if w.x is not None else None
        dist_bot_gate = round(math.hypot(w.x - bot_gate["x"], w.y - bot_gate["y"])) if w.x is not None else None
        near_gate = None
        if dist_top_gate is not None and dist_top_gate <= 2400:
            near_gate = "top_gate"
        elif dist_bot_gate is not None and dist_bot_gate <= 2400:
            near_gate = "bottom_gate"

        near_rosh = None
        if w.x is not None:
            for rp in rosh_pits:
                if math.hypot(w.x - rp["x"], w.y - rp["y"]) <= 2200:
                    near_rosh = rp["name"]
                    break

        depth = depth_for_team(w.team, w.x, w.y) if w.x is not None else None
        smoked = is_hero_smoked(w.placer, w.tick)
        placer_vis = get_hero_vis(w.player_id, enemy_team, w.tick) if w.player_id >= 0 else "unknown"

        # Strict QB / Tango tree-cut check: +-4s AND <=600u
        tree_cut = None
        if w.x is not None and w.y is not None and w.player_id >= 0:
            best_cut = None
            best_abs_dt = 999.0
            for e in tree_cuts_by_hero.get(w.placer, []):
                dt_ticks = e.tick - w.tick
                if abs(dt_ticks) > 4 * 30:
                    continue
                hpos = hero_pos_at_tick(w.player_id, e.tick)
                if hpos is None:
                    continue
                dist_u = math.hypot(hpos[0] - w.x, hpos[1] - w.y)
                if dist_u <= 600.0 and abs(dt_ticks) < best_abs_dt:
                    best_abs_dt = abs(dt_ticks)
                    best_cut = {
                        "item": e.inflictor_name.replace("item_", ""),
                        "dt_s": round(dt_ticks / 30.0, 1),
                        "dist_u": round(dist_u),
                        "visible_to_enemy": e.visible_to(enemy_team),
                    }
            tree_cut = best_cut

        first_revealed_tick = None
        if ent_idx is not None and ent_ser is not None:
            for ev in ward_ent_vis.get((ent_idx, ent_ser), []):
                if ev.tick < w.tick or ev.tick > w_end_tick:
                    continue
                st = ev.radiant_state if enemy_team == 2 else ev.dire_state
                if st == VisibilityState.VISIBLE:
                    first_revealed_tick = ev.tick
                    break
        first_revealed_s = tick_to_s(first_revealed_tick)
        reveal_to_kill_s = (
            round(end_s - first_revealed_s, 1)
            if (outcome == "killed" and first_revealed_s is not None and end_s is not None)
            else None
        )

        spotted_heroes: list[str] = []
        spotted_s = 0
        hidden_s = 0
        smoked_s = 0
        spot_pings: list[list[Any]] = []
        led_kills: list[dict[str, Any]] = []

        if w.ward_type == "observer" and w.x is not None and w.y is not None:
            seen_set: set[str] = set()
            vis_seconds_by_enemy: dict[int, list[float]] = defaultdict(list)

            for pid, prec in player_by_id.items():
                if prec["team"] != enemy_team:
                    continue
                hp_map = player_hp_logs.get(pid, {})
                last_ping_s = -9999.0
                for ptick, px, py in player_pos_logs.get(pid, []):
                    if ptick < w.tick:
                        continue
                    if ptick >= w_end_tick:
                        break
                    if hp_map.get(ptick, 1) <= 0:
                        continue
                    if (px - w.x) ** 2 + (py - w.y) ** 2 <= OBSERVER_VISION_RADIUS ** 2:
                        if is_hero_smoked(prec["hero_npc"], ptick):
                            smoked_s += 1
                        else:
                            v = get_hero_vis(pid, w.team, ptick)
                            if v == "visible":
                                spotted_s += 1
                                seen_set.add(prec["hero"])
                                ps = tick_to_s(ptick)
                                if ps is not None:
                                    vis_seconds_by_enemy[pid].append(ps)
                                    if ps - last_ping_s >= 15.0:
                                        spot_pings.append([round(ps, 1), pid])
                                        last_ping_s = ps
                            elif v == "hidden":
                                hidden_s += 1
            spotted_heroes = sorted(seen_set)

            for kd in hero_deaths:
                if kd["victim_team"] != enemy_team or kd["time_s"] is None:
                    continue
                v_secs = vis_seconds_by_enemy.get(kd["victim_pid"])
                if not v_secs:
                    continue
                i = bisect.bisect_right(v_secs, kd["time_s"])
                if i > 0:
                    last_seen = v_secs[i - 1]
                    gap = round(kd["time_s"] - last_seen, 1)
                    if 0.0 <= gap <= 25.0:
                        led_kills.append(
                            {
                                "victim": kd["victim"],
                                "victim_player": kd["victim_player"],
                                "killer": kd["killer"],
                                "kill_s": kd["time_s"],
                                "kill_str": kd["time_str"],
                                "spot_to_kill_s": gap,
                            }
                        )

        pinfo = player_by_id.get(w.player_id, {})
        team_name = meta["radiant_name"] if w.team == 2 else meta["dire_name"]
        killer_display = (
            gem.constants.hero_display(w.killer)
            if w.killer and w.killer.startswith("npc_dota_hero_")
            else w.killer
        )

        wards_out.append(
            {
                "idx": idx,
                "type": w.ward_type,
                "team": w.team,
                "team_name": team_name,
                "player_id": w.player_id,
                "player_name": pinfo.get("player_name", ""),
                "placer_npc": w.placer,
                "placer": gem.constants.hero_display(w.placer) if w.placer else "",
                "placed_tick": w.tick,
                "placed_s": placed_s,
                "placed_str": fmt_s(placed_s),
                "end_tick": w_end_tick,
                "end_s": end_s,
                "end_str": fmt_s(end_s),
                "life_s": life_s,
                "survival_pct": round(100.0 * life_s / max_life, 1) if life_s is not None else None,
                "outcome": outcome,
                "killer_npc": w.killer,
                "killer": killer_display,
                "x": round(w.x, 1) if w.x is not None else None,
                "y": round(w.y, 1) if w.y is not None else None,
                "z": z,
                "elevation": classify_elevation(z),
                "region": reg,
                "map_side": map_side,
                "depth": depth,
                "near_gate": near_gate,
                "near_rosh": near_rosh,
                "smoked": smoked,
                "placer_visible": placer_vis,
                "tree_cut": tree_cut,
                "revealed_to_enemy": first_revealed_tick is not None,
                "first_revealed_s": first_revealed_s,
                "reveal_to_kill_s": reveal_to_kill_s,
                "spotted_heroes": spotted_heroes,
                "spotted_count": len(spotted_heroes),
                "spotted_s": spotted_s,
                "hidden_in_circle_s": hidden_s,
                "smoked_in_circle_s": smoked_s,
                "spot_pings": spot_pings,
                "led_kills": led_kills,
                "deward_sentry_idx": None,
                "dewarded_obs_indices": [],
                "deward_reasons": [],
            }
        )

    # Sentry-to-obs deward pairing + Instant-Deward Autopsy (<=45s)
    for w in wards_out:
        if w["type"] == "observer" and w["outcome"] == "killed" and w["x"] is not None:
            kill_t = w["end_tick"]
            best_sen = None
            best_d = 1050.0
            for s in wards_out:
                if s["type"] != "sentry" or s["team"] == w["team"] or s["x"] is None:
                    continue
                if s["placed_tick"] <= kill_t <= s["end_tick"]:
                    d = math.hypot(s["x"] - w["x"], s["y"] - w["y"])
                    if d <= best_d:
                        best_d = d
                        best_sen = s
            if best_sen is not None:
                w["deward_sentry_idx"] = best_sen["idx"]
                best_sen["dewarded_obs_indices"].append(w["idx"])
            if (w["life_s"] or 999) <= 45.0:
                reasons = []
                if w["placer_visible"] == "visible":
                    reasons.append("Placer seen placing")
                if best_sen is not None and best_sen["placed_tick"] < w["placed_tick"]:
                    reasons.append("Pre-sentried Twin Gate" if w["near_gate"] else "Walked into existing enemy sentry")
                elif best_sen is not None:
                    reasons.append("Fast counter-sentry")
                if w["elevation"] == "cliff":
                    reasons.append("Predictable ward cliff")
                if not reasons:
                    reasons.append("Instant deward (True Sight / Gem / Zeus)")
                w["deward_reasons"] = reasons

    # Vision Blackout windows (every 15s from 6:00 onward: 0 deep obs vs >=2 opponent deep obs for >=90s)
    dur_s = int(meta.get("duration") or tick_to_s(end_tick) or 2400)
    blackouts: list[dict[str, Any]] = []
    for disadvantaged_team in (2, 3):
        opp_team = 3 if disadvantaged_team == 2 else 2
        cur_start = None
        for t_s in range(360, dur_s, 15):
            own_deep = sum(
                1
                for w in wards_out
                if w["team"] == disadvantaged_team
                and w["type"] == "observer"
                and w["map_side"] == "enemy_half"
                and (w["depth"] or 0) >= 0.56
                and (w["placed_s"] or 0) <= t_s < (w["end_s"] or 0)
            )
            opp_deep = sum(
                1
                for w in wards_out
                if w["team"] == opp_team
                and w["type"] == "observer"
                and w["map_side"] == "enemy_half"
                and (w["depth"] or 0) >= 0.56
                and (w["placed_s"] or 0) <= t_s < (w["end_s"] or 0)
            )
            if own_deep == 0 and opp_deep >= 2:
                if cur_start is None:
                    cur_start = t_s
            else:
                if cur_start is not None and (t_s - cur_start) >= 90:
                    blackouts.append(
                        {
                            "team": disadvantaged_team,
                            "team_name": meta["radiant_name"] if disadvantaged_team == 2 else meta["dire_name"],
                            "start_s": cur_start,
                            "end_s": t_s,
                            "start_str": fmt_s(cur_start),
                            "end_str": fmt_s(t_s),
                            "duration_s": t_s - cur_start,
                        }
                    )
                cur_start = None
        if cur_start is not None and (dur_s - cur_start) >= 90:
            blackouts.append(
                {
                    "team": disadvantaged_team,
                    "team_name": meta["radiant_name"] if disadvantaged_team == 2 else meta["dire_name"],
                    "start_s": cur_start,
                    "end_s": dur_s,
                    "start_str": fmt_s(cur_start),
                    "end_str": fmt_s(dur_s),
                    "duration_s": dur_s - cur_start,
                }
            )

    # Compact 2s hero trajectories
    traj_start_s = -90
    traj_step_s = 2
    traj_count = max(1, (dur_s - traj_start_s) // traj_step_s + 1)
    trajectories: dict[str, list[int]] = {}
    for pid, prec in player_by_id.items():
        hp_map = player_hp_logs.get(pid, {})
        samples: list[tuple[float, int, float, float, int]] = []
        for ptick, px, py in player_pos_logs.get(pid, []):
            gs = tick_to_s(ptick)
            if gs is not None:
                samples.append((gs, ptick, px, py, hp_map.get(ptick, 1)))
        samples.sort(key=lambda r: r[0])
        s_times = [r[0] for r in samples]
        flat: list[int] = []
        for k in range(traj_count):
            t_s = traj_start_s + k * traj_step_s
            if not samples:
                flat.extend([500, 500, 0])
                continue
            i = bisect.bisect_left(s_times, t_s)
            if i == 0:
                gs, pt, x, y, hp = samples[0]
            elif i >= len(samples):
                gs, pt, x, y, hp = samples[-1]
            else:
                gs0, pt0, x0, y0, hp0 = samples[i - 1]
                gs1, pt1, x1, y1, hp1 = samples[i]
                if 0 < gs1 - gs0 <= 10:
                    a = (t_s - gs0) / (gs1 - gs0)
                    x, y = x0 + (x1 - x0) * a, y0 + (y1 - y0) * a
                    pt = int(pt0 + (pt1 - pt0) * a)
                    hp = hp0 if a < 0.5 else hp1
                else:
                    gs, pt, x, y, hp = samples[i - 1]
            qx, qy = world_to_q1000(x, y)
            flags = (1 if hp > 0 else 0) | (2 if is_hero_smoked(prec["hero_npc"], pt) else 0)
            flat.extend([qx, qy, flags])
        trajectories[str(pid)] = flat

    towers_out = [
        {"team": t["team"], "qx": t["qx"], "qy": t["qy"], "death_s": tick_to_s(t["death_tick"])}
        for t in towers.values()
    ]

    lane_r_deltas = encode_unit_deltas(rad_unit_frames)
    lane_d_deltas = encode_unit_deltas(dire_unit_frames)
    neutral_deltas = encode_unit_deltas(neutral_unit_frames)

    return {
        "match_id": match_id,
        "parse_seconds": parse_s,
        "meta": meta,
        "players": players_out,
        "wards": wards_out,
        "kills": hero_deaths,
        "blackouts": blackouts,
        "landmarks": {
            "top_gate": {"x": top_gate["x"], "y": top_gate["y"]},
            "bot_gate": {"x": bot_gate["x"], "y": bot_gate["y"]},
            "rosh_pits": rosh_pits,
            "watchers": [{"x": wt["x"], "y": wt["y"]} for wt in watchers],
        },
        "traj_meta": {"start_s": traj_start_s, "step_s": traj_step_s, "count": traj_count},
        "trajectories": trajectories,
        "lane_waves_meta": {"start_s": 0, "step_s": wave_step_s, "count": len(rad_unit_frames), "format": "unit_delta"},
        "lane_waves": {"r": lane_r_deltas, "d": lane_d_deltas},
        "neutral_waves_meta": {"start_s": 0, "step_s": wave_step_s, "count": len(neutral_unit_frames), "format": "unit_delta"},
        "neutral_waves": neutral_deltas,
        "towers": towers_out,
    }


def download_and_parse_match(args: tuple[int, dict[str, Any], bool]) -> tuple[int, str]:
    """Worker: fetch replay_url from OpenDota, download .dem.bz2, decompress, parse, save JSON."""
    match_id, cached_match, force = args
    _patch_ipv4()
    out_path = WARDS_DIR / f"{match_id}.json"
    if out_path.exists() and not force:
        return match_id, "already parsed"

    try:
        od = fetch_json(f"https://api.opendota.com/api/matches/{match_id}", retries=3, timeout=20)
    except Exception as e:
        return match_id, f"SKIP opendota fetch failed: {e}"

    replay_url = od.get("replay_url")
    if not replay_url:
        cluster = od.get("cluster")
        salt = od.get("replay_salt")
        if cluster and salt:
            replay_url = f"http://replay{cluster}.valve.net/570/{match_id}_{salt}.dem.bz2"
    if not replay_url:
        return match_id, "SKIP replay_url not ready on OpenDota yet"

    tmpdir = Path(tempfile.mkdtemp(prefix=f"dl30_ward_{match_id}_"))
    try:
        bz2_path = tmpdir / f"{match_id}.dem.bz2"
        dem_path = tmpdir / f"{match_id}.dem"
        t_dl = time.time()
        req = urllib.request.Request(replay_url, headers={"User-Agent": "dl30-draft-lab/1.0"})
        with urllib.request.urlopen(req, timeout=90) as resp, open(bz2_path, "wb") as f:
            shutil.copyfileobj(resp, f, length=1024 * 256)
        dl_s = round(time.time() - t_dl, 1)

        with open(bz2_path, "rb") as probe:
            magic = probe.read(8)

        if magic.startswith(b"\x28\xb5\x2f\xfd"):
            import zstandard

            dctx = zstandard.ZstdDecompressor()
            with open(bz2_path, "rb") as src, open(dem_path, "wb") as dst:
                dctx.copy_stream(src, dst)
        elif magic.startswith(b"BZh"):
            with bz2.open(bz2_path, "rb") as src, open(dem_path, "wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 512)
        elif magic.startswith(b"\x1f\x8b"):
            import gzip

            with gzip.open(bz2_path, "rb") as src, open(dem_path, "wb") as dst:
                shutil.copyfileobj(src, dst, length=1024 * 512)
        elif magic.startswith(b"PBDEMS2"):
            bz2_path.rename(dem_path)
        else:
            raise ValueError(f"Unknown replay header: {magic!r}")
        bz2_path.unlink(missing_ok=True)

        data = parse_dem_single_pass(dem_path, match_id, cached_match, od)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        return (
            match_id,
            f"OK dl={dl_s}s parse={data['parse_seconds']}s wards={len(data['wards'])} frames={data['lane_waves_meta']['count']} ({out_path.stat().st_size:,} B)",
        )
    except Exception as e:
        return match_id, f"ERROR {e}"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def normalize_existing_match_file(path: Path, cache: dict[str, Any]) -> dict[str, Any]:
    """Ensure an existing wards/<id>.json has canonical meta (slugs/tags/names) from matches_cache."""
    data = json.loads(path.read_text(encoding="utf-8"))
    mid = int(data["match_id"])
    cached = cache.get(str(mid), {})
    old_meta = data.get("meta") or {}
    new_meta = build_canonical_meta(mid, cached, old_meta)
    changed = new_meta != old_meta
    if changed:
        data["meta"] = new_meta
        for w in data.get("wards", []):
            w["team_name"] = new_meta["radiant_name"] if w.get("team") == 2 else new_meta["dire_name"]
        for b in data.get("blackouts", []):
            b["team_name"] = new_meta["radiant_name"] if b.get("team") == 2 else new_meta["dire_name"]
        path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    return data


def rebuild_index(cache: dict[str, Any]) -> dict[str, Any]:
    """Compile slim wards_index.json from all wards/<match_id>.json files."""
    WARDS_DIR.mkdir(parents=True, exist_ok=True)
    matches_slim: list[dict[str, Any]] = []
    landmarks = DEFAULT_LANDMARKS
    parsed_ids: set[int] = set()

    for p in sorted(WARDS_DIR.glob("*.json")):
        if not p.stem.isdigit():
            continue
        data = normalize_existing_match_file(p, cache)
        mid = int(data["match_id"])
        parsed_ids.add(mid)
        if data.get("landmarks"):
            landmarks = data["landmarks"]
        # Strip heavy per-frame fields + redundant/empty defaults from the tournament index
        drop_keys = {
            "spot_pings", "placed_tick", "end_tick", "z", "region", "survival_pct",
            "first_revealed_s", "reveal_to_kill_s", "hidden_in_circle_s", "smoked_in_circle_s",
            "deward_sentry_idx",
        }
        slim_wards = []
        for w in data.get("wards", []):
            sw = {}
            for k, v in w.items():
                if k in drop_keys:
                    continue
                if v is None or v is False or v == "" or v == []:
                    continue
                sw[k] = v
            slim_wards.append(sw)
        matches_slim.append(
            {
                "match_id": mid,
                "meta": data["meta"],
                "players": data.get("players", []),
                "blackouts": data.get("blackouts", []),
                "wards": slim_wards,
            }
        )

    # Sort newest-first by start_time, then match_id
    matches_slim.sort(key=lambda m: (m["meta"].get("start_time") or 0, m["match_id"]), reverse=True)

    all_dl30_ids = sorted(
        (int(k) for k in cache.keys() if str(k).isdigit()),
        key=lambda mid: (cache.get(str(mid), {}).get("start_time") or 0, mid),
        reverse=True,
    )
    pending_ids = [mid for mid in all_dl30_ids if mid not in parsed_ids]

    index = {
        "meta": {
            "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "total_maps": len(matches_slim),
            "total_dl30_maps": len(all_dl30_ids),
            "pending_maps": len(pending_ids),
            "landmarks": landmarks,
        },
        "matches": matches_slim,
    }
    INDEX_PATH.write_text(json.dumps(index, separators=(",", ":")), encoding="utf-8")
    print(
        f"Rebuilt {INDEX_PATH.name}: {len(matches_slim)}/{len(all_dl30_ids)} DL30 maps parsed "
        f"({INDEX_PATH.stat().st_size:,} B, {len(pending_ids)} pending)",
        flush=True,
    )
    return index


def _has_neutral_waves(path: Path) -> bool:
    try:
        txt = path.read_text(encoding="utf-8")
        return '"neutral_waves":' in txt and '"unit_delta"' in txt
    except Exception:
        return False


def main() -> None:
    ap = argparse.ArgumentParser(description="Incremental DreamLeague S30 warding replay syncer")
    ap.add_argument("--max-new", type=int, default=4, help="Max new replays to download & parse per run (default: 4)")
    ap.add_argument("--workers", type=int, default=2, help="Parallel parse workers (default: 2)")
    ap.add_argument("--seed-dir", type=str, default=None, help="Optional directory of pre-parsed <match_id>.json files to import")
    ap.add_argument("--match-ids", type=str, default=None, help="Optional comma-separated match IDs to prioritize")
    ap.add_argument("--force", action="store_true", help="Re-parse even if wards/<match_id>.json already exists")
    ap.add_argument("--backfill-neutrals", action="store_true", help="Also re-parse existing replays missing neutral_waves up to --max-new")
    ap.add_argument("--rebuild-index-only", action="store_true", help="Only rebuild wards_index.json without downloading")
    ap.add_argument("--no-rebuild-index", action="store_true", help="Skip rebuilding wards_index.json (for parallel shard jobs)")
    args = ap.parse_args()

    WARDS_DIR.mkdir(parents=True, exist_ok=True)
    cache: dict[str, Any] = json.loads(CACHE_PATH.read_text(encoding="utf-8")) if CACHE_PATH.exists() else {}

    # Optional seed import from existing parsed_v2 JSONs
    imported = 0
    if args.seed_dir:
        sdir = Path(args.seed_dir)
        for sp in sorted(sdir.glob("*.json")):
            if not sp.stem.isdigit():
                continue
            dst = WARDS_DIR / sp.name
            if not dst.exists():
                shutil.copy2(sp, dst)
                normalize_existing_match_file(dst, cache)
                imported += 1
        if imported:
            print(f"Seeded {imported} pre-parsed matches from {sdir}", flush=True)

    if args.rebuild_index_only:
        rebuild_index(cache)
        return

    # Candidate list: explicit --match-ids first, else all DL30 matches in matches_cache.json newest-first
    if args.match_ids:
        candidate_ids = [int(x.strip()) for x in args.match_ids.split(",") if x.strip().isdigit()]
    else:
        candidate_ids = sorted(
            (int(k) for k in cache.keys() if str(k).isdigit()),
            key=lambda mid: (cache.get(str(mid), {}).get("start_time") or 0, mid),
            reverse=True,
        )

    if args.force:
        missing = candidate_ids
    else:
        missing = [mid for mid in candidate_ids if not (WARDS_DIR / f"{mid}.json").exists()]
        if args.backfill_neutrals:
            need_neut = [
                mid for mid in candidate_ids
                if (WARDS_DIR / f"{mid}.json").exists() and not _has_neutral_waves(WARDS_DIR / f"{mid}.json")
            ]
            missing = missing + need_neut

    to_run = missing[: max(0, args.max_new)]

    index_exists = INDEX_PATH.exists()
    if not to_run:
        print(f"All {len(candidate_ids)} DL30 matches already parsed (or --max-new=0).", flush=True)
        if not args.no_rebuild_index and (not index_exists or imported > 0):
            rebuild_index(cache)
        return

    print(
        f"Syncing {len(to_run)} of {len(missing)} queued DL30 replays (workers={args.workers})...",
        flush=True,
    )
    t_all = time.time()
    tasks = [(mid, cache.get(str(mid), {}), bool(args.force or args.backfill_neutrals)) for mid in to_run]
    ok_count = 0
    if args.workers <= 1 or len(tasks) == 1:
        for t in tasks:
            mid, msg = download_and_parse_match(t)
            print(f"  [{mid}] {msg}", flush=True)
            if msg.startswith("OK"):
                ok_count += 1
    else:
        with ProcessPoolExecutor(max_workers=args.workers) as pool:
            futs = [pool.submit(download_and_parse_match, t) for t in tasks]
            for fut in as_completed(futs):
                mid, msg = fut.result()
                print(f"  [{mid}] {msg}", flush=True)
                if msg.startswith("OK"):
                    ok_count += 1

    print(f"Parsed {ok_count}/{len(to_run)} replays in {time.time() - t_all:.1f}s", flush=True)
    if not args.no_rebuild_index and (ok_count > 0 or imported > 0 or not index_exists):
        rebuild_index(cache)


if __name__ == "__main__":
    main()
