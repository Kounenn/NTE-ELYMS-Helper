"""Shop purchase, 1+1 merge upgrade, sell, and refresh EV decision engine for StowageTussle."""

from __future__ import annotations

import itertools
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .data import (
    GameData,
    INT_TO_QUALITY,
    QUALITY_CN,
    QUALITY_TO_INT,
    normalize_item_id,
    normalize_monster_id,
    normalize_quality,
)
from .evaluator import BoardEvaluator, EvaluationReport
from .geometry import BoardLayout, GeometryCache, PlacedItem, build_board_layout
from .solver import BoardSolver, ItemSpec, SolveResult

# Curated, tournament-verified archetypes per monster (100% legal in pool, accurately named!)
DYNAMIC_ARCHETYPES: Dict[str, List[Tuple[str, Tuple[str, ...]]]] = {
    "Monster_1": [
        ("分解射线暴击流", ("D04", "D01", "G03", "G04", "G05", "G22")),
        ("剧毒浊燃金月流", ("D01", "D02", "D03", "D05", "G12", "H18")),
        ("创生美食机枪流", ("D04", "G01", "H02", "H03", "D02", "G07", "G08")),
        ("毒伤减伤续航流", ("D01", "D04", "G12", "G10", "G19", "G13")),
    ],
    "Monster_2": [
        ("破甲处刑爆发流", ("K01", "K05", "K02", "G03", "G04", "G05")),
        ("不死荆棘铁处女流", ("K02", "K01", "K03", "K04", "G20", "G29")),
        ("黯星覆纹反击流", ("K01", "K05", "H12", "H13", "H16", "H17")),
        ("护盾疾速连携流", ("K01", "K03", "K04", "G05", "G07", "G29", "G02")),
        ("破甲创生爆发流", ("K01", "K05", "H04", "H05", "H01", "H06")),
    ],
    "Monster_3": [
        ("创生叠层爆破流", ("M01", "M02", "H04", "H05", "H01", "H06", "M05")),
        ("破甲双技暴击流", ("M01", "M02", "M04", "G03", "G04", "G05")),
        ("药柜无限吸血流", ("M01", "M02", "G28", "M06", "G33", "G34", "G09")),
        ("覆纹浸染碎甲流", ("M02", "M01", "H12", "H13", "H14", "H15", "M04")),
    ],
}

VALID_ECONOMY_MODES = ("smart", "balanced", "spend_all")


@dataclass(frozen=True)
class ShopOffer:
    slot: int
    item_id: str
    quality: str
    sold: bool = False
    is_free: bool = False
    price_override: Optional[int] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "item_id", normalize_item_id(self.item_id))
        object.__setattr__(self, "quality", normalize_quality(self.quality))

    def cost(self, gd: GameData) -> int:
        if self.is_free:
            return 0
        if self.price_override is not None:
            return self.price_override
        return int(gd.items[self.item_id].price.get(self.quality, 0))


def apply_merges(items: Sequence[ItemSpec]) -> Tuple[List[ItemSpec], List[Tuple[str, str, str]]]:
    """Apply cascading 1+1 identical-item merges: 2x (id, q) -> 1x (id, q+1) up to ORANGE.

    Returns (resulting_items, merge_log[(item_id, from_q, to_q)]).
    """
    counts: Dict[Tuple[str, int], int] = Counter()
    for sp in items:
        counts[(sp.item_id, QUALITY_TO_INT[sp.quality])] += 1

    merges: List[Tuple[str, str, str]] = []
    changed = True
    while changed:
        changed = False
        for (iid, qi) in sorted(list(counts.keys())):
            if qi >= 4:  # ORANGE is max quality
                continue
            c = counts[(iid, qi)]
            if c >= 2:
                pairs = c // 2
                counts[(iid, qi)] = c % 2
                counts[(iid, qi + 1)] += pairs
                for _ in range(pairs):
                    merges.append((iid, INT_TO_QUALITY[qi], INT_TO_QUALITY[qi + 1]))
                changed = True

    out: List[ItemSpec] = []
    for (iid, qi), c in sorted(counts.items(), key=lambda kv: (kv[0][0], -kv[0][1])):
        q = INT_TO_QUALITY[qi]
        for _ in range(c):
            out.append(ItemSpec(iid, q))
    return out, merges


@dataclass
class ActionOption:
    buy_slots: Tuple[int, ...]
    buy_items: Tuple[ShopOffer, ...]
    free_pick: Optional[ShopOffer]
    sell_items: Tuple[ItemSpec, ...]
    merges: Tuple[Tuple[str, str, str], ...]
    gold_spent: int
    gold_gained: int
    gold_left: int
    total_objective: float
    board_score: float
    warehouse_value: float
    gold_reserve_value: float
    score_delta: float
    solve_result: SolveResult


@dataclass
class RefreshAdvice:
    action: str          # 'FREE_REFRESH', 'REFRESH', 'HOLD_GOLD', 'NO_GOLD'
    refresh_cost: int
    expected_gain: float
    threshold_cost: float
    merge_hit_prob: float
    reason: str


@dataclass
class ShopRecommendation:
    monster_id: str
    round_num: int
    starting_gold: int
    baseline_score: float
    best_option: ActionOption
    alternatives: List[ActionOption]
    refresh_advice: RefreshAdvice
    economy_mode: str = "smart"
    pve_min_wr: float = 1.0
    pve_avg_wr: float = 1.0
    gold_reserve_target: int = 0
    active_strategy_label: str = "自动最优"
    active_archetype_name: str = ""
    board_moves_required: int = 0
    lock_slots: Tuple[int, ...] = ()
    lock_reason: str = ""


