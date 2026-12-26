"""Meta Build Finder ('哪套配装最强') for StowageTussle (异象竞逐).

Discovers, optimizes, and tournament-ranks the strongest legally obtainable builds
for each of the 3 Monsters (分解者 / 空铠甲 / 棉绒绒) under realistic round & gold budgets,
evaluated head-to-head against each other AND against the L8–L11 PVE boss gauntlet.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .data import (
    GameData,
    INT_TO_QUALITY,
    QUALITY_CN,
    QUALITY_TO_INT,
    normalize_item_id,
    normalize_monster_id,
)
from .evaluator import BoardEvaluator, EvaluationReport
from .geometry import BoardLayout, GeometryCache, PlacedItem, build_board_layout
from .solver import BoardSolver, ItemSpec, SolveResult


@dataclass
class MetaBuild:
    name: str
    monster_id: str
    round_num: int
    budget_used: int
    items: List[ItemSpec]
    solve_result: SolveResult
    pve_avg_win_ratio: float = 0.0
    pve_wins: int = 0
    pve_total: int = 0
    meta_avg_win_ratio: float = 0.0
    meta_wins: int = 0
    meta_total: int = 0
    core_items: List[str] = field(default_factory=list)


# Legal curated archetype templates per monster (verified against DT_StowageTussleItemRandomPool)
# Used as seeds for evolutionary refinement + direct comparison
ARCHETYPE_SEEDS: Dict[str, List[Tuple[str, List[Tuple[str, str]]]]] = {
    "Monster_1": [
        (
            "分解者·射线爆破流(D04+D01+G03+G05+G22)",
            [
                ("D04", "ORANGE"), ("D01", "ORANGE"), ("G03", "ORANGE"), ("G04", "PURPLE"),
                ("G05", "PURPLE"), ("G22", "PURPLE"), ("D02", "PURPLE"), ("G07", "PURPLE"),
                ("G08", "PURPLE"), ("G01", "BLUE"), ("H14", "BLUE"), ("G09", "PURPLE"),
            ],
        ),
        (
            "分解者·剧毒浊燃金月流(G12+D01+D02+D03+D05+H18)",
            [
                ("D01", "ORANGE"), ("D02", "ORANGE"), ("D03", "ORANGE"), ("D05", "PURPLE"),
                ("G12", "PURPLE"), ("H18", "PURPLE"), ("G01", "PURPLE"), ("G07", "PURPLE"),
                ("G08", "PURPLE"), ("G05", "PURPLE"), ("G13", "BLUE"), ("G09", "BLUE"),
            ],
        ),
        (
            "分解者·创生美食机枪流(G01+H02+H03+D02+D04)",
            [
                ("D04", "ORANGE"), ("D01", "PURPLE"), ("G01", "ORANGE"), ("H02", "ORANGE"),
                ("H03", "ORANGE"), ("D02", "PURPLE"), ("G07", "PURPLE"), ("G08", "PURPLE"),
                ("G03", "PURPLE"), ("G05", "PURPLE"), ("G30", "BLUE"), ("H06", "BLUE"),
            ],
        ),
        (
            "分解者·毒伤双核减伤流(D01+D04+G12+G10+G19)",
            [
                ("D01", "ORANGE"), ("D04", "ORANGE"), ("D02", "PURPLE"), ("D03", "PURPLE"),
                ("G12", "BLUE"), ("G03", "PURPLE"), ("G05", "PURPLE"), ("G07", "PURPLE"),
                ("G08", "PURPLE"), ("G10", "PURPLE"), ("G19", "PURPLE"), ("G09", "BLUE"),
            ],
        ),
    ],
    "Monster_2": [
        (
            "空铠甲·破甲处刑爆发流(K01+K05+K02+K04+G03+G05)",
            [
                ("K01", "ORANGE"), ("K05", "ORANGE"), ("K02", "ORANGE"), ("K03", "PURPLE"),
                ("K04", "PURPLE"), ("G03", "ORANGE"), ("G04", "PURPLE"), ("G05", "PURPLE"),
                ("G10", "PURPLE"), ("G19", "PURPLE"), ("G21", "PURPLE"), ("G17", "BLUE"),
            ],
        ),
        (
            "空铠甲·不死荆棘铁处女流(K02+K01+K03+G20+G29+G15)",
            [
                ("K02", "ORANGE"), ("K01", "ORANGE"), ("K03", "ORANGE"), ("K04", "ORANGE"),
                ("G20", "ORANGE"), ("G29", "PURPLE"), ("G10", "PURPLE"), ("G19", "PURPLE"),
                ("G15", "PURPLE"), ("G26", "PURPLE"), ("G34", "PURPLE"), ("G05", "BLUE"),
            ],
        ),
        (
            "空铠甲·黯星覆纹反击流(K01+K05+H12+H13+H16+H17)",
            [
                ("K01", "ORANGE"), ("K05", "ORANGE"), ("K03", "PURPLE"), ("K04", "PURPLE"),
                ("H12", "PURPLE"), ("H13", "PURPLE"), ("H16", "PURPLE"), ("H17", "PURPLE"),
                ("G03", "PURPLE"), ("G05", "PURPLE"), ("G10", "PURPLE"), ("G19", "PURPLE"),
            ],
        ),
        (
            "空铠甲·护盾疾速连携流(K01+K03+K04+G05+G07+G29+G02)",
            [
                ("K01", "ORANGE"), ("K03", "ORANGE"), ("K04", "ORANGE"), ("G05", "ORANGE"),
                ("G07", "PURPLE"), ("G29", "PURPLE"), ("G02", "PURPLE"), ("G03", "PURPLE"),
                ("G04", "PURPLE"), ("G19", "PURPLE"), ("G21", "PURPLE"), ("K02", "BLUE"),
            ],
        ),
        (
            "空铠甲·破甲创生爆发流(K01+K05+H04+H05+H01+H06)",
            [
                ("K01", "ORANGE"), ("K05", "ORANGE"), ("H04", "ORANGE"), ("H05", "PURPLE"),
                ("H01", "ORANGE"), ("H06", "PURPLE"), ("G05", "PURPLE"), ("G03", "PURPLE"),
                ("G10", "PURPLE"), ("G19", "PURPLE"), ("K03", "PURPLE"), ("K04", "BLUE"),
            ],
        ),
        (
            "空铠甲·双武器架极限技能流(K01+K05+K02+G03+G04+G31+G02)",
            [
                ("K01", "ORANGE"), ("K05", "ORANGE"), ("K02", "PURPLE"), ("K03", "PURPLE"),
                ("K04", "PURPLE"), ("G03", "ORANGE"), ("G04", "ORANGE"), ("G05", "PURPLE"),
                ("G02", "PURPLE"), ("G31", "PURPLE"), ("G19", "PURPLE"), ("G21", "BLUE"),
            ],
        ),
    ],
    "Monster_3": [
        (
            "棉绒绒·破甲双技暴击秒杀流(M01+M02+M04+G03+G04+G05)",
            [
                ("M01", "ORANGE"), ("M02", "ORANGE"), ("M04", "ORANGE"), ("G03", "ORANGE"),
                ("G04", "ORANGE"), ("G05", "ORANGE"), ("G02", "PURPLE"), ("G23", "PURPLE"),
                ("M06", "PURPLE"), ("G33", "PURPLE"), ("G09", "BLUE"), ("G10", "BLUE"),
            ],
        ),
        (
            "棉绒绒·药柜无限药剂吸血流(M01+M02+G28+M06+G33+G34+G09)",
            [
                ("M01", "ORANGE"), ("M02", "ORANGE"), ("G28", "ORANGE"), ("M06", "ORANGE"),
                ("G33", "ORANGE"), ("G34", "PURPLE"), ("G09", "PURPLE"), ("G05", "PURPLE"),
                ("G04", "PURPLE"), ("G25", "PURPLE"), ("M04", "BLUE"), ("G03", "PURPLE"),
            ],
        ),
        (
            "棉绒绒·创生叠层爆破流(M01+M02+H04+H05+H01+H06+M05)",
            [
                ("M01", "ORANGE"), ("M02", "ORANGE"), ("H04", "ORANGE"), ("H05", "PURPLE"),
                ("H01", "ORANGE"), ("H06", "PURPLE"), ("M05", "PURPLE"), ("M06", "PURPLE"),
                ("G05", "PURPLE"), ("G04", "PURPLE"), ("G33", "BLUE"), ("G18", "BLUE"),
            ],
        ),
        (
            "棉绒绒·覆纹浸染高频碎甲流(M02+M01+H12+H13+H14+H15+M04)",
            [
                ("M02", "ORANGE"), ("M01", "ORANGE"), ("M04", "PURPLE"), ("H12", "PURPLE"),
                ("H13", "PURPLE"), ("H14", "PURPLE"), ("H15", "PURPLE"), ("G04", "PURPLE"),
                ("G05", "PURPLE"), ("M06", "PURPLE"), ("G09", "PURPLE"), ("G33", "BLUE"),
            ],
        ),
    ],
}


def legal_pool_items(gd: GameData, monster_id: str, up_to_round: int = 12) -> List[str]:
    """Return all short item IDs legally obtainable by `monster_id` across rounds 1..up_to_round."""
    mid = normalize_monster_id(monster_id)
    mon = gd.monsters[mid]
    allowed = set()
    for b in mon.birth_items:
        allowed.add(b.item_id)
    for lst in mon.round_must_items.values():
        for it in lst:
            allowed.add(it.item_id)
    for lst in mon.round_free_items.values():
        for it in lst:
            allowed.add(it.item_id)
    for rnd in range(1, up_to_round + 1):
        pool = gd.shop_pool_for(mid, rnd)
        if pool:
            allowed.update(pool.item_weights.keys())
    return sorted(allowed)


def build_cost(gd: GameData, items: Sequence[ItemSpec]) -> int:
    return sum(int(gd.items[sp.item_id].price.get(sp.quality, 0)) for sp in items)


def fit_to_budget(gd: GameData, specs: Sequence[ItemSpec], budget: int, allowed: set[str]) -> List[ItemSpec]:
    """Filter to legal monster pool items and downgrade/trim to stay within gold budget & 35 cells."""
    cur = [sp for sp in specs if sp.item_id in allowed]
    # First trim area if > 35
    while sum(gd.shapes[gd.items[sp.item_id].shape_id].area for sp in cur) > 35 and cur:
        cur.pop()
    # Downgrade non-core items from back until within budget
    guard = 0
    while build_cost(gd, cur) > budget and guard < 100:
        guard += 1
        downgraded = False
        # Prefer downgrading lower-priority (later in list) items first
        for idx in range(len(cur) - 1, -1, -1):
            sp = cur[idx]
            qi = QUALITY_TO_INT[sp.quality]
            if qi > 1:  # downgrade down to GREEN before dropping
                cur[idx] = ItemSpec(sp.item_id, INT_TO_QUALITY[qi - 1])
                downgraded = True
                break
        if not downgraded:
            for idx in range(len(cur) - 1, -1, -1):
                qi = QUALITY_TO_INT[cur[idx].quality]
                if qi > 0:
                    cur[idx] = ItemSpec(cur[idx].item_id, INT_TO_QUALITY[qi - 1])
                    downgraded = True
                    break
        if not downgraded and cur:
            cur.pop()
    return cur


class MetaBuildFinder:
    """Finds and ranks the strongest legal builds per monster via evolutionary search + tournament."""

    def __init__(
        self,
        gd: GameData,
        solver: Optional[BoardSolver] = None,
        evaluator: Optional[BoardEvaluator] = None,
        geom: Optional[GeometryCache] = None,
    ) -> None:
        self.gd = gd
        self.geom = geom or (solver.geom if solver else (evaluator.geom if evaluator else GeometryCache(gd)))
        self.ev = evaluator or (solver.ev if solver else BoardEvaluator(gd, self.geom))
        self.solver = solver or BoardSolver(gd, self.ev, self.geom)

    def _evolve_build(
        self,
        seed_items: Sequence[ItemSpec],
        monster_id: str,
        round_num: int,
        budget: int,
        allowed_list: Sequence[str],
        generations: int = 18,
        seed: int = 7,
    ) -> Tuple[List[ItemSpec], SolveResult]:
        """Evolutionary hill-climbing over item composition (add/drop/upgrade/swap within budget & 35 cells)."""
        rng = random.Random(seed)
        rows, cols = self.gd.board_dims_for_round(round_num)
        max_cells = rows * cols
        allowed_set = set(allowed_list)

        cur_items = fit_to_budget(self.gd, seed_items, budget, allowed_set)
        cur_sr = self.solver.solve(cur_items, monster_id, round_num, rows, cols, include_economy=False, mode="fast", seed=seed)
        best_items = list(cur_items)
        best_sr = cur_sr

        for gen in range(generations):
            cand = list(best_items)
            op = rng.random()
            cur_cost = build_cost(self.gd, cand)
            cur_area = sum(self.gd.shapes[self.gd.items[s.item_id].shape_id].area for s in cand)

            if op < 0.35 and cand:
                # Upgrade one item (+1 quality) if affordable (or swap downgrade another)
                idx = rng.randrange(len(cand))
                sp = cand[idx]
                qi = QUALITY_TO_INT[sp.quality]
                if qi < 4:
                    nq = INT_TO_QUALITY[qi + 1]
                    delta = self.gd.items[sp.item_id].price[nq] - self.gd.items[sp.item_id].price[sp.quality]
                    if cur_cost + delta <= budget:
                        cand[idx] = ItemSpec(sp.item_id, nq)
                    elif len(cand) >= 2:
                        # Downgrade a different item to fund the upgrade
                        j = rng.randrange(len(cand))
                        if j != idx and QUALITY_TO_INT[cand[j].quality] > 0:
                            dj = QUALITY_TO_INT[cand[j].quality] - 1
                            cand[idx] = ItemSpec(sp.item_id, nq)
                            cand[j] = ItemSpec(cand[j].item_id, INT_TO_QUALITY[dj])
                            if build_cost(self.gd, cand) > budget:
                                continue
                        else:
                            continue
                else:
                    continue
            elif op < 0.70 and cand:
                # Replace one item with a different legal item of affordable quality
                idx = rng.randrange(len(cand))
                old = cand[idx]
                old_area = self.gd.shapes[self.gd.items[old.item_id].shape_id].area
                old_cost = self.gd.items[old.item_id].price[old.quality]
                new_iid = rng.choice(allowed_list)
                # Enforce distinct item_ids in realistic endgame builds (copies merge up to Orange; 2x Orange is unrealistic)
                if any(s.item_id == new_iid for s in cand):
                    continue
                new_area = self.gd.shapes[self.gd.items[new_iid].shape_id].area
                if cur_area - old_area + new_area > max_cells:
                    continue
                rem_budget = budget - (cur_cost - old_cost)
                # Pick highest quality fitting rem_budget (prefer BLUE..ORANGE)
                chosen_q = None
                for q in ("ORANGE", "PURPLE", "BLUE", "GREEN", "WHITE"):
                    if self.gd.items[new_iid].price[q] <= rem_budget:
                        chosen_q = q
                        break
                if chosen_q is None:
                    continue
                cand[idx] = ItemSpec(new_iid, chosen_q)
            else:
                # Add a new item if cells & budget remain
                rem_cells = max_cells - cur_area
                rem_budget = budget - cur_cost
                existing_ids = {s.item_id for s in cand}
                fits = [
                    iid for iid in allowed_list
                    if iid not in existing_ids
                    and self.gd.shapes[self.gd.items[iid].shape_id].area <= rem_cells
                    and self.gd.items[iid].price["WHITE"] <= rem_budget
                ]
                if not fits:
                    continue
                new_iid = rng.choice(fits)
                chosen_q = "WHITE"
                for q in ("ORANGE", "PURPLE", "BLUE", "GREEN", "WHITE"):
                    if self.gd.items[new_iid].price[q] <= rem_budget:
                        chosen_q = q
                        break
                cand.append(ItemSpec(new_iid, chosen_q))

            sr = self.solver.solve(
                cand, monster_id, round_num, rows, cols, include_economy=False, mode="fast", seed=seed + gen + 1
            )
            # Only keep placed items (drop dead unplaced items)
            if sr.report.score > best_sr.report.score + 0.5:
                best_items = [ItemSpec(p.item_id, p.quality) for p in sr.layout.placements]
                best_sr = sr

        # Final deep layout solve on evolved best composition
        final_sr = self.solver.solve(
            best_items,
            monster_id,
            round_num,
            rows,
            cols,
            include_economy=False,
            mode="standard",
            seed=seed,
            initial_layout=best_sr.layout.placements,
        )
        final_items = [ItemSpec(p.item_id, p.quality) for p in final_sr.layout.placements]
        return final_items, final_sr

    def find_meta_builds(
        self,
        monsters: Sequence[str] = ("Monster_1", "Monster_2", "Monster_3"),
        round_num: int = 10,
        budget: int = 320,
        evolve_steps: int = 20,
    ) -> List[MetaBuild]:
        """Discover, refine, and cross-tournament rank the strongest builds across specified monsters."""
        rows, cols = self.gd.board_dims_for_round(round_num)
        builds: List[MetaBuild] = []

        for mid_raw in monsters:
            mid = normalize_monster_id(mid_raw)
            allowed = legal_pool_items(self.gd, mid, up_to_round=round_num)
            allowed_set = set(allowed)

            for s_idx, (arch_name, seed_pairs) in enumerate(ARCHETYPE_SEEDS.get(mid, [])):
                seed_specs = [ItemSpec(iid, q) for iid, q in seed_pairs]
                seed_specs = fit_to_budget(self.gd, seed_specs, budget, allowed_set)
                if evolve_steps > 0:
                    opt_items, opt_sr = self._evolve_build(
                        seed_specs, mid, round_num, budget, allowed, generations=evolve_steps, seed=100 + s_idx * 17
                    )
                else:
                    opt_sr = self.solver.solve(
                        seed_specs, mid, round_num, rows, cols, include_economy=False, mode="standard", seed=100 + s_idx
                    )
                    opt_items = [ItemSpec(p.item_id, p.quality) for p in opt_sr.layout.placements]

                # Identify core items (skills + highest-quality furniture/equipment)
                core = [
                    sp.item_id
                    for sp in sorted(
                        opt_items,
                        key=lambda s: (
                            0 if self.gd.items[s.item_id].item_type == "Skill" else 1,
                            -QUALITY_TO_INT[s.quality],
                            -self.gd.items[s.item_id].price[s.quality],
                        ),
                    )[:6]
                ]
                builds.append(
                    MetaBuild(
                        name=arch_name,
                        monster_id=mid,
                        round_num=round_num,
                        budget_used=build_cost(self.gd, opt_items),
                        items=opt_items,
                        solve_result=opt_sr,
                        core_items=core,
                    )
                )

        # Evaluate every build against the round's PVE boss gauntlet
        pve_lvl = max(0, min(11, round_num - 1))
        pve_opps = [p for p in self.gd.pve_presets.values() if p.level == pve_lvl]
        pve_layouts = [
            (
                pv,
                build_board_layout(
                    self.gd,
                    [PlacedItem(i.item_id, i.quality, i.anchor_x, i.anchor_y, i.rotation) for i in pv.items],
                    rows,
                    cols,
                    self.geom,
                ),
            )
            for pv in pve_opps
        ]

        for b in builds:
            wrs = []
            wins = 0
            for pv, pv_lay in pve_layouts:
                m = self.ev.evaluate_matchup(b.solve_result.layout, b.monster_id, pv_lay, pv.monster_id, round_num)
                wrs.append(m.win_ratio)
                if m.predicted_winner == "A":
                    wins += 1
            b.pve_avg_win_ratio = sum(wrs) / max(1, len(wrs))
            b.pve_wins = wins
            b.pve_total = len(pve_layouts)

        # Round-robin PVP tournament among all discovered builds
        for i, ba in enumerate(builds):
            wrs = []
            wins = 0
            for j, bb in enumerate(builds):
                if i == j:
                    continue
                m = self.ev.evaluate_matchup(
                    ba.solve_result.layout, ba.monster_id, bb.solve_result.layout, bb.monster_id, round_num
                )
                wrs.append(m.win_ratio)
                if m.predicted_winner == "A":
                    wins += 1
            ba.meta_avg_win_ratio = sum(wrs) / max(1, len(wrs))
            ba.meta_wins = wins
            ba.meta_total = max(0, len(builds) - 1)

        builds.sort(key=lambda b: -(0.65 * b.meta_avg_win_ratio + 0.35 * b.pve_avg_win_ratio))
        return builds
