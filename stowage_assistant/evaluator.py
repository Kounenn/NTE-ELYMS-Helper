"""Calibrated analytical combat and board evaluator for StowageTussle (异象竞逐).

Models all 69 items, 3 monster traits, exact HasteCurve CDR, directed link synergies,
buff/debuff stacking (1%/stack), 6 elemental reactions, Poison ramp & detonate, Thorns
reflect & consume, DEF mitigation (600 / (600 + DEF)), and Lanchester TTK matchup scoring.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .data import GameData, ItemCondition, ItemConfig, MonsterConfig, normalize_monster_id
from .geometry import BoardLayout, GeometryCache, PlacedItem, PrecomputedPlacement, build_board_layout


# Elemental reaction constants (calibrated from DT_ReactionDamageData, DT_ReactionEffectFigure, ST_StowageTussle)
REACTION_1_PLANT_RAW_DMG = 220.0   # 创生: 1 plant blooms 5 flowers (~220 * ATK/100 raw dmg)
REACTION_2_DURATION = 12.0         # 覆纹: +20% extra follow-up dmg for 12s
REACTION_2_BONUS = 0.20
REACTION_3_DURATION = 5.0          # 延滞: slows enemy attack speed ~25% for 5s
REACTION_3_SLOW = 0.25
REACTION_4_BURST_RAW = 400.0       # 黯星: after 5s deals ~400 * ATK/100 raw dmg
REACTION_5_DURATION = 15.0         # 浊燃: 15s DOT (~25/s true) + boosts Poison damage by +50%
REACTION_5_DOT_PER_SEC = 25.0
REACTION_5_POISON_BOOST = 0.50
REACTION_6_DURATION = 12.0         # 浸染: +20% damage taken for 12s
REACTION_6_BONUS = 0.20

# Default expected combat horizon (calibrated to 4 captures: 28s–44s)
DEFAULT_HORIZON = 38.0

# Skill animation/channel durations (seconds), calibrated from live3 timestamps (M02=12.5s cycle, M01=12.6s)
SKILL_CAST_TIME: Dict[str, float] = {
    "D01": 1.6,   # 腐蚀斩击 (1-hit slash)
    "D04": 3.8,   # 分解射线 (14-hit channeled beam)
    "K01": 1.6,   # 尖刺跃斩 (1-hit leap)
    "K05": 2.0,   # 破甲连击 (4-hit combo)
    "M01": 2.0,   # 鲁莽挥击 (3-hit combo)
    "M02": 2.2,   # 碎甲风暴 (6-hit spin)
}

# Wait: in 1.6.9 live3, 19-item board M02+M01 fired 3 & 2 times in 38s (starting after first CD,
# with animation delay + mutual skill queue lock). First-cast offset ~0.35 * eff_cycle matches all 4 logs.
SKILL_FIRST_CAST_OFFSET = 0.25
ITEM_FIRST_CAST_OFFSET = 0.12


@dataclass
class CombatProfile:
    """Aggregated offensive, defensive, and utility metrics of a board over horizon T."""

    monster_id: str
    round_num: int
    horizon: float
    trait_active: bool
    max_hp: float
    atk: float
    defense: float
    crit_rate: float
    crit_dmg_bonus: float  # extra beyond base 100% crit dmg
    global_def_delta: float  # M04 global DEF shift applied to opponent too
    global_atk_delta: float  # M04 global ATK shift applied to opponent too

    # Output rates (per second, before opponent DEF/buffs)
    direct_raw_dps: float       # basic attacks + skills + reactions 1 & 4 (mitigated by DEF)
    flat_true_dps: float        # direct flat DamageData + detonate/consume + reaction 5 DOT
    poison_stacks_total: float  # total Poison stacks applied over horizon T
    poison_uptime_mult: float   # 1.0 + 浊燃 poison boost
    thorns_avg_stacks: float    # average active Thorns stacks on self
    outgoing_hits_per_sec: float

    # Buffs on self (average effective stacks over horizon T)
    self_dmg_up: float          # 强化 (+1% dmg dealt)
    self_dmg_red: float         # 减伤 (-1% dmg taken)
    self_lifesteal: float       # 吸血 (+1% heal of dmg dealt)
    self_weak: float            # 虚弱 (-1% dmg dealt, self-inflicted e.g. G16)
    self_vuln: float            # 易伤 (+1% dmg taken, self-inflicted e.g. M03)

    # Debuffs applied to opponent (average effective stacks over horizon T)
    enemy_vuln: float           # 易伤
    enemy_weak: float           # 虚弱
    enemy_disease: float        # 疾病 (-1% heal)

    # Reaction uptimes on enemy (0..1)
    r2_uptime: float            # 覆纹 (+20% follow-up)
    r3_uptime: float            # 延滞 (enemy slow)
    r5_uptime: float            # 浊燃
    r6_uptime: float            # 浸染 (+20% dmg taken)

    # Healing, purge, steal, economy
    direct_heal_total: float
    self_debuff_purge: float    # expected debuff stacks cleansed from self
    enemy_gain_remove: float    # expected enemy gain stacks stripped
    enemy_gain_steal: float     # expected enemy gain stacks stolen to self
    gold_per_round: int

    # Link stats for diagnostics
    active_links: int = 0
    useful_links: int = 0
    hub_links: int = 0
    mutual_links: int = 0
    item_triggers: Dict[int, float] = field(default_factory=dict)


@dataclass
class MatchupResult:
    score_a: float
    win_ratio: float          # TTK_B_kills_A / TTK_A_kills_B (>1 => A wins)
    predicted_winner: str     # 'A' or 'B'
    ttk_a_kills_b: float
    ttk_b_kills_a: float
    a_remaining_hp_pct: float
    a_eff_dps: float
    b_eff_dps: float
    a_eff_hp: float
    b_eff_hp: float
    profile_a: CombatProfile
    profile_b: CombatProfile


@dataclass
class EvaluationReport:
    score: float
    win_ratio: float
    combat_score: float
    economy_bonus: float
    synergy_bonus: float
    ttk_self_kills_bench: float
    ttk_bench_kills_self: float
    eff_dps: float
    eff_hp: float
    profile: CombatProfile
    notes: List[str] = field(default_factory=list)


def _def_mitigation(defense: float) -> float:
    return 600.0 / (600.0 + max(0.0, defense))


def _clamp_mult(val: float, lo: float = 0.25, hi: float = 3.5) -> float:
    return max(lo, min(hi, val))


def is_effective_link(src_cfg: ItemConfig, dst_cfg: ItemConfig) -> bool:
    """Return True iff `src_cfg`'s mount point hitting `dst_cfg` produces an actual gameplay benefit.

    Filters out inert 'Anyone' hits and passive-target hits (e.g., G05 stopwatch or G22/K04/H15/H16/G02/G31
    pointing at an item with no active CD, G12 golden moon pointing at a non-Poison item,
    G01/G30/H02/H18 pointing at a Food with no active CD, or H10 pointing at a stat-only Equipment).
    """
    if not src_cfg.mount_points:
        return False
    wanted = src_cfg.wanted_link_types()
    if not wanted:
        return False
    sid = src_cfg.item_id
    if sid == "G05":
        return dst_cfg.has_active_cd
    if sid == "G12":
        return dst_cfg.is_poison_inflicter
    if sid == "G24":
        return dst_cfg.is_equip_debuffer
    if sid in ("G01", "G30", "H02", "H18"):
        return dst_cfg.item_type == "Food" and dst_cfg.has_active_cd
    if sid in ("G22", "D03"):
        return dst_cfg.item_type in ("Food", "Skill") and dst_cfg.has_active_cd
    if sid in ("K04", "G02", "G31", "H15", "H16"):
        return dst_cfg.item_type == "Skill" and dst_cfg.has_active_cd
    if sid == "H10":
        return dst_cfg.item_type == "Equipment" and dst_cfg.has_trigger_events
    if sid == "G28":
        return dst_cfg.item_type == "Medicine"
    return ("Anyone" in wanted) or (dst_cfg.item_type in wanted)


class BoardEvaluator:
    """Evaluates any board layout analytically with calibration to 1.6.9 game captures."""

    def __init__(self, gd: GameData, geom: Optional[GeometryCache] = None) -> None:
        self.gd = gd
        self.geom = geom or GeometryCache(gd)
        self._bench_cache: Dict[int, CombatProfile] = {}
        # Precompute O(1) effective-link table for all 69x69 item pairs
        self._eff_link: Dict[Tuple[str, str], bool] = {
            (sid, did): is_effective_link(scfg, dcfg)
            for sid, scfg in gd.items.items()
            for did, dcfg in gd.items.items()
        }
        # Precompute per-effect matched condition (eliminates 46k+ condition scans inside SA)
        self._eff_cond_map: Dict[str, Tuple[Optional[Tuple[int, ItemCondition]], ...]] = {}
        for iid, cfg in gd.items.items():
            conds = cfg.conditions
            arr: List[Optional[Tuple[int, ItemCondition]]] = []
            for ef_idx, ef in enumerate(cfg.effects):
                matched = None
                for ci, co in enumerate(conds):
                    if co.assign_effect_indices:
                        if ef_idx in co.assign_effect_indices:
                            matched = (ci, co)
                            break
                    elif len(conds) == 1 and not ef.active_immediately:
                        matched = (ci, co)
                arr.append(matched)
            self._eff_cond_map[iid] = tuple(arr)

    def compute_profile(
        self,
        layout: BoardLayout,
        monster_id: str,
        round_num: int,
        horizon: float = DEFAULT_HORIZON,
        incoming_hits_per_sec: Optional[float] = None,
        enemy_poison_avg: Optional[float] = None,
        enemy_debuff_pressure: Optional[float] = None,
        extra_global_def: float = 0.0,
        extra_global_atk: float = 0.0,
    ) -> CombatProfile:
        """Compute full combat profile for a board layout."""
        plist = layout.placements
        items_dict = self.gd.items
        cfgs = [items_dict[p.item_id] for p in plist]
        quals = [p.quality for p in plist]
        links = [layout.links.get(i, ()) for i in range(len(plist))]
        return self._compute_profile_core(
            cfgs,
            quals,
            links,
            monster_id,
            round_num,
            horizon=horizon,
            incoming_hits_per_sec=incoming_hits_per_sec,
            enemy_poison_avg=enemy_poison_avg,
            enemy_debuff_pressure=enemy_debuff_pressure,
            extra_global_def=extra_global_def,
            extra_global_atk=extra_global_atk,
        )

    def _compute_profile_core(
        self,
        cfgs: Sequence[ItemConfig],
        quals: Sequence[str],
        links: Sequence[Tuple[int, ...]],
        monster_id: str,
        round_num: int,
        horizon: float = DEFAULT_HORIZON,
        incoming_hits_per_sec: Optional[float] = None,
        enemy_poison_avg: Optional[float] = None,
        enemy_debuff_pressure: Optional[float] = None,
        extra_global_def: float = 0.0,
        extra_global_atk: float = 0.0,
    ) -> CombatProfile:
        """Fast allocation-light profile computation shared by BoardLayout & bitmask solver paths."""
        mid = normalize_monster_id(monster_id)
        monster = self.gd.monsters[mid]
        n = len(cfgs)

        if incoming_hits_per_sec is None:
            incoming_hits_per_sec = 0.52 + 0.045 * min(10, max(0, round_num - 1))
        if enemy_poison_avg is None:
            enemy_poison_avg = 4.0 + 2.5 * min(10, max(0, round_num - 1))
        if enemy_debuff_pressure is None:
            enemy_debuff_pressure = 4.0 + 2.0 * min(10, max(0, round_num - 1))

        # --- 1. Monster Base Stats + Trait ---
        base_hp = monster.hp_for_round(round_num)
        base_atk = monster.base_atk
        base_def = monster.base_def

        trait_type = monster.trait_item_type
        trait_cnt = 0
        for cfg in cfgs:
            if cfg.item_type == trait_type:
                trait_cnt += 1
        trait_active = trait_cnt >= monster.trait_item_amount
        trait_mult = (1.0 + monster.trait_attr_coeff) if trait_active else 1.0

        max_hp = base_hp * trait_mult
        atk = base_atk * trait_mult
        defense = base_def * trait_mult
        crit_rate = 0.0
        crit_dmg_bonus = 0.0
        global_def_delta = 0.0
        global_atk_delta = 0.0
        gold_per_round = 0

        # Precompute link counts, true effective links, multi-degree hubs, and mutual links
        active_links = 0
        useful_links = 0
        eff_table = self._eff_link
        eff_edges: set[Tuple[int, int]] = set()
        eff_neighbors: List[set[int]] = [set() for _ in range(n)]
        item_types = [c.item_type for c in cfgs]

        for i in range(n):
            targets = links[i]
            if not targets:
                continue
            active_links += len(targets)
            sid = cfgs[i].item_id
            nb_i = eff_neighbors[i]
            for t_idx in targets:
                if eff_table[(sid, cfgs[t_idx].item_id)]:
                    useful_links += 1
                    eff_edges.add((i, t_idx))
                    nb_i.add(t_idx)
                    eff_neighbors[t_idx].add(i)

        hub_links = sum(len(nb) - 1 for nb in eff_neighbors if len(nb) > 1)
        mutual_links = sum(1 for i, j in eff_edges if i < j and (j, i) in eff_edges)

        def _linked_of_type(src_idx: int, item_type: str) -> Tuple[int, ...]:
            if item_type == "None" or not item_type:
                return ()
            tgs = links[src_idx]
            if not tgs or item_type == "Anyone":
                return tgs
            return tuple(j for j in tgs if item_types[j] == item_type)

        # --- 2. Immediate Passive Attributes, Global Conversions (M04), Currency (G27) ---
        for i in range(n):
            cfg = cfgs[i]
            q = quals[i]
            for ef in cfg.effects:
                ek = ef.kind
                if ek == "attribute":
                    val = float(ef.base_value.get(q, 0.0))
                    lt = ef.link_item_type
                    if lt != "None" and lt:
                        tgs = links[i]
                        if tgs:
                            cnt = len(tgs) if lt == "Anyone" else sum(1 for j in tgs if item_types[j] == lt)
                            val += cnt * float(ef.one_link_add.get(q, 0.0))
                    aid = ef.attribute_id
                    if aid == "HPMaxBase":
                        max_hp += val
                    elif aid == "AtkBase":
                        atk += val
                    elif aid == "DefBase":
                        defense += val
                    elif aid == "CritBase":
                        crit_rate += val
                    elif aid == "CritDamageBase":
                        crit_dmg_bonus += val
                elif ek == "convert_attr":
                    dv = float(ef.from_value.get(q, 0.0))
                    av = float(ef.target_value.get(q, 0.0))
                    defense += dv
                    atk += av
                    if ef.global_effect:
                        global_def_delta += dv
                        global_atk_delta += av
                elif ek == "currency":
                    gold_per_round += int(ef.currency_data.get(q, 0))

        # Apply external global conversion (if opponent has M04)
        defense = max(0.0, defense + extra_global_def)
        atk = max(10.0, atk + extra_global_atk)
        crit_rate = min(1.0, max(0.0, crit_rate))

        # --- 3. Food Extra-Trigger Multipliers (G01 / G30) & Static Link Haste ---
        food_extra_mult = [1.0] * n
        item_haste = [0.0] * n
        for i in range(n):
            cfg = cfgs[i]
            q = quals[i]
            if cfg.has_active_cd and cfg.cd_link_item_type not in ("None", ""):
                lt = cfg.cd_link_item_type
                tgs = links[i]
                if tgs:
                    cnt = len(tgs) if lt == "Anyone" else sum(1 for j in tgs if item_types[j] == lt)
                    item_haste[i] += cnt * float(cfg.cd_one_link_haste.get(q, 0.0))

            for ef in cfg.effects:
                if ef.kind == "haste_link":
                    h_add = float(ef.one_link_add.get(q, 0.0))
                    if h_add > 0.0 and ef.link_item_type not in ("None", ""):
                        if cfg.item_id == "G22":
                            continue
                        for t_idx in _linked_of_type(i, ef.link_item_type):
                            item_haste[t_idx] += h_add

            for co in cfg.conditions:
                if co.link_item_extra_effect and co.link_item_type == "Food":
                    for t_idx in _linked_of_type(i, "Food"):
                        food_extra_mult[t_idx] += 1.0

        # --- 4. Pass 1 Trigger Estimation (CD items, Attacked items, HP-threshold items) ---
        triggers = [0.0] * n
        est_start_thorns = 0.0
        for i in range(n):
            cfg = cfgs[i]
            iid = cfg.item_id
            q = quals[i]
            if iid == "K03":
                est_start_thorns += float(cfg.effects[1].stack_data.get(q, 0))
            elif iid == "K01":
                est_start_thorns += float(cfg.effects[1].stack_data.get(q, 0)) * 0.8
            elif iid == "G15":
                est_start_thorns += float(cfg.effects[0].stack_data.get(q, 0)) * 2.0
            elif iid == "K04":
                est_start_thorns += float(cfg.effects[0].stack_data.get(q, 0)) * 0.6

        haste_curve = self.gd.haste_curve

        def _cd_triggers(idx: int, extra_haste: float = 0.0) -> float:
            cfg = cfgs[idx]
            q = quals[idx]
            base_cd = float(cfg.base_cooldown.get(q, 0.0))
            if base_cd <= 0.0 or cfg.cd_is_internal:
                return 0.0
            h = item_haste[idx] + extra_haste
            if cfg.cd_link_buff_id == "Buff_Thorns":
                h += est_start_thorns * float(cfg.cd_one_link_haste.get(q, 0.0))
            eff_cd = haste_curve.effective_cd(base_cd, h)
            cast_t = SKILL_CAST_TIME.get(cfg.item_id, 0.0)
            cycle = eff_cd + cast_t
            offset = SKILL_FIRST_CAST_OFFSET if cfg.is_skill_ability else ITEM_FIRST_CAST_OFFSET
            raw_t = max(0.0, (horizon - offset * cycle) / cycle)
            return raw_t * food_extra_mult[idx]

        for i in range(n):
            cfg = cfgs[i]
            if cfg.has_active_cd and item_types[i] == "Food":
                triggers[i] = _cd_triggers(i)

        # G22 (急羽护符): linked Food triggers -> haste to linked Skills (max 4 procs, ~65% avg fight uptime)
        for i in range(n):
            cfg = cfgs[i]
            if cfg.item_id == "G22":
                food_trigs = sum(triggers[j] for j in _linked_of_type(i, "Food"))
                procs = min(4.0, food_trigs)
                h_per_proc = float(cfg.effects[0].one_link_add.get(quals[i], 0.0))
                avg_h = 0.65 * procs * h_per_proc
                for s_idx in _linked_of_type(i, "Skill"):
                    item_haste[s_idx] += avg_h

        for i in range(n):
            cfg = cfgs[i]
            if cfg.has_active_cd and item_types[i] != "Food":
                triggers[i] = _cd_triggers(i)

        total_in_hits = incoming_hits_per_sec * horizon
        for i in range(n):
            cfg = cfgs[i]
            if cfg.has_active_cd:
                continue
            for co in cfg.conditions:
                ck = co.kind
                if ck == "attacked" and co.attacked_count > 0:
                    tr = total_in_hits / float(co.attacked_count)
                    if item_types[i] == "Medicine":
                        tr = min(1.0, tr)
                    if tr > triggers[i]:
                        triggers[i] = tr
                elif ck == "hp_threshold":
                    v = 0.95 if co.enemy_hp_threshold > 0.0 else (1.0 if co.hp_threshold >= 0.5 else 0.92)
                    if v > triggers[i]:
                        triggers[i] = v
                elif ck == "buff_stack" and not co.gain_buff_type:
                    v = min(1.0, enemy_debuff_pressure / max(1.0, co.buff_stack_count))
                    if v > triggers[i]:
                        triggers[i] = v
                elif ck == "battle_start" or ck == "timing":
                    if 1.0 > triggers[i]:
                        triggers[i] = 1.0

        # K04 (护心镜): triggers 1 linked active Skill once when HP < 70%
        for i in range(n):
            if cfgs[i].item_id == "K04" and triggers[i] > 0:
                linked_skills = [j for j in _linked_of_type(i, "Skill") if cfgs[j].has_active_cd]
                if linked_skills:
                    share = triggers[i] / len(linked_skills)
                    for s_idx in linked_skills:
                        triggers[s_idx] += share

        # G28 (药柜): linked Medicine triggers -> re-triggers another linked Medicine without cost!
        for i in range(n):
            if cfgs[i].item_id == "G28":
                meds = _linked_of_type(i, "Medicine")
                if len(meds) >= 2:
                    total_med_t = sum(triggers[m] for m in meds)
                    bonus_each = total_med_t / len(meds)
                    for m in meds:
                        triggers[m] += bonus_each
                elif len(meds) == 1:
                    triggers[meds[0]] += 0.65 * triggers[meds[0]]

        # Link-trigger items
        cond_triggers: Dict[Tuple[int, int], float] = {}
        for i in range(n):
            cfg = cfgs[i]
            for ci, co in enumerate(cfg.conditions):
                if co.kind == "link_trigger" and co.bind_link_item and not co.link_item_extra_effect:
                    src_trigs = sum(triggers[j] for j in _linked_of_type(i, co.link_item_type))
                    if cfg.cd_is_internal:
                        icd = float(cfg.base_cooldown.get(quals[i], 8.0)) or 8.0
                        src_trigs = min(src_trigs, horizon / icd)
                    cond_triggers[(i, ci)] = src_trigs
                    if src_trigs > triggers[i]:
                        triggers[i] = src_trigs

        # --- 5. Extra Buff Stack Amplifiers (G12 Poison, G24 Equipment Debuffs) ---
        poison_extra_per_trig = [0] * n
        equip_debuff_extra_per_trig = [0] * n
        for i in range(n):
            cfg = cfgs[i]
            for co in cfg.conditions:
                if co.kind == "buff_extra_stack":
                    bonus = int(co.buff_extra_stack_map.get(quals[i], 0))
                    if bonus <= 0:
                        continue
                    targets = _linked_of_type(i, co.link_item_type)
                    if co.extra_stack_buff_id == "Buff_Poison":
                        for t_idx in targets:
                            poison_extra_per_trig[t_idx] += bonus
                    else:
                        for t_idx in targets:
                            equip_debuff_extra_per_trig[t_idx] += bonus

        # --- 6. Aggregate All Combat Effects Over Horizon T ---
        total_skill_anim = sum(
            triggers[i] * SKILL_CAST_TIME[cfgs[i].item_id]
            for i in range(n)
            if cfgs[i].item_id in SKILL_CAST_TIME
        )
        max_anim_budget = 0.65 * horizon
        if total_skill_anim > max_anim_budget and total_skill_anim > 0:
            anim_scale = max_anim_budget / total_skill_anim
            for i in range(n):
                if cfgs[i].item_id in SKILL_CAST_TIME:
                    triggers[i] *= anim_scale
            total_skill_anim = max_anim_budget
        basic_uptime = max(0.24, 1.0 - 1.15 * (total_skill_anim / horizon))

        crit_mult = 1.0 + crit_rate * (1.0 + crit_dmg_bonus)
        basic_hits_s = (1.0 / monster.basic_atk_interval) * basic_uptime
        direct_raw_total = (atk * monster.basic_atk_ratio * basic_hits_s * horizon) * crit_mult
        outgoing_hits_total = basic_hits_s * horizon
        flat_true_total = 0.0
        direct_heal_total = 0.0

        gain_start = {"dmg_up": 0.0, "dmg_red": 0.0, "lifesteal": 0.0, "thorns": 0.0}
        gain_ramp = {"dmg_up": 0.0, "dmg_red": 0.0, "lifesteal": 0.0, "thorns": 0.0}
        gain_weighted = {"dmg_up": 0.0, "dmg_red": 0.0, "lifesteal": 0.0, "thorns": 0.0}
        self_weak_weighted = 0.0
        self_vuln_weighted = 0.0

        enemy_poison_total = 0.0
        enemy_vuln_weighted = 0.0
        enemy_weak_weighted = 0.0
        enemy_disease_weighted = 0.0

        r1_plants = 0.0
        r2_procs = 0.0
        r3_procs = 0.0
        r4_procs = 0.0
        r5_procs = 0.0
        r6_procs = 0.0

        self_debuff_purge = 0.0
        enemy_gain_remove = 0.0
        enemy_gain_steal = 0.0

        deferred_items: List[int] = []
        eff_cond_map = self._eff_cond_map

        def _effect_trigger_info(idx: int, ef_idx: int) -> Tuple[float, float]:
            cfg = cfgs[idx]
            ef = cfg.effects[ef_idx]
            matched_cond = eff_cond_map[cfg.item_id][ef_idx]

            if ef.active_immediately and matched_cond is None and not cfg.has_active_cd:
                uptime = 1.0
                if (cfg.item_id == "G17" or cfg.item_id == "G18") and ef_idx == 0:
                    uptime = min(1.0, 15.0 / horizon)
                return 1.0, uptime

            if matched_cond is not None:
                ci, co = matched_cond
                ck = co.kind
                if ck == "timing":
                    return 0.0, 0.0
                if ck == "link_trigger":
                    tr = cond_triggers.get((idx, ci), 0.0)
                    uptime = 0.50
                elif ck == "hp_threshold":
                    tr = triggers[idx]
                    uptime = co.hp_threshold if co.hp_threshold > 0 else 0.70
                elif ck == "attacked":
                    tr = triggers[idx]
                    uptime = 0.50
                elif ck == "buff_stack":
                    if co.gain_buff_type:
                        return 0.0, 0.0
                    tr = triggers[idx]
                    uptime = 0.50
                else:
                    tr = triggers[idx]
                    uptime = 1.0
            else:
                tr = triggers[idx]
                uptime = 0.50

            if ef.can_active_count > 0 and tr > ef.can_active_count:
                tr = float(ef.can_active_count)
            return tr, uptime

        buff_key_map = {
            "Buff_Damage_Up": "dmg_up",
            "Buff_BeDamaged_Reduction": "dmg_red",
            "Buff_HP_Steal": "lifesteal",
            "Buff_Thorns": "thorns",
        }

        for i in range(n):
            cfg = cfgs[i]
            iid = cfg.item_id
            q = quals[i]
            if iid in ("H04", "H05", "D04", "K05", "G13", "G20", "G25"):
                deferred_items.append(i)

            for ef_idx, ef in enumerate(cfg.effects):
                ek = ef.kind
                if ek in ("attribute", "convert_attr", "currency", "haste_link", "retrigger"):
                    continue
                if iid == "H04" or iid == "H05":
                    continue
                if iid == "D04" and ef_idx in (0, 2, 3):
                    continue
                if iid == "K05" and ef_idx in (0, 3):
                    continue
                if (iid == "G13" or iid == "G20" or iid == "G25") and ef_idx == 0:
                    continue

                tr, uptime = _effect_trigger_info(i, ef_idx)
                if tr <= 0.0:
                    continue

                if ek == "skill":
                    hits = cfg.skill_hit_count()
                    pct = cfg.skill_atk_pct_per_hit(q)
                    if hits > 0 and pct > 0:
                        direct_raw_total += tr * hits * (atk * pct) * crit_mult
                        outgoing_hits_total += tr * hits
                elif ek == "damage":
                    dmg = float(ef.damage_data.get(q, 0.0))
                    lt = ef.link_item_type
                    if lt != "None" and lt:
                        tgs = links[i]
                        if tgs:
                            cnt = len(tgs) if lt == "Anyone" else sum(1 for j in tgs if item_types[j] == lt)
                            dmg += cnt * float(ef.one_link_add.get(q, 0.0))
                    if dmg > 0 and not ef.self_damage:
                        flat_true_total += tr * dmg
                elif ek == "heal":
                    hv = float(ef.health_data.get(q, 0.0))
                    if hv > 0 and ef.scale_buff_id in ("None", ""):
                        direct_heal_total += tr * hv
                elif ek == "buff":
                    st = int(ef.stack_data.get(q, 0))
                    if st <= 0:
                        continue
                    if ef.steal_enemy_gain:
                        enemy_gain_steal += tr * st
                        gain_weighted["dmg_up"] += tr * st * 0.35 * uptime
                        gain_weighted["dmg_red"] += tr * st * 0.35 * uptime
                        continue
                    if ef.remove_valid_buff and ef.self_monster and not ef.remove_gain_buff:
                        self_debuff_purge += tr * st
                        continue
                    if ef.remove_gain_buff and not ef.self_monster:
                        enemy_gain_remove += tr * st
                        continue
                    if not ef.add_buff:
                        if ef.self_monster and "Buff_Poison" in ef.buff_ids:
                            self_debuff_purge += tr * st
                        continue

                    extra_debuff = equip_debuff_extra_per_trig[i] if (not ef.self_monster) else 0
                    if len(ef.buff_ids) > 1 and ef.self_monster:
                        share = (tr * st) / len(ef.buff_ids)
                        for bid in ef.buff_ids:
                            bk = buff_key_map.get(bid)
                            if bk:
                                gain_ramp[bk] += share
                                gain_weighted[bk] += share * uptime
                        continue

                    for bid in ef.buff_ids:
                        if bid == "Buff_Reaction_1_Bag":
                            r1_plants += tr * st
                        elif bid == "Buff_Reaction_2_Bag":
                            r2_procs += tr * st
                        elif bid == "Buff_Reaction_3_Bag":
                            r3_procs += tr * st
                        elif bid == "Buff_Reaction_4_Bag":
                            r4_procs += tr * st
                        elif bid == "Buff_Reaction_5_Bag":
                            r5_procs += tr * st
                        elif bid == "Buff_Reaction_6_Bag":
                            r6_procs += tr * st
                        elif bid == "Buff_Poison":
                            if not ef.self_monster:
                                per_t = st + poison_extra_per_trig[i] + extra_debuff
                                enemy_poison_total += tr * per_t
                        elif bid == "Buff_BeDamaged_UP":
                            if ef.self_monster:
                                self_vuln_weighted += tr * st * uptime
                            else:
                                enemy_vuln_weighted += tr * (st + extra_debuff) * uptime
                        elif bid == "Buff_Damage_Reducation":
                            if ef.self_monster:
                                self_weak_weighted += tr * st * uptime
                            else:
                                enemy_weak_weighted += tr * (st + extra_debuff) * uptime
                        elif bid == "Buff_RecoverReducation":
                            if not ef.self_monster:
                                enemy_disease_weighted += tr * (st + extra_debuff) * uptime
                        elif bid in buff_key_map and ef.self_monster:
                            bk = buff_key_map[bid]
                            if uptime >= 0.99:
                                gain_start[bk] += tr * st
                            else:
                                gain_ramp[bk] += tr * st
                            gain_weighted[bk] += tr * st * uptime

        # --- 7. Resolve Deferred Synergistic Items ---
        for i in deferred_items:
            cfg = cfgs[i]
            if cfg.item_id == "G25":
                tr = triggers[i]
                st = int(cfg.effects[0].stack_data.get(quals[i], 0))
                if tr > 0 and st > 0:
                    active_bks = [k for k in ("dmg_up", "dmg_red", "lifesteal", "thorns") if (gain_start[k] + gain_ramp[k]) > 0]
                    target_bks = active_bks or ["dmg_up", "dmg_red"]
                    share = (tr * st) / len(target_bks)
                    for bk in target_bks:
                        gain_ramp[bk] += share
                        gain_weighted[bk] += share * 0.50

        actual_avg_thorns = gain_weighted["thorns"]
        for i in range(n):
            cfg = cfgs[i]
            if cfg.item_id == "K02":
                q = quals[i]
                base_cd = float(cfg.base_cooldown.get(q, 10.0))
                h = item_haste[i] + actual_avg_thorns * 3.0
                eff_cd = haste_curve.effective_cd(base_cd, h)
                new_tr = max(0.0, (horizon - 0.12 * eff_cd) / eff_cd)
                delta_tr = new_tr - triggers[i]
                if abs(delta_tr) > 0.05:
                    dmg = float(cfg.effects[0].damage_data.get(q, 0.0))
                    cnt = len(_linked_of_type(i, "Equipment"))
                    dmg += cnt * float(cfg.effects[0].one_link_add.get(q, 0.0))
                    flat_true_total += delta_tr * dmg
                    w_st = int(cfg.effects[1].stack_data.get(q, 0))
                    if w_st > 0:
                        enemy_weak_weighted += delta_tr * w_st * 0.50
                    triggers[i] = new_tr

        # Shared gain-stack pool for H04 & H05 (prevents double-dipping the same gain stacks!)
        total_gain_generated = sum(gain_start.values()) + sum(gain_ramp.values())
        rem_gain_pool = total_gain_generated
        for i in deferred_items:
            q = quals[i]
            cfg = cfgs[i]
            iid = cfg.item_id
            if iid == "D04":
                tr = triggers[i]
                if tr > 0:
                    cap = float(cfg.effects[0].stack_data.get(q, 6))
                    avail_per_cast = min(cap, max(0.0, enemy_poison_total / max(1.0, tr + 0.5)))
                    removed_total = avail_per_cast * tr
                    dmg_per_stack = float(cfg.effects[2].damage_data.get(q, 48.0)) / max(1.0, cap)
                    flat_true_total += removed_total * dmg_per_stack
                    enemy_poison_total = max(0.0, enemy_poison_total - 0.65 * removed_total)
                    reapply = int(cfg.effects[3].stack_data.get(q, 0))
                    if reapply > 0:
                        enemy_poison_total += tr * (reapply + poison_extra_per_trig[i])
            elif iid == "K05":
                tr = triggers[i]
                if tr > 0:
                    eq_cnt = len(_linked_of_type(i, "Equipment"))
                    cap = float(cfg.effects[0].stack_data.get(q, 4)) + 2.0 * eq_cnt
                    dmg_cap = float(cfg.effects[3].damage_data.get(q, 40.0)) + 20.0 * eq_cnt
                    dmg_per_stack = dmg_cap / max(1.0, cap)
                    avail_per_cast = min(cap, max(0.0, gain_weighted["thorns"] * 1.4))
                    removed_total = avail_per_cast * tr
                    link_headroom = eq_cnt * 14.0 * tr * min(1.0, (gain_weighted["thorns"] + 1.8) / 4.5)
                    flat_true_total += removed_total * dmg_per_stack + link_headroom
                    gain_weighted["thorns"] = max(0.0, gain_weighted["thorns"] - 0.35 * avail_per_cast)
            elif iid == "G13":
                tr = triggers[i]
                per_p = float(cfg.effects[0].health_data.get(q, 4.0))
                direct_heal_total += tr * per_p * enemy_poison_avg
            elif iid == "G20":
                tr = min(5.0, triggers[i])
                per_t = float(cfg.effects[0].health_data.get(q, 3.0))
                direct_heal_total += tr * per_t * max(0.0, gain_weighted["thorns"])
            elif iid == "H04":
                if rem_gain_pool >= 15.0:
                    tr_h = max(0.0, (rem_gain_pool - 12.0) / 10.0)
                    consumed = tr_h * 10.0
                    rem_gain_pool = max(0.0, rem_gain_pool - consumed)
                    plants = int(cfg.effects[2].stack_data.get(q, 1))
                    r1_plants += tr_h * plants
                    consume_frac = min(0.45, (0.50 * consumed) / max(1.0, total_gain_generated))
                    for bk in gain_weighted:
                        gain_weighted[bk] *= (1.0 - consume_frac)
                    triggers[i] = tr_h
            elif iid == "H05":
                if rem_gain_pool >= 12.0:
                    tr_h = min(horizon / 8.0, max(0.0, (rem_gain_pool - 7.0) / 8.0))
                    consumed = tr_h * 8.0
                    rem_gain_pool = max(0.0, rem_gain_pool - consumed)
                    hv = float(cfg.effects[1].health_data.get(q, 60.0))
                    direct_heal_total += tr_h * hv
                    r1_plants += tr_h * 1.0
                    consume_frac = min(0.45, (0.50 * consumed) / max(1.0, total_gain_generated))
                    for bk in gain_weighted:
                        gain_weighted[bk] *= (1.0 - consume_frac)
                    triggers[i] = tr_h

        # --- 8. Elemental Reactions Contributions ---
        direct_raw_total += r1_plants * REACTION_1_PLANT_RAW_DMG
        direct_raw_total += r4_procs * REACTION_4_BURST_RAW

        r2_uptime = min(0.95, (r2_procs * REACTION_2_DURATION) / horizon)
        r3_uptime = min(0.85, (r3_procs * REACTION_3_DURATION) / horizon)
        r5_uptime = min(0.95, (r5_procs * REACTION_5_DURATION) / horizon)
        r6_uptime = min(0.95, (r6_procs * REACTION_6_DURATION) / horizon)

        flat_true_total += r5_uptime * horizon * REACTION_5_DOT_PER_SEC
        poison_uptime_mult = 1.0 + REACTION_5_POISON_BOOST * r5_uptime

        return CombatProfile(
            monster_id=mid,
            round_num=round_num,
            horizon=horizon,
            trait_active=trait_active,
            max_hp=max_hp,
            atk=atk,
            defense=defense,
            crit_rate=crit_rate,
            crit_dmg_bonus=crit_dmg_bonus,
            global_def_delta=global_def_delta,
            global_atk_delta=global_atk_delta,
            direct_raw_dps=direct_raw_total / horizon,
            flat_true_dps=flat_true_total / horizon,
            poison_stacks_total=enemy_poison_total,
            poison_uptime_mult=poison_uptime_mult,
            thorns_avg_stacks=gain_weighted["thorns"],
            outgoing_hits_per_sec=outgoing_hits_total / horizon,
            self_dmg_up=gain_weighted["dmg_up"],
            self_dmg_red=gain_weighted["dmg_red"],
            self_lifesteal=gain_weighted["lifesteal"],
            self_weak=self_weak_weighted,
            self_vuln=self_vuln_weighted,
            enemy_vuln=enemy_vuln_weighted,
            enemy_weak=enemy_weak_weighted,
            enemy_disease=enemy_disease_weighted,
            r2_uptime=r2_uptime,
            r3_uptime=r3_uptime,
            r5_uptime=r5_uptime,
            r6_uptime=r6_uptime,
            direct_heal_total=direct_heal_total,
            self_debuff_purge=self_debuff_purge,
            enemy_gain_remove=enemy_gain_remove,
            enemy_gain_steal=enemy_gain_steal,
            gold_per_round=gold_per_round,
            active_links=active_links,
            useful_links=useful_links,
            hub_links=hub_links,
            mutual_links=mutual_links,
            item_triggers={i: triggers[i] for i in range(n)},
        )

    def evaluate_precomputed_score(
        self,
        cfgs_all: Sequence[ItemConfig],
        quals_all: Sequence[str],
        chosen: Sequence[Optional[PrecomputedPlacement]],
        monster_id: str,
        round_num: int,
        include_economy: bool = True,
        horizon: float = DEFAULT_HORIZON,
        score_cache: Optional[Dict[object, float]] = None,
    ) -> float:
        """Ultra-fast bitmask score evaluation (bit-identical to `evaluate_board`, zero BoardLayout allocation)."""
        # Collect placed subset + 35-bit occupancy union
        cfgs: List[ItemConfig] = []
        quals: List[str] = []
        cmasks: List[int] = []
        mmasks: List[int] = []
        placed_mask = 0
        all_cmask = 0
        for idx, pl in enumerate(chosen):
            if pl is not None:
                placed_mask |= 1 << idx
                cfgs.append(cfgs_all[idx])
                quals.append(quals_all[idx])
                cm = pl.cell_mask
                cmasks.append(cm)
                mmasks.append(pl.mount_mask)
                all_cmask |= cm

        m_cnt = len(cfgs)
        # Direct 35-bit bitmask link graph construction (skips empty mount hits in O(1))
        links_list: List[Tuple[int, ...]] = []
        for i in range(m_cnt):
            mm = mmasks[i]
            if not mm or not (mm & (all_cmask ^ cmasks[i])):
                links_list.append(())
            else:
                links_list.append(tuple(j for j in range(m_cnt) if j != i and (mm & cmasks[j])))
        links = tuple(links_list)

        if score_cache is not None:
            ckey = (placed_mask, links)
            hit = score_cache.get(ckey)
            if hit is not None:
                return hit

        bench = self.benchmark_profile(round_num, horizon)
        prof = self._compute_profile_core(
            cfgs,
            quals,
            links,
            monster_id,
            round_num,
            horizon=horizon,
            incoming_hits_per_sec=bench.outgoing_hits_per_sec,
            enemy_poison_avg=0.50 * bench.poison_stacks_total,
            enemy_debuff_pressure=bench.poison_stacks_total + bench.enemy_vuln + bench.enemy_weak,
        )
        if prof.global_def_delta != 0.0 or prof.global_atk_delta != 0.0:
            atk_ratio = max(0.5, (bench.atk + prof.global_atk_delta) / max(1.0, bench.atk))
            bench_adj = CombatProfile(
                **{
                    **bench.__dict__,
                    "defense": max(0.0, bench.defense + prof.global_def_delta),
                    "atk": max(10.0, bench.atk + prof.global_atk_delta),
                    "direct_raw_dps": bench.direct_raw_dps * atk_ratio,
                }
            )
        else:
            bench_adj = bench

        m = self._resolve_fight(prof, bench_adj)
        combat_score = 1000.0 * m.win_ratio
        rem_rounds = max(0, 12 - round_num)
        econ_bonus = (prof.gold_per_round * rem_rounds * 6.0) if include_economy else 0.0
        syn_bonus = prof.useful_links * 2.5 + prof.hub_links * 3.0 + prof.mutual_links * 2.5
        total_score = combat_score + econ_bonus + syn_bonus
        if score_cache is not None:
            score_cache[ckey] = total_score
        return total_score

    def _resolve_fight(self, pa: CombatProfile, pb: CombatProfile) -> MatchupResult:
        """Compute analytical TTK and win ratio between two CombatProfiles A vs B."""
        T = pa.horizon

        def side_output(att: CombatProfile, dfd: CombatProfile) -> Tuple[float, float]:
            """Return (eff_dps_on_dfd, lifesteal_heal_per_sec_for_att)."""
            # Attacker's own gain buffs partially reduced by defender's strip/steal
            att_gains = att.self_dmg_up + att.self_dmg_red + att.self_lifesteal + att.thorns_avg_stacks
            strip_frac = min(0.55, 0.50 * (dfd.enemy_gain_remove + dfd.enemy_gain_steal) / max(1.0, att_gains))
            att_dmg_up = att.self_dmg_up * (1.0 - strip_frac)
            att_lifesteal = att.self_lifesteal * (1.0 - strip_frac)

            # Defender's debuff purge reduces attacker's applied debuffs & poison
            tot_deb = att.poison_stacks_total + att.enemy_vuln + att.enemy_weak + att.enemy_disease
            purge_frac = min(0.75, dfd.self_debuff_purge / max(1.0, tot_deb))
            eff_poison = att.poison_stacks_total * (1.0 - purge_frac)
            eff_vuln = att.enemy_vuln * (1.0 - purge_frac)
            eff_weak_on_att = dfd.enemy_weak * (1.0 - min(0.75, att.self_debuff_purge / max(1.0, dfd.poison_stacks_total + dfd.enemy_vuln + dfd.enemy_weak + 1.0)))

            # Defender's gain buffs reduced by attacker's strip/steal
            dfd_gains = dfd.self_dmg_up + dfd.self_dmg_red + dfd.self_lifesteal + dfd.thorns_avg_stacks
            dfd_strip = min(0.55, 0.50 * (att.enemy_gain_remove + att.enemy_gain_steal) / max(1.0, dfd_gains))
            dfd_dmg_red = dfd.self_dmg_red * (1.0 - dfd_strip)

            # 延滞 slows attacker's direct hits/attacks slightly
            slow_mult = 1.0 - REACTION_3_SLOW * dfd.r3_uptime

            # Damage dealt & taken multipliers (1% per stack)
            dealt_mult = _clamp_mult(1.0 + 0.01 * (att_dmg_up - att.self_weak - eff_weak_on_att))
            taken_mult = _clamp_mult(1.0 + 0.01 * (eff_vuln + dfd.self_vuln - dfd_dmg_red))
            reaction_mult = (1.0 + REACTION_2_BONUS * att.r2_uptime) * (1.0 + REACTION_6_BONUS * att.r6_uptime)

            def_mit = _def_mitigation(dfd.defense)
            mitigated_dps = att.direct_raw_dps * slow_mult * dealt_mult * taken_mult * reaction_mult * def_mit

            # True damage (Poison average stacks = 0.5 * total_stacks * 1 dmg/s * 浊燃 boost; Thorns; Flat)
            poison_dps = 0.50 * eff_poison * att.poison_uptime_mult
            dfd_hits_s = dfd.outgoing_hits_per_sec * (1.0 - REACTION_3_SLOW * att.r3_uptime)
            thorns_dps = att.thorns_avg_stacks * (1.0 - strip_frac) * dfd_hits_s
            true_dps = att.flat_true_dps * reaction_mult + poison_dps + thorns_dps

            total_dps = max(1.0, mitigated_dps + true_dps)
            # Lifesteal heals from damage dealt, reduced by defender's disease on attacker
            disease_on_att = dfd.enemy_disease * (1.0 - min(0.75, att.self_debuff_purge / max(1.0, dfd.enemy_disease + dfd.poison_stacks_total + 1.0)))
            heal_mult = _clamp_mult(1.0 - 0.01 * disease_on_att, 0.15, 1.0)
            ls_hps = total_dps * (0.01 * att_lifesteal) * heal_mult
            return total_dps, ls_hps

        a_dps, a_ls_hps = side_output(pa, pb)
        b_dps, b_ls_hps = side_output(pb, pa)

        # Effective HP = MaxHP + direct heals (modified by disease) + lifesteal heals over fight
        a_disease = pb.enemy_disease * (1.0 - min(0.75, pa.self_debuff_purge / max(1.0, pb.enemy_disease + pb.poison_stacks_total + 1.0)))
        b_disease = pa.enemy_disease * (1.0 - min(0.75, pb.self_debuff_purge / max(1.0, pa.enemy_disease + pa.poison_stacks_total + 1.0)))
        a_heal_mult = _clamp_mult(1.0 - 0.01 * a_disease, 0.15, 1.0)
        b_heal_mult = _clamp_mult(1.0 - 0.01 * b_disease, 0.15, 1.0)

        # Estimate fight length iteratively (1 step) to bound lifesteal & direct heal properly
        a_base_ehp = pa.max_hp + pa.direct_heal_total * a_heal_mult
        b_base_ehp = pb.max_hp + pb.direct_heal_total * b_heal_mult
        est_t = min(55.0, max(12.0, min(b_base_ehp / a_dps, a_base_ehp / b_dps)))

        # Cap net lifesteal at 75% of incoming DPS so infinite stall doesn't explode
        a_eff_hp = a_base_ehp + min(a_ls_hps, 0.75 * b_dps) * est_t
        b_eff_hp = b_base_ehp + min(b_ls_hps, 0.75 * a_dps) * est_t

        ttk_a = b_eff_hp / a_dps
        ttk_b = a_eff_hp / b_dps
        win_ratio = ttk_b / max(0.1, ttk_a)
        rem_pct = (1.0 - ttk_a / max(0.1, ttk_b)) if win_ratio >= 1.0 else -(1.0 - ttk_b / max(0.1, ttk_a))

        return MatchupResult(
            score_a=1000.0 * win_ratio,
            win_ratio=win_ratio,
            predicted_winner="A" if win_ratio >= 1.0 else "B",
            ttk_a_kills_b=ttk_a,
            ttk_b_kills_a=ttk_b,
            a_remaining_hp_pct=rem_pct,
            a_eff_dps=a_dps,
            b_eff_dps=b_dps,
            a_eff_hp=a_eff_hp,
            b_eff_hp=b_eff_hp,
            profile_a=pa,
            profile_b=pb,
        )

    def evaluate_matchup(
        self,
        layout_a: BoardLayout,
        monster_a: str,
        layout_b: BoardLayout,
        monster_b: str,
        round_num: int,
        horizon: float = DEFAULT_HORIZON,
    ) -> MatchupResult:
        """Head-to-head evaluation between board A and board B (with M04 global effects & exact hit rates)."""
        # First pass to read M04 global shifts & hit rates
        pa0 = self.compute_profile(layout_a, monster_a, round_num, horizon)
        pb0 = self.compute_profile(layout_b, monster_b, round_num, horizon)

        # Second pass with cross-side hit rate, poison avg, and M04 global shifts
        pa = self.compute_profile(
            layout_a,
            monster_a,
            round_num,
            horizon,
            incoming_hits_per_sec=pb0.outgoing_hits_per_sec,
            enemy_poison_avg=0.50 * pb0.poison_stacks_total,
            enemy_debuff_pressure=pb0.poison_stacks_total + pb0.enemy_vuln + pb0.enemy_weak,
            extra_global_def=pb0.global_def_delta,
            extra_global_atk=pb0.global_atk_delta,
        )
        pb = self.compute_profile(
            layout_b,
            monster_b,
            round_num,
            horizon,
            incoming_hits_per_sec=pa0.outgoing_hits_per_sec,
            enemy_poison_avg=0.50 * pa0.poison_stacks_total,
            enemy_debuff_pressure=pa0.poison_stacks_total + pa0.enemy_vuln + pa0.enemy_weak,
            extra_global_def=pa0.global_def_delta,
            extra_global_atk=pa0.global_atk_delta,
        )
        return self._resolve_fight(pa, pb)

    def benchmark_profile(self, round_num: int, horizon: float = DEFAULT_HORIZON) -> CombatProfile:
        """Average combat profile of all PVE opponents at `round_num` (cached for fast solver scoring)."""
        key = max(1, min(12, round_num))
        if key in self._bench_cache:
            return self._bench_cache[key]

        presets = self.gd.pve_presets_for_round(key)
        rows, cols = self.gd.board_dims_for_round(key)
        profs: List[CombatProfile] = []
        for pv in presets:
            placed = [
                PlacedItem(it.item_id, it.quality, it.anchor_x, it.anchor_y, it.rotation)
                for it in pv.items
            ]
            lay = build_board_layout(self.gd, placed, rows, cols, self.geom)
            profs.append(self.compute_profile(lay, pv.monster_id, key, horizon))

        if not profs:
            # Fallback generic enemy
            m = self.gd.monsters["Monster_1"]
            prof = self.compute_profile(BoardLayout(rows, cols, []), m.monster_id, key, horizon)
            self._bench_cache[key] = prof
            return prof

        k = float(len(profs))
        avg = CombatProfile(
            monster_id="Benchmark",
            round_num=key,
            horizon=horizon,
            trait_active=False,
            max_hp=sum(p.max_hp for p in profs) / k,
            atk=sum(p.atk for p in profs) / k,
            defense=sum(p.defense for p in profs) / k,
            crit_rate=sum(p.crit_rate for p in profs) / k,
            crit_dmg_bonus=sum(p.crit_dmg_bonus for p in profs) / k,
            global_def_delta=0.0,
            global_atk_delta=0.0,
            direct_raw_dps=sum(p.direct_raw_dps for p in profs) / k,
            flat_true_dps=sum(p.flat_true_dps for p in profs) / k,
            poison_stacks_total=sum(p.poison_stacks_total for p in profs) / k,
            poison_uptime_mult=sum(p.poison_uptime_mult for p in profs) / k,
            thorns_avg_stacks=sum(p.thorns_avg_stacks for p in profs) / k,
            outgoing_hits_per_sec=sum(p.outgoing_hits_per_sec for p in profs) / k,
            self_dmg_up=sum(p.self_dmg_up for p in profs) / k,
            self_dmg_red=sum(p.self_dmg_red for p in profs) / k,
            self_lifesteal=sum(p.self_lifesteal for p in profs) / k,
            self_weak=sum(p.self_weak for p in profs) / k,
            self_vuln=sum(p.self_vuln for p in profs) / k,
            enemy_vuln=sum(p.enemy_vuln for p in profs) / k,
            enemy_weak=sum(p.enemy_weak for p in profs) / k,
            enemy_disease=sum(p.enemy_disease for p in profs) / k,
            r2_uptime=sum(p.r2_uptime for p in profs) / k,
            r3_uptime=sum(p.r3_uptime for p in profs) / k,
            r5_uptime=sum(p.r5_uptime for p in profs) / k,
            r6_uptime=sum(p.r6_uptime for p in profs) / k,
            direct_heal_total=sum(p.direct_heal_total for p in profs) / k,
            self_debuff_purge=sum(p.self_debuff_purge for p in profs) / k,
            enemy_gain_remove=sum(p.enemy_gain_remove for p in profs) / k,
            enemy_gain_steal=sum(p.enemy_gain_steal for p in profs) / k,
            gold_per_round=0,
        )
        self._bench_cache[key] = avg
        return avg

    def evaluate_board(
        self,
        layout: BoardLayout,
        monster_id: str,
        round_num: int,
        include_economy: bool = True,
        horizon: float = DEFAULT_HORIZON,
    ) -> EvaluationReport:
        """Evaluate a board against the round's calibrated benchmark opponent."""
        bench = self.benchmark_profile(round_num, horizon)
        prof = self.compute_profile(
            layout,
            monster_id,
            round_num,
            horizon,
            incoming_hits_per_sec=bench.outgoing_hits_per_sec,
            enemy_poison_avg=0.50 * bench.poison_stacks_total,
            enemy_debuff_pressure=bench.poison_stacks_total + bench.enemy_vuln + bench.enemy_weak,
        )
        # Apply our M04 global conversion to the benchmark copy if present
        if prof.global_def_delta != 0.0 or prof.global_atk_delta != 0.0:
            atk_ratio = max(0.5, (bench.atk + prof.global_atk_delta) / max(1.0, bench.atk))
            bench_adj = CombatProfile(
                **{
                    **bench.__dict__,
                    "defense": max(0.0, bench.defense + prof.global_def_delta),
                    "atk": max(10.0, bench.atk + prof.global_atk_delta),
                    "direct_raw_dps": bench.direct_raw_dps * atk_ratio,
                }
            )
        else:
            bench_adj = bench

        m = self._resolve_fight(prof, bench_adj)
        combat_score = 1000.0 * m.win_ratio

        # Economy value (G27 沉甸的钱包: valuable in early/mid rounds, zero on final round 12)
        rem_rounds = max(0, 12 - round_num)
        econ_bonus = (prof.gold_per_round * rem_rounds * 6.0) if include_economy else 0.0

        # Link-web synergy tiebreaker: rewards true effective links, shared multi-item hubs, and mutual webs
        # over isolated 2-item pairs (bounded cleanly so real combat win_ratio always dominates).
        syn_bonus = prof.useful_links * 2.5 + prof.hub_links * 3.0 + prof.mutual_links * 2.5
        total_score = combat_score + econ_bonus + syn_bonus

        notes = []
        if not layout.is_valid:
            total_score -= 1e6
            notes.append("INVALID_LAYOUT")
        if prof.trait_active:
            mon = self.gd.monsters[prof.monster_id]
            notes.append(f"特性激活({mon.trait_item_type}>={mon.trait_item_amount}, +10%基础属性)")

        return EvaluationReport(
            score=total_score,
            win_ratio=m.win_ratio,
            combat_score=combat_score,
            economy_bonus=econ_bonus,
            synergy_bonus=syn_bonus,
            ttk_self_kills_bench=m.ttk_a_kills_b,
            ttk_bench_kills_self=m.ttk_b_kills_a,
            eff_dps=m.a_eff_dps,
            eff_hp=m.a_eff_hp,
            profile=prof,
            notes=notes,
        )