class ShopAdvisor:
    """Recommends optimal shop purchases, merges, sells, board rearrangements, and refreshes."""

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

    def evaluate_pve_readiness(
        self,
        board: BoardLayout,
        monster_id: str,
        round_num: int,
    ) -> Tuple[float, float, str]:
        """Evaluate current board against all PVE presets for `round_num`.

        Returns (min_win_ratio, avg_win_ratio, worst_preset_id).
        """
        presets = self.gd.pve_presets_for_round(round_num)
        if not presets:
            return 1.25, 1.25, ""
        rows, cols = self.gd.board_dims_for_round(round_num)
        ratios: List[Tuple[float, str]] = []
        for pv in presets:
            pv_items = [
                PlacedItem(i.item_id, i.quality, i.anchor_x, i.anchor_y, i.rotation)
                for i in pv.items
            ]
            en_layout = build_board_layout(self.gd, pv_items, rows, cols, self.geom)
            m = self.ev.evaluate_matchup(board, monster_id, en_layout, pv.monster_id, round_num)
            ratios.append((m.win_ratio, pv.preset_id))
        worst_wr, worst_id = min(ratios, key=lambda x: x[0])
        avg_wr = sum(r for r, _ in ratios) / len(ratios)
        return round(worst_wr, 3), round(avg_wr, 3), worst_id

    def infer_dynamic_archetype(
        self,
        monster_id: str,
        current_items: Sequence[ItemSpec],
        shop_offers: Sequence[ShopOffer] = (),
        round_num: int = 1,
        prev_archetype: Optional[str] = None,
    ) -> Tuple[str, Tuple[str, ...]]:
        """Real-time dynamic strategy pivot with round-aware hysteresis (prevents late-game flip-flopping)."""
        cands = DYNAMIC_ARCHETYPES.get(monster_id) or []
        if not cands:
            return "自动最优", ()
        best_name, best_cores = cands[0]
        best_score = -1.0
        # From R5 onward, ignore unbought random shop rolls so a single stray offer never flips your build!
        shop_weight = 0.35 if round_num <= 4 else 0.0
        stick_mult = 1.45 if round_num >= 5 else (1.22 if round_num >= 3 else 1.10)
        stick_flat = 6.0 if round_num >= 5 else 2.0

        for name, cores in cands:
            cset = set(cores)
            sc = 0.0
            for sp in current_items:
                if sp.item_id in cset:
                    q_w = (1.0 + QUALITY_TO_INT[sp.quality]) ** 1.6
                    t_w = 2.0 if self.gd.items[sp.item_id].item_type == "Skill" else 1.0
                    sc += q_w * t_w
            if shop_weight > 0.0:
                for o in shop_offers:
                    if not o.sold and o.item_id in cset:
                        sc += shop_weight * (1.0 + QUALITY_TO_INT[o.quality])
            if prev_archetype and name == prev_archetype:
                sc = sc * stick_mult + stick_flat
            if sc > best_score:
                best_score = sc
                best_name, best_cores = name, cores
        return best_name, best_cores

    def _gold_reserve_target(self, round_num: int, economy_mode: str, pve_min_wr: float) -> int:
        """Compute ideal gold reserve floor based on pool tier breakpoints (R5 blue/5x7, R7 purple/full pool)."""
        if economy_mode == "spend_all" or round_num >= 10:
            return 0
        if economy_mode == "balanced":
            return 0
        if pve_min_wr < 1.14:
            return 0
        if round_num <= 2:
            return 12
        if round_num == 3:
            return 22
        if round_num == 4:
            return 32  # Enter R5 (5x7 + 60%G/40%B) with ~80G
        if round_num == 5:
            return 18
        if round_num == 6:
            return 30  # Enter R7 (60%B/40%P + full 58-item pool) with ~90G
        if round_num <= 8:
            return 12 if pve_min_wr >= 1.25 else 0
        return 0

    def _gold_value_per_coin(
        self,
        round_num: int,
        economy_mode: str = "smart",
        pve_min_wr: float = 1.0,
    ) -> float:
        """Marginal strategic value of 1 unspent gold coin under the active economy strategy."""
        if economy_mode == "spend_all":
            return 0.0
        if round_num >= 12:
            return 0.0 if economy_mode == "smart" else 0.25
        if round_num >= 10 and economy_mode == "smart":
            return 0.35 if round_num == 10 else 0.0

        if round_num <= 2:
            base = 7.5
        elif round_num <= 4:
            base = 5.5
        elif round_num <= 7:
            base = 4.0
        elif round_num <= 10:
            base = 2.5
        else:
            base = 1.2

        if economy_mode == "smart":
            if pve_min_wr < 1.12:
                return base * 0.45
            if round_num in (1, 2, 3, 4) and pve_min_wr >= 1.18:
                return base * 1.45
            if round_num == 6 and pve_min_wr >= 1.20:
                return base * 1.25
        return base

    def _min_pool_item_price(self, monster_id: str, round_num: int) -> int:
        pool = self.gd.shop_pool_for(monster_id, round_num)
        if not pool:
            return 2
        avail_q = [q for q in ("WHITE", "GREEN", "BLUE", "PURPLE", "ORANGE") if pool.quality_prob(q) > 0]
        if not avail_q:
            return 2
        cheapest = 999
        for iid in pool.item_weights:
            cfg = self.gd.items.get(iid)
            if not cfg:
                continue
            for q in avail_q:
                p = int(cfg.price.get(q, 999))
                if p < cheapest:
                    cheapest = p
        return cheapest if cheapest < 999 else 2

    def _warehouse_value(
        self,
        placed_items: Sequence[PlacedItem],
        unplaced: Sequence[ItemSpec],
        monster_id: str,
        round_num: int,
        target_items: Optional[Sequence[str]] = None,
    ) -> float:
        """Estimate strategic value of items sitting in the 7x3 warehouse (sell floor + merge potential)."""
        if not unplaced:
            return 0.0
        gv = self._gold_value_per_coin(round_num)
        placed_counts = Counter((p.item_id, p.quality) for p in placed_items)
        pool = self.gd.shop_pool_for(monster_id, min(12, round_num + 1))
        target_set = set(normalize_item_id(x) for x in (target_items or ()))

        val = 0.0
        for sp in unplaced:
            cfg = self.gd.items[sp.item_id]
            sell_v = cfg.sell_price.get(sp.quality, 1) * gv * 0.85
            # If we already have a higher-or-equal copy on board, holding a sub-copy in warehouse has pair/upgrade potential
            merge_bonus = 0.0
            qi = QUALITY_TO_INT[sp.quality]
            if qi < 4:
                board_same_qs = [QUALITY_TO_INT[p.quality] for p in placed_items if p.item_id == sp.item_id]
                if board_same_qs and round_num < 12:
                    max_bq = max(board_same_qs)
                    p_hit = pool.item_prob(sp.item_id) if pool else 0.04
                    if max_bq == qi + 1:
                        # 1 step away from cascading upgrade into board item (e.g. G in wh + B on board)!
                        merge_bonus = (14.0 + 18.0 * qi) * min(1.0, 4.5 * p_hit + 0.22)
                    elif max_bq >= qi:
                        merge_bonus = (8.0 + 13.0 * qi) * min(1.0, 4.0 * p_hit + 0.15)
            if sp.item_id in target_set:
                merge_bonus += 7.0
            val += sell_v + merge_bonus
        return val

    def _target_alignment_bonus(
        self,
        placed_items: Sequence[PlacedItem],
        target_items: Optional[Sequence[str]],
        round_num: int,
    ) -> float:
        """Smooth guidance bonus toward a chosen/pivoted archetype (tapers cleanly through R11)."""
        if not target_items or round_num >= 12:
            return 0.0
        tset = set(normalize_item_id(x) for x in target_items)
        weight = max(1.5, (11.2 - round_num) * 2.3)
        seen = set()
        bonus = 0.0
        for p in placed_items:
            if p.item_id in tset and p.item_id not in seen:
                seen.add(p.item_id)
                bonus += weight * (1.0 + 0.28 * QUALITY_TO_INT[p.quality])
        return bonus

    def _merge_upgrade_bonus(
        self,
        merges: Sequence[Tuple[str, str, str]],
        placed_items: Sequence[PlacedItem],
        round_num: int,
        economy_mode: str,
        target_items: Optional[Sequence[str]],
    ) -> float:
        """Slot-density & Orange-threshold progression value of 1+1 merges.

        A 1+1 merge upgrades an existing item with ZERO additional grid cells, avoids
        the 50% sell penalty of temporary filler, and steps toward each item's Orange bonus.
        """
        if not merges:
            return 0.0
        placed_ids = {p.item_id for p in placed_items}
        tset = set(normalize_item_id(x) for x in (target_items or ()))
        mode_mult = 1.25 if economy_mode == "spend_all" else 1.0
        bonus = 0.0
        for iid, _from_q, to_q in merges:
            qi = QUALITY_TO_INT[to_q]
            cfg = self.gd.items[iid]
            base = 22.0 + 14.0 * qi  # W->G: 36, G->B: 50, B->P: 64, P->O: 78
            if cfg.item_type == "Skill" or iid in tset:
                base *= 1.35
            if iid not in placed_ids:
                base *= 0.45  # Merged in warehouse (still valuable for cascade, less immediate)
            bonus += base * mode_mult
        return bonus

    def _evaluate_refresh(
        self,
        current_items: Sequence[ItemSpec],
        current_board: BoardLayout,
        current_score: float,
        gold_left: int,
        refresh_count: int,
        monster_id: str,
        round_num: int,
        economy_mode: str = "smart",
        pve_min_wr: float = 1.0,
        reserve_target: int = 0,
        target_items: Optional[Sequence[str]] = None,
    ) -> RefreshAdvice:
        cost = self.gd.refresh_cost(refresh_count)
        gv = self._gold_value_per_coin(round_num, economy_mode=economy_mode, pve_min_wr=pve_min_wr)
        min_buy = self._min_pool_item_price(monster_id, round_num)
        if cost == 0:
            return RefreshAdvice(
                action="FREE_REFRESH",
                refresh_cost=0,
                expected_gain=25.0,
                threshold_cost=0.0,
                merge_hit_prob=0.0,
                reason="本回合首次刷新免费（0金币），买完当前高价值道具后直接免费刷新。",
            )
        if gold_left < cost + min_buy:
            return RefreshAdvice(
                action="NO_GOLD",
                refresh_cost=cost,
                expected_gain=0.0,
                threshold_cost=cost * gv,
                merge_hit_prob=0.0,
                reason=f"剩余金币({gold_left}G)不足以支付刷新({cost}G)+本回合最便宜道具({min_buy}G)，本回合消费结束。",
            )

        pool = self.gd.shop_pool_for(monster_id, round_num)
        if not pool:
            return RefreshAdvice(
                action="HOLD_GOLD",
                refresh_cost=cost,
                expected_gain=0.0,
                threshold_cost=cost * gv,
                merge_hit_prob=0.0,
                reason="未找到商店随机池配置，保守留币。",
            )

        owned_pairs = set((sp.item_id, sp.quality) for sp in current_items if sp.quality != "ORANGE")
        single_slot_merge_p = 0.0
        exp_merge_gain = 0.0
        for iid, q in owned_pairs:
            price = self.gd.items[iid].price.get(q, 999)
            if price <= gold_left - cost:
                p_item = pool.item_prob(iid)
                p_qual = pool.quality_prob(q)
                p_slot = p_item * p_qual
                single_slot_merge_p += p_slot
                cfg = self.gd.items[iid]
                base_gain = 45.0 if cfg.item_type == "Skill" else 22.0
                q_scale = 1.0 + 0.65 * QUALITY_TO_INT[q]
                exp_merge_gain += 4.0 * p_slot * max(0.0, base_gain * q_scale - price * gv * 0.6)

        merge_hit_prob = 1.0 - ((1.0 - min(0.99, single_slot_merge_p)) ** 4)
        # Pool-exact core archetype hunt EV (rewards rolling when missing high-value core items available in this round's pool!)
        core_hunt_gain = 0.0
        if target_items:
            owned_ids = {sp.item_id for sp in current_items}
            missing_cores = [normalize_item_id(x) for x in target_items if normalize_item_id(x) not in owned_ids]
            for cid in missing_cores:
                p_item = pool.item_prob(cid)
                if p_item <= 0.0:
                    continue
                cfg_c = self.gd.items.get(cid)
                if not cfg_c:
                    continue
                for q in ("WHITE", "GREEN", "BLUE", "PURPLE", "ORANGE"):
                    pq = pool.quality_prob(q)
                    if pq <= 0.0:
                        continue
                    cprice = int(cfg_c.price.get(q, 999))
                    if cprice <= gold_left - cost:
                        val_c = (52.0 if cfg_c.item_type == "Skill" else 30.0) * (1.0 + 0.45 * QUALITY_TO_INT[q])
                        core_hunt_gain += 4.0 * p_item * pq * max(0.0, val_c - cprice * gv * 0.65)
            core_hunt_gain = min(38.0, core_hunt_gain)

        free_cells = max(0, current_board.total_cells - current_board.occupied_cells)
        fill_bonus = min(30.0, free_cells * 3.5) if (gold_left - cost) >= min_buy else 0.0
        endgame_push = 18.0 if (round_num >= 10 and gold_left >= cost + min_buy) else 0.0
        expected_gain = exp_merge_gain + core_hunt_gain + fill_bonus + endgame_push
        threshold = cost * gv * 1.15

        if economy_mode == "spend_all":
            if refresh_count >= 24:
                return RefreshAdvice(
                    action="HOLD_GOLD",
                    refresh_cost=cost,
                    expected_gain=round(expected_gain, 1),
                    threshold_cost=0.0,
                    merge_hit_prob=round(merge_hit_prob, 3),
                    reason=f"已达单回合安全刷新上限({refresh_count}次)，自动停手防止空耗。",
                )
            return RefreshAdvice(
                action="REFRESH",
                refresh_cost=cost,
                expected_gain=round(expected_gain, 1),
                threshold_cost=0.0,
                merge_hit_prob=round(merge_hit_prob, 3),
                reason=(
                    f"[花光模式] 剩 {gold_left}G ≥ 刷新({cost}G)+最低价({min_buy}G)，"
                    f"命中合成概率 {merge_hit_prob*100:.1f}%，继续刷买。"
                ),
            )

        if economy_mode == "smart":
            if round_num <= 4 and cost >= 2 and pve_min_wr >= 1.10:
                return RefreshAdvice(
                    action="HOLD_GOLD",
                    refresh_cost=cost,
                    expected_gain=round(expected_gain, 1),
                    threshold_cost=round(threshold, 1),
                    merge_hit_prob=round(merge_hit_prob, 3),
                    reason=(
                        f"[智能留币] R{round_num}低级池已进入{cost}G刷新档，且当前对本回合PVE预估胜率比={pve_min_wr:.2f}，"
                        f"停刷存 {gold_left}G 留待 R5蓝池/R7紫池发力。"
                    ),
                )
            if reserve_target > 0 and gold_left - cost < reserve_target and pve_min_wr >= 1.15:
                return RefreshAdvice(
                    action="HOLD_GOLD",
                    refresh_cost=cost,
                    expected_gain=round(expected_gain, 1),
                    threshold_cost=round(threshold, 1),
                    merge_hit_prob=round(merge_hit_prob, 3),
                    reason=(
                        f"[智能留币] 当前已稳过第{round_num}回合PVE(胜率比 {pve_min_wr:.2f})，"
                        f"剩余 {gold_left}G 已触及留币线({reserve_target}G)，建议存钱进高品质池。"
                    ),
                )
            if cost >= 3 and round_num < 10:
                return RefreshAdvice(
                    action="HOLD_GOLD",
                    refresh_cost=cost,
                    expected_gain=round(expected_gain, 1),
                    threshold_cost=round(threshold, 1),
                    merge_hit_prob=round(merge_hit_prob, 3),
                    reason=f"[智能留币] 刷新费已涨至 {cost}G/次，下回合重置为0G/1G，留 {gold_left}G 收益更高。",
                )
            if round_num >= 11:
                return RefreshAdvice(
                    action="REFRESH",
                    refresh_cost=cost,
                    expected_gain=round(expected_gain, 1),
                    threshold_cost=0.0,
                    merge_hit_prob=round(merge_hit_prob, 3),
                    reason=f"[决胜All-in] 第{round_num}回合无需留币，继续刷新冲极限战力（剩 {gold_left}G）。",
                )

        if economy_mode == "balanced" and cost >= 3:
            return RefreshAdvice(
                action="HOLD_GOLD",
                refresh_cost=cost,
                expected_gain=round(expected_gain, 1),
                threshold_cost=round(threshold, 1),
                merge_hit_prob=round(merge_hit_prob, 3),
                reason=f"[平衡模式] 刷新费已达 {cost}G 档，性价比衰减，停止刷新留 {gold_left}G。",
            )

        if expected_gain > threshold or (economy_mode == "smart" and pve_min_wr < 1.12 and cost <= 2):
            return RefreshAdvice(
                action="REFRESH",
                refresh_cost=cost,
                expected_gain=round(expected_gain, 1),
                threshold_cost=round(threshold, 1),
                merge_hit_prob=round(merge_hit_prob, 3),
                reason=(
                    f"刷新费 {cost}G（门槛 {threshold:.1f}），预期收益 {expected_gain:.1f}"
                    f"（命中合成概率 {merge_hit_prob*100:.1f}%，PVE胜率比 {pve_min_wr:.2f}，空位 {free_cells} 格），建议刷新。"
                ),
            )
        return RefreshAdvice(
            action="HOLD_GOLD",
            refresh_cost=cost,
            expected_gain=round(expected_gain, 1),
            threshold_cost=round(threshold, 1),
            merge_hit_prob=round(merge_hit_prob, 3),
            reason=(
                f"刷新费 {cost}G（门槛 {threshold:.1f}），预期收益 {expected_gain:.1f}"
                f"（命中合成概率 {merge_hit_prob*100:.1f}%，PVE胜率比 {pve_min_wr:.2f}），建议留币或开战。"
            ),
        )

    def _recommend_shop_locks(
        self,
        unsold_offers: Sequence[ShopOffer],
        post_items: Sequence[ItemSpec],
        round_num: int,
        gold_left: int,
        refresh_action: str,
        target_items: Optional[Sequence[str]],
    ) -> Tuple[Tuple[int, ...], str]:
        """Recommend locking high-value unsold shop slots (both when ending round AND before rolling away unaffordable cores)."""
        if round_num >= 12 or not unsold_offers:
            return (), ""
        is_holding = refresh_action in ("HOLD_GOLD", "NO_GOLD")
        owned_pairs = Counter((sp.item_id, sp.quality) for sp in post_items if sp.quality != "ORANGE")
        max_owned_qi: Dict[str, int] = {}
        for sp in post_items:
            qi_s = QUALITY_TO_INT[sp.quality]
            if qi_s > max_owned_qi.get(sp.item_id, -1):
                max_owned_qi[sp.item_id] = qi_s
        tset = set(normalize_item_id(x) for x in (target_items or ()))

        locks: List[int] = []
        reasons: List[str] = []
        for o in unsold_offers:
            cfg = self.gd.items.get(o.item_id)
            if not cfg:
                continue
            qi = QUALITY_TO_INT[o.quality]
            owned_max = max_owned_qi.get(o.item_id, -1)
            unaffordable = o.cost(self.gd) > gold_left
            # When still planning to refresh, ONLY suggest locking truly high-value unaffordable merges / Purple+ upgrades
            if not is_holding and not unaffordable:
                continue
            # 1. Exact 1+1 merge copy (Green+ or Skill or target core)
            if owned_pairs[(o.item_id, o.quality)] > 0 and (qi >= 1 or cfg.item_type == "Skill" or o.item_id in tset):
                if is_holding or qi >= 1 or cfg.item_type == "Skill":
                    locks.append(o.slot)
                    reasons.append(f"#{o.slot}{cfg.name}({QUALITY_CN[o.quality]}·下轮合并)")
                    continue
            # 2. Missing T0 core target piece OR major quality jump (+2 tiers, e.g. Green->Purple)
            if o.item_id in tset:
                is_missing = owned_max < 0
                is_big_jump = owned_max >= 0 and qi >= owned_max + 2
                if (is_holding and ((is_missing and (qi >= 1 or cfg.item_type == "Skill")) or is_big_jump)) or (
                    unaffordable and qi >= 3 and (is_missing or is_big_jump)
                ):
                    tag = "核心高阶" if is_big_jump else "核心组件"
                    locks.append(o.slot)
                    reasons.append(f"#{o.slot}{cfg.name}({QUALITY_CN[o.quality]}·{tag})")
                    continue
            # 3. High-tier Skill (Blue+ missing or +1 tier upgrade when holding, Purple+ when unaffordable)
            if cfg.item_type == "Skill" and qi > owned_max:
                if (is_holding and qi >= 2) or (unaffordable and qi >= 3):
                    locks.append(o.slot)
                    reasons.append(f"#{o.slot}{cfg.name}({QUALITY_CN[o.quality]}·高阶技能)")
        if not locks:
            return (), ""
        prefix = "建议锁槽 " if is_holding else "先锁再刷 "
        return tuple(locks), prefix + "、".join(reasons[:2])

    def recommend(
        self,
        monster_id: str,
        round_num: int,
        gold: int,
        board_items: Sequence[PlacedItem | ItemSpec | Tuple[str, str]],
        shop_offers: Sequence[ShopOffer],
        warehouse_items: Sequence[ItemSpec | Tuple[str, str]] = (),
        free_offers: Sequence[ShopOffer] = (),
        refresh_count: int = 0,
        target_items: Optional[Sequence[str]] = None,
        allow_sell: bool = True,
        top_k: int = 5,
        economy_mode: str = "smart",
        blocked_mask: int = 0,
        prev_archetype: Optional[str] = None,
        max_rearrange_moves: Optional[int] = None,
        force_full_rearrange: bool = False,
    ) -> ShopRecommendation:
        """Evaluate buy / merge / sell / free-choose subsets with occupancy-aware layout stability."""
        if economy_mode not in VALID_ECONOMY_MODES:
            economy_mode = "smart"
        mid = normalize_monster_id(monster_id)
        rows, cols = self.gd.board_dims_for_round(round_num)

        # Normalize current inventory
        init_placed: Optional[List[PlacedItem]] = []
        base_specs: List[ItemSpec] = []
        for x in board_items:
            if isinstance(x, PlacedItem):
                init_placed.append(x)
                base_specs.append(ItemSpec(x.item_id, x.quality))
            elif isinstance(x, ItemSpec):
                init_placed = None
                base_specs.append(x)
            else:
                init_placed = None
                base_specs.append(ItemSpec(x[0], x[1]))

        wh_specs: List[ItemSpec] = [
            x if isinstance(x, ItemSpec) else ItemSpec(x[0], x[1]) for x in warehouse_items
        ]
        all_base_specs = base_specs + wh_specs

        if target_items:
            effective_targets: Optional[Sequence[str]] = target_items
            active_arch_name = ""
            strategy_label = "锁定流派"
        else:
            arch_name, arch_cores = self.infer_dynamic_archetype(
                mid, all_base_specs, shop_offers, round_num=round_num, prev_archetype=prev_archetype
            )
            effective_targets = arch_cores or None
            active_arch_name = arch_name
            strategy_label = f"动态·{arch_name}"

        # Occupancy-aware layout stability policy:
        # Prevents dense late-game boards (50%..90%+ full) from tearing apart 8-14 items on every minor change!
        total_cells = max(1, rows * cols)
        occ_cells = sum(
            self.gd.shapes[self.gd.items[sp.item_id].shape_id].area for sp in base_specs
        ) + blocked_mask.bit_count()
        occ_ratio = occ_cells / float(total_cells)

        if init_placed is None or not init_placed or force_full_rearrange:
            eff_max_moves: Optional[int] = max_rearrange_moves
            eff_move_penalty = 0.0
        elif max_rearrange_moves is not None:
            eff_max_moves = max_rearrange_moves
            eff_move_penalty = 36.0 if occ_ratio >= 0.68 else 18.0
        else:
            if occ_ratio >= 0.72:
                eff_max_moves = 2
                eff_move_penalty = 38.0
            elif occ_ratio >= 0.50:
                eff_max_moves = 3
                eff_move_penalty = 24.0
            else:
                eff_max_moves = None
                eff_move_penalty = 8.0

        def _count_layout_moves(new_placements: Sequence[PlacedItem], sold: Sequence[ItemSpec] = ()) -> int:
            if not init_placed:
                return 0
            # Count how many surviving existing board items changed coordinates/rotation (exclude sold & in-place upgrades)
            sold_c = Counter((s.item_id, s.quality) for s in sold)
            surviving_init: List[PlacedItem] = []
            for p0 in init_placed:
                if sold_c[(p0.item_id, p0.quality)] > 0:
                    sold_c[(p0.item_id, p0.quality)] -= 1
                    continue
                surviving_init.append(p0)
            new_pos_by_id: Dict[str, Counter] = {}
            for p in new_placements:
                new_pos_by_id.setdefault(p.item_id, Counter())[(p.anchor_x, p.anchor_y, p.rotation)] += 1
            kept = 0
            for p0 in surviving_init:
                c_id = new_pos_by_id.get(p0.item_id)
                k = (p0.anchor_x, p0.anchor_y, p0.rotation)
                if c_id and c_id[k] > 0:
                    c_id[k] -= 1
                    kept += 1
            return max(0, len(surviving_init) - kept)

        # Memoization cache for identical post-merge item pools within this recommend() call
        solve_cache: Dict[Tuple[Tuple[ItemSpec, ...], str, Optional[int], float], SolveResult] = {}

        def _cached_solve(
            m_items: Sequence[ItemSpec],
            smode: str,
            warm_init: Optional[Sequence[PlacedItem]] = None,
            max_moves_override: Optional[int] = -1,
            move_pen_override: Optional[float] = None,
        ) -> SolveResult:
            mm = eff_max_moves if max_moves_override == -1 else max_moves_override
            mp = eff_move_penalty if move_pen_override is None else move_pen_override
            ckey = (tuple(sorted(m_items, key=lambda s: (s.item_id, s.quality))), smode, mm, mp)
            hit = solve_cache.get(ckey)
            if hit is not None:
                return hit
            res = self.solver.solve(
                m_items,
                mid,
                round_num,
                rows=rows,
                cols=cols,
                mode=smode,
                initial_layout=warm_init,
                blocked_mask=blocked_mask,
                max_rearrange_moves=mm,
                move_penalty_per_item=mp,
            )
            solve_cache[ckey] = res
            return res

        # True current-board baseline (evaluated AS-IS with 0 moves when physical coords exist!)
        if init_placed is not None:
            base_solve = _cached_solve(
                all_base_specs, "fast", warm_init=init_placed, max_moves_override=0, move_pen_override=0.0
            )
        else:
            base_solve = _cached_solve(all_base_specs, "fast", warm_init=None)
        baseline_score = base_solve.report.score
        base_min_wr, _base_avg_wr, _ = self.evaluate_pve_readiness(base_solve.layout, mid, round_num)
        gv = self._gold_value_per_coin(round_num, economy_mode=economy_mode, pve_min_wr=base_min_wr)

        avail_offers = [o for o in shop_offers if not o.sold and not o.is_free]
        free_choices: List[Optional[ShopOffer]] = (
            [o for o in free_offers if not o.sold] if free_offers else [None]
        )

        # Identify candidate sellable items ranked by true marginal retention priority
        # (protects utility hubs like G05/G03/G12/G28, Skills, target cores, and trait-enabling pieces!)
        mon_cfg = self.gd.monsters[mid]
        trait_type = mon_cfg.trait_item_type
        board_trait_cnt = sum(1 for sp in base_specs if self.gd.items[sp.item_id].item_type == trait_type)
        key_hubs = {"G01", "G03", "G04", "G05", "G12", "G22", "G28", "G29", "G30", "H04", "H05", "H06", "M04"}
        tset_sell = set(normalize_item_id(x) for x in (effective_targets or ()))

        sell_candidates: List[Tuple[float, int, ItemSpec, int]] = []
        if allow_sell:
            for idx, sp in enumerate(all_base_specs):
                is_wh = idx >= len(base_specs)
                cfg = self.gd.items[sp.item_id]
                sprice = int(cfg.sell_price.get(sp.quality, 1))
                qi = QUALITY_TO_INT[sp.quality]
                prio = (0.0 if is_wh else 12.0) + qi * 4.5
                if cfg.item_type == "Skill":
                    prio += 14.0
                if sp.item_id in key_hubs:
                    prio += 10.0
                if sp.item_id in tset_sell:
                    prio += 8.0
                if (not is_wh) and cfg.item_type == trait_type and board_trait_cnt <= mon_cfg.trait_item_amount:
                    prio += 12.0  # Selling this breaks the monster's +10% trait!
                sell_candidates.append((prio, idx, sp, sprice))
            sell_candidates.sort(key=lambda t: (t[0], -t[3]))

        # Fast 2-stage pruning when multiple free-pick offers exist (cuts 8x16=128 solves down by ~65%!)
        if len(free_choices) > 3 and len(avail_offers) >= 2:
            fp_scores: List[Tuple[float, bool, ShopOffer]] = []
            owned_pairs_fp = Counter((sp.item_id, sp.quality) for sp in all_base_specs if sp.quality != "ORANGE")
            for fp in free_choices:
                if fp is None:
                    continue
                pool_fp, mlog_fp = apply_merges(all_base_specs + [ItemSpec(fp.item_id, fp.quality)])
                sr_fp = _cached_solve(pool_fp, "fast")
                sc_fp = (
                    sr_fp.report.score
                    + self._target_alignment_bonus(sr_fp.layout.placements, effective_targets, round_num)
                    + self._merge_upgrade_bonus(mlog_fp, sr_fp.layout.placements, round_num, economy_mode, effective_targets)
                )
                is_merge = owned_pairs_fp[(fp.item_id, fp.quality)] > 0
                fp_scores.append((sc_fp, is_merge, fp))
            fp_scores.sort(key=lambda t: -t[0])
            kept_fps: List[Optional[ShopOffer]] = [t[2] for t in fp_scores[:3]]
            for _, is_m, fp in fp_scores[3:]:
                if is_m and fp not in kept_fps and len(kept_fps) < 5:
                    kept_fps.append(fp)
            free_choices = kept_fps

        # Stage 1: Fast sweep over all feasible (free_pick, buy_subset, minimal_sell) combinations
        raw_candidates: List[Tuple[float, Optional[ShopOffer], Tuple[ShopOffer, ...], Tuple[int, ...], List[ItemSpec], Tuple[Tuple[str, str, str], ...], int, int, int, SolveResult]] = []

        for fp in free_choices:
            n_off = len(avail_offers)
            for mask in range(1 << n_off):
                subset = tuple(avail_offers[b] for b in range(n_off) if (mask >> b) & 1)
                cost = sum(o.cost(self.gd) for o in subset)

                sell_idxs: Tuple[int, ...] = ()
                sell_gold = 0
                if cost > gold:
                    if not allow_sell or not sell_candidates:
                        continue
                    deficit = cost - gold
                    picked_sells = []
                    g_acc = 0
                    for _, idx, sp, sg in sell_candidates:
                        if any(o.item_id == sp.item_id and o.quality == sp.quality for o in subset):
                            continue
                        picked_sells.append(idx)
                        g_acc += sg
                        if g_acc >= deficit or len(picked_sells) >= 3:
                            break
                    if g_acc < deficit:
                        continue
                    sell_idxs = tuple(picked_sells)
                    sell_gold = g_acc

                sell_set = set(sell_idxs)
                pool_items = [sp for idx, sp in enumerate(all_base_specs) if idx not in sell_set]
                if fp is not None:
                    pool_items.append(ItemSpec(fp.item_id, fp.quality))
                for o in subset:
                    pool_items.append(ItemSpec(o.item_id, o.quality))
                merged_items, merge_log = apply_merges(pool_items)

                total_area = sum(self.gd.shapes[self.gd.items[sp.item_id].shape_id].area for sp in merged_items)
                if total_area > rows * cols + 21:
                    continue

                # Always anchor against the REAL physical board (`init_placed`) so every buy/merge/sell
                # option respects occupancy-aware move caps & stability inertia!
                is_no_tx = (not subset and fp is None and not sell_set)
                if is_no_tx and init_placed is not None and not force_full_rearrange:
                    # Pure board shuffle (no buy/merge/sell): require a strong score jump before moving existing pieces!
                    no_tx_pen = max(eff_move_penalty * 1.35, 35.0 if occ_ratio >= 0.50 else 16.0)
                    sr = _cached_solve(merged_items, "fast", warm_init=init_placed, move_pen_override=no_tx_pen)
                else:
                    sr = _cached_solve(merged_items, "fast", warm_init=init_placed)
                gold_left = gold + sell_gold - cost
                wh_val = self._warehouse_value(sr.layout.placements, sr.unplaced, mid, round_num, effective_targets)
                t_bonus = self._target_alignment_bonus(sr.layout.placements, effective_targets, round_num)
                m_bonus = self._merge_upgrade_bonus(merge_log, sr.layout.placements, round_num, economy_mode, effective_targets)
                gold_res = gold_left * gv
                obj = sr.report.score + wh_val + gold_res + t_bonus + m_bonus
                raw_candidates.append(
                    (obj, fp, subset, sell_idxs, merged_items, tuple(merge_log), cost, sell_gold, gold_left, sr)
                )

        # Stage 2: Re-solve only competitive top candidates in 'standard' mode (anchored to REAL `init_placed`!)
        raw_candidates.sort(key=lambda t: -t[0])
        top_fast_obj = raw_candidates[0][0] if raw_candidates else 0.0
        refine_list = raw_candidates[:1]
        for cand in raw_candidates[1:max(top_k, 4)]:
            if len(refine_list) < 2 or (len(refine_list) < 4 and top_fast_obj - cand[0] <= 75.0):
                refine_list.append(cand)
        final_options: List[ActionOption] = []

        for _, fp, subset, sell_idxs, merged_items, merge_log, cost, sell_gold, gold_left, fast_sr in refine_list:
            is_no_tx = (not subset and fp is None and not sell_idxs)
            if is_no_tx and init_placed is not None and not force_full_rearrange:
                no_tx_pen = max(eff_move_penalty * 1.35, 35.0 if occ_ratio >= 0.50 else 16.0)
                sr = _cached_solve(merged_items, "standard", warm_init=init_placed, move_pen_override=no_tx_pen)
            else:
                sr = _cached_solve(merged_items, "standard", warm_init=init_placed)
            wh_val = self._warehouse_value(sr.layout.placements, sr.unplaced, mid, round_num, effective_targets)
            t_bonus = self._target_alignment_bonus(sr.layout.placements, effective_targets, round_num)
            m_bonus = self._merge_upgrade_bonus(merge_log, sr.layout.placements, round_num, economy_mode, effective_targets)
            gold_res = gold_left * gv
            obj = sr.report.score + wh_val + gold_res + t_bonus + m_bonus
            sold_specs = tuple(all_base_specs[i] for i in sell_idxs)
            final_options.append(
                ActionOption(
                    buy_slots=tuple(o.slot for o in subset),
                    buy_items=subset,
                    free_pick=fp,
                    sell_items=sold_specs,
                    merges=merge_log,
                    gold_spent=cost,
                    gold_gained=sell_gold,
                    gold_left=gold_left,
                    total_objective=obj,
                    board_score=sr.report.score,
                    warehouse_value=wh_val,
                    gold_reserve_value=gold_res,
                    score_delta=sr.report.score - baseline_score,
                    solve_result=sr,
                )
            )

        final_options.sort(key=lambda o: -o.total_objective)
        best = final_options[0]
        moves_req = _count_layout_moves(best.solve_result.layout.placements, best.sell_items)
        if not best.buy_items and best.free_pick is None and not best.sell_items and moves_req == 0:
            baseline_score = best.board_score
            best.score_delta = 0.0

        # Post-purchase inventory & live PVE readiness for adaptive refresh & shop-lock decision
        post_items = [ItemSpec(p.item_id, p.quality) for p in best.solve_result.layout.placements] + list(
            best.solve_result.unplaced
        )
        post_min_wr, post_avg_wr, _ = self.evaluate_pve_readiness(best.solve_result.layout, mid, round_num)
        reserve_target = self._gold_reserve_target(round_num, economy_mode, post_min_wr)
        refresh_adv = self._evaluate_refresh(
            post_items,
            best.solve_result.layout,
            best.board_score,
            best.gold_left,
            refresh_count,
            mid,
            round_num,
            economy_mode=economy_mode,
            pve_min_wr=post_min_wr,
            reserve_target=reserve_target,
            target_items=effective_targets,
        )
        bought_slots = set(best.buy_slots)
        remaining_unsold = [o for o in avail_offers if o.slot not in bought_slots]
        lock_slots, lock_reason = self._recommend_shop_locks(
            remaining_unsold, post_items, round_num, best.gold_left, refresh_adv.action, effective_targets
        )

        return ShopRecommendation(
            monster_id=mid,
            round_num=round_num,
            starting_gold=gold,
            baseline_score=baseline_score,
            best_option=best,
            alternatives=final_options[1:top_k],
            refresh_advice=refresh_adv,
            economy_mode=economy_mode,
            pve_min_wr=post_min_wr,
            pve_avg_wr=post_avg_wr,
            gold_reserve_target=reserve_target,
            active_strategy_label=strategy_label,
            active_archetype_name=active_arch_name,
            board_moves_required=moves_req,
            lock_slots=lock_slots,
            lock_reason=lock_reason,
        )
