"""Fast 35-bit bitmask board placement & link optimizer for StowageTussle (异象竞逐).

Supports:
- Packing an arbitrary collection of items onto Round 1-2 (3x5), Round 3-4 (4x6), or Round 5+ (5x7) boards.
- Automatically choosing the best active subset when total item pool (board + warehouse) exceeds board area.
- Optimizing both spatial packing (zero overlaps) and directed mount-point links (haste, G01/G30 double food,
  G03/G04/G29 stat links, D03/G02/G06/G22/G23/G26/G31/H02/H10/H15/H16/H18/M03 triggers, G12/G24 amps, G28 meds).
"""

from __future__ import annotations

import math
import random
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .data import GameData, ItemConfig, QUALITY_TO_INT, normalize_item_id, normalize_monster_id, normalize_quality
from .evaluator import BoardEvaluator, EvaluationReport, is_effective_link
from .geometry import (
    BoardLayout,
    GeometryCache,
    PlacedItem,
    PrecomputedPlacement,
    build_board_layout,
)


@dataclass(frozen=True)
class ItemSpec:
    """An unplaced item instance (item_id, quality)."""

    item_id: str
    quality: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "item_id", normalize_item_id(self.item_id))
        object.__setattr__(self, "quality", normalize_quality(self.quality))


@dataclass
class SolveResult:
    layout: BoardLayout
    report: EvaluationReport
    unplaced: List[ItemSpec]
    elapsed_sec: float
    evals: int


class BoardSolver:
    """Optimizes item selection, placement, rotation, and mount-point linking."""

    def __init__(
        self,
        gd: GameData,
        evaluator: Optional[BoardEvaluator] = None,
        geom: Optional[GeometryCache] = None,
    ) -> None:
        self.gd = gd
        self.geom = geom or (evaluator.geom if evaluator else GeometryCache(gd))
        self.ev = evaluator or BoardEvaluator(gd, self.geom)
        self._border_masks: Dict[Tuple[int, int], Tuple[int, int]] = {}

    def _get_border_masks(self, rows: int, cols: int) -> Tuple[int, int]:
        key = (rows, cols)
        cached = self._border_masks.get(key)
        if cached is not None:
            return cached
        not_left = 0
        not_right = 0
        for r in range(rows):
            base = r * cols
            for c in range(cols):
                b = 1 << (base + c)
                if c > 0:
                    not_left |= b
                if c < cols - 1:
                    not_right |= b
        self._border_masks[key] = (not_left, not_right)
        return not_left, not_right

    def _to_placed(self, specs: Sequence[ItemSpec], chosen: Sequence[Optional[PrecomputedPlacement]]) -> List[PlacedItem]:
        out: List[PlacedItem] = []
        for sp, pl in zip(specs, chosen):
            if pl is not None:
                out.append(PlacedItem(sp.item_id, sp.quality, pl.anchor_x, pl.anchor_y, pl.rotation))
        return out

    def _eval_fast(
        self,
        cfgs_all: Sequence[ItemConfig],
        quals_all: Sequence[str],
        chosen: Sequence[Optional[PrecomputedPlacement]],
        monster_id: str,
        round_num: int,
        include_economy: bool,
        score_cache: Optional[Dict[object, float]] = None,
    ) -> float:
        return self.ev.evaluate_precomputed_score(
            cfgs_all, quals_all, chosen, monster_id, round_num,
            include_economy=include_economy, score_cache=score_cache,
        )

    def _finalize_state(
        self,
        specs: Sequence[ItemSpec],
        chosen: Sequence[Optional[PrecomputedPlacement]],
        monster_id: str,
        round_num: int,
        rows: int,
        cols: int,
        include_economy: bool,
    ) -> Tuple[float, BoardLayout, EvaluationReport]:
        placed = self._to_placed(specs, chosen)
        layout = build_board_layout(self.gd, placed, rows, cols, self.geom)
        report = self.ev.evaluate_board(layout, monster_id, round_num, include_economy=include_economy)
        return report.score, layout, report

    def _fast_link_affinity(self, sp_a: ItemSpec, sp_b: ItemSpec) -> float:
        """True gameplay link affinity when item A's mount point hits item B (quality & trigger weighted)."""
        if not self.ev._eff_link[(sp_a.item_id, sp_b.item_id)]:
            return 0.0
        aid = sp_a.item_id
        cfg_a = self.gd.items[aid]
        cfg_b = self.gd.items[sp_b.item_id]
        q_scale = 1.0 + 0.12 * QUALITY_TO_INT[sp_b.quality]
        if aid in ("G01", "G30"):
            return 5.5 * q_scale
        if aid == "G28":
            return 5.2 * q_scale
        if aid == "G05":
            return (5.0 if cfg_b.item_type == "Skill" else 3.6) * q_scale
        if aid == "G12":
            return 4.8 * q_scale
        if aid in ("G03", "G04", "G29", "K02", "K05", "D03", "G22", "H02", "H10", "H18", "K04"):
            return 4.2 * q_scale
        if cfg_a.item_type == "Skill":
            return 3.5 * q_scale
        return 2.2 * q_scale

    def _border_compactness(self, mask: int, occ_mask: int, rows: int, cols: int) -> float:
        """Small tiebreaker preferring compact placements touching neighbors to keep open space contiguous."""
        if not occ_mask:
            return 0.0
        not_left, not_right = self._get_border_masks(rows, cols)
        up = (mask >> cols) & occ_mask
        down = (mask << cols) & occ_mask
        left = ((mask & not_left) >> 1) & occ_mask
        right = ((mask & not_right) << 1) & occ_mask
        return (up.bit_count() + down.bit_count() + left.bit_count() + right.bit_count()) * 0.15

    def _item_standalone_priority(
        self,
        sp: ItemSpec,
        monster_id: str,
        round_num: int,
        trait_need_boost: bool = False,
    ) -> float:
        """Estimate item value for initial placement ordering (area-heavy & high-impact items first)."""
        cfg = self.gd.items[sp.item_id]
        sh = self.gd.shapes[cfg.shape_id]
        q_mult = {"WHITE": 1.0, "GREEN": 1.7, "BLUE": 2.7, "PURPLE": 4.2, "ORANGE": 6.8}[sp.quality]
        base = cfg.price.get(sp.quality, 2) * 1.5
        if cfg.item_type == "Skill":
            base += 20.0 * q_mult
        elif cfg.item_id in ("G01", "G12", "G03", "G04", "G05", "G28", "G29", "G20", "H04", "H05", "H06", "H18", "H10"):
            base += 14.0 * q_mult
        elif cfg.mount_points:
            base += 6.0 * q_mult
        mon = self.gd.monsters[normalize_monster_id(monster_id)]
        if cfg.item_type == mon.trait_item_type:
            base += 16.0 if trait_need_boost else 6.0
        return base + sh.area * 3.0

    def _build_bfs_cluster_order(
        self,
        specs: Sequence[ItemSpec],
        affinity: List[List[float]],
        priorities: Sequence[float],
        areas: Sequence[int],
    ) -> List[int]:
        """Order items hub-first in BFS link-cluster sequence so interconnected items wrap tightly together."""
        n = len(specs)
        total_pot = [
            sum(affinity[i][j] + affinity[j][i] for j in range(n) if j != i)
            for i in range(n)
        ]
        remaining = set(range(n))
        order: List[int] = []
        while remaining:
            if not order:
                nxt = max(remaining, key=lambda i: (total_pot[i], areas[i], priorities[i]))
            else:
                # Prefer items that link directly to ALREADY-ordered items (bridges & hubs first!)
                nxt = max(
                    remaining,
                    key=lambda i: (
                        sum(affinity[i][j] + affinity[j][i] for j in order),
                        total_pot[i],
                        areas[i],
                        priorities[i],
                    ),
                )
            order.append(nxt)
            remaining.remove(nxt)
        return order

    def _greedy_construct(
        self,
        specs: Sequence[ItemSpec],
        order: Sequence[int],
        all_pls: Sequence[List[PrecomputedPlacement]],
        affinity: List[List[float]],
        rows: int,
        cols: int,
        rng: random.Random,
        noise: float = 0.0,
        blocked_mask: int = 0,
    ) -> Tuple[List[Optional[PrecomputedPlacement]], int]:
        """Greedily pack items center-out, keeping mount points inward and forming dense link webs."""
        n = len(specs)
        chosen: List[Optional[PrecomputedPlacement]] = [None] * n
        occ_mask = 0
        placed_set: set[int] = set()
        cy_board = (rows - 1) / 2.0
        cx_board = (cols - 1) / 2.0

        for pos_idx, idx in enumerate(order):
            cands = all_pls[idx]
            unplaced_after = order[pos_idx + 1 :]
            wants_future = any(affinity[idx][k] > 0.0 for k in unplaced_after)
            wanted_by_future = any(affinity[k][idx] > 0.0 for k in unplaced_after)

            placed_wants_future = {
                j: any(affinity[j][k] > 0.0 for k in unplaced_after)
                for j in placed_set
            }

            best_pl: Optional[PrecomputedPlacement] = None
            best_val = -1e18
            comp_occ = occ_mask | blocked_mask
            for pl in cands:
                if pl.cell_mask & occ_mask:
                    continue
                val = self._border_compactness(pl.cell_mask, comp_occ, rows, cols)

                avg_r = sum(r for r, _ in pl.cells) / max(1, len(pl.cells))
                avg_c = sum(c for _, c in pl.cells) / max(1, len(pl.cells))
                center_dist = abs(avg_r - cy_board) + abs(avg_c - cx_board)
                val -= center_dist * (0.45 if occ_mask == 0 else 0.10)

                if wants_future:
                    open_mps = (pl.mount_mask & ~comp_occ).bit_count()
                    val += len(pl.mount_points) * 0.65 + open_mps * 0.85
                elif wanted_by_future and occ_mask == 0:
                    val -= center_dist * 0.35

                hit_partners = 0
                for j in placed_set:
                    pl_j = chosen[j]
                    a_out = affinity[idx][j] if (pl.mount_mask & pl_j.cell_mask) else 0.0
                    a_in = affinity[j][idx] if (pl_j.mount_mask & pl.cell_mask) else 0.0
                    if a_out > 0.0 or a_in > 0.0:
                        val += a_out + a_in
                        hit_partners += 1
                        if a_out > 0.0 and a_in > 0.0:
                            val += 1.5
                    elif (pl_j.mount_mask & pl.cell_mask) and placed_wants_future[j]:
                        val -= 0.9

                if hit_partners >= 2:
                    val += (hit_partners - 1) * 2.4

                if noise > 0.0:
                    val += rng.uniform(0.0, noise)
                if val > best_val:
                    best_val = val
                    best_pl = pl
            if best_pl is not None:
                chosen[idx] = best_pl
                occ_mask |= best_pl.cell_mask
                placed_set.add(idx)
        return chosen, occ_mask

    def _polish_local(
        self,
        specs: Sequence[ItemSpec],
        cfgs_all: Sequence[ItemConfig],
        quals_all: Sequence[str],
        chosen: List[Optional[PrecomputedPlacement]],
        occ_mask: int,
        all_pls: Sequence[List[PrecomputedPlacement]],
        pl_lookup: Sequence[Dict[Tuple[int, int, int], PrecomputedPlacement]],
        affinity: List[List[float]],
        monster_id: str,
        round_num: int,
        include_economy: bool,
        max_passes: int = 3,
        score_cache: Optional[Dict[object, float]] = None,
    ) -> Tuple[List[Optional[PrecomputedPlacement]], int, float, int]:
        """Deterministic coordinate-descent + pairwise-swap polish (bitmask-fast + link-graph memoized)."""
        n = len(specs)
        cur_score = self._eval_fast(cfgs_all, quals_all, chosen, monster_id, round_num, include_economy, score_cache)
        evals = 1

        for _ in range(max_passes):
            improved = False

            # 1. Try inserting any unplaced item first (deduplicating identical ItemSpecs)
            seen_unp: set[ItemSpec] = set()
            for i in range(n):
                if chosen[i] is not None or specs[i] in seen_unp:
                    continue
                seen_unp.add(specs[i])
                best_pl = None
                best_sc = cur_score
                for pl in all_pls[i]:
                    if pl.cell_mask & occ_mask:
                        continue
                    chosen[i] = pl
                    sc = self._eval_fast(cfgs_all, quals_all, chosen, monster_id, round_num, include_economy, score_cache)
                    evals += 1
                    if sc > best_sc + 1e-9:
                        best_sc = sc
                        best_pl = pl
                if best_pl is not None:
                    chosen[i] = best_pl
                    occ_mask |= best_pl.cell_mask
                    cur_score = best_sc
                    improved = True
                else:
                    chosen[i] = None

            # 2. Relocate/rotate every link-relevant placed item to its strictly best valid slot
            for i in range(n):
                old_pl = chosen[i]
                if old_pl is None:
                    continue
                # Fast skip: if item i has zero link affinity with EVERY placed item, relocating cannot improve score!
                has_any_link_pot = any(
                    chosen[j] is not None and (affinity[i][j] > 0.0 or affinity[j][i] > 0.0)
                    for j in range(n)
                    if j != i
                )
                if not has_any_link_pot:
                    continue
                base_mask = occ_mask ^ old_pl.cell_mask
                best_pl = old_pl
                best_sc = cur_score
                for pl in all_pls[i]:
                    if pl is old_pl or (pl.cell_mask & base_mask):
                        continue
                    chosen[i] = pl
                    sc = self._eval_fast(cfgs_all, quals_all, chosen, monster_id, round_num, include_economy, score_cache)
                    evals += 1
                    if sc > best_sc + 1e-9:
                        best_sc = sc
                        best_pl = pl
                chosen[i] = best_pl
                occ_mask = base_mask | best_pl.cell_mask
                if best_pl is not old_pl:
                    cur_score = best_sc
                    improved = True

            # 3. Deterministic pairwise position swap for same-shape placed items (breaks 2-item local optima!)
            placed_now = [i for i in range(n) if chosen[i] is not None]
            for a_idx in range(len(placed_now)):
                i = placed_now[a_idx]
                pl_i = chosen[i]
                if pl_i is None:
                    continue
                sh_i = cfgs_all[i].shape_id
                for b_idx in range(a_idx + 1, len(placed_now)):
                    j = placed_now[b_idx]
                    pl_j = chosen[j]
                    if pl_j is None or specs[i] == specs[j] or cfgs_all[j].shape_id != sh_i:
                        continue
                    # Only swap if at least one item has link relevance
                    if not (any(affinity[i][k] > 0.0 or affinity[k][i] > 0.0 for k in placed_now if k != i) or
                            any(affinity[j][k] > 0.0 or affinity[k][j] > 0.0 for k in placed_now if k != j)):
                        continue
                    # Try placing i at j's anchor and j at i's anchor (preserving each's best matching rotation)
                    cand_i = pl_lookup[i].get((pl_j.anchor_x, pl_j.anchor_y, pl_i.rotation)) or pl_lookup[i].get((pl_j.anchor_x, pl_j.anchor_y, pl_j.rotation))
                    cand_j = pl_lookup[j].get((pl_i.anchor_x, pl_i.anchor_y, pl_j.rotation)) or pl_lookup[j].get((pl_i.anchor_x, pl_i.anchor_y, pl_i.rotation))
                    if cand_i is None or cand_j is None or (cand_i.cell_mask & cand_j.cell_mask):
                        continue
                    base_ij = occ_mask ^ pl_i.cell_mask ^ pl_j.cell_mask
                    if (cand_i.cell_mask & base_ij) or (cand_j.cell_mask & base_ij):
                        continue
                    chosen[i] = cand_i
                    chosen[j] = cand_j
                    sc = self._eval_fast(cfgs_all, quals_all, chosen, monster_id, round_num, include_economy, score_cache)
                    evals += 1
                    if sc > cur_score + 1e-9:
                        cur_score = sc
                        occ_mask = base_ij | cand_i.cell_mask | cand_j.cell_mask
                        pl_i = cand_i
                        improved = True
                    else:
                        chosen[i] = pl_i
                        chosen[j] = pl_j

            # 4. Try swapping an unplaced item with any single placed item
            unplaced_indices = [i for i in range(n) if chosen[i] is None]
            if unplaced_indices:
                seen_u: set[ItemSpec] = set()
                for u in unplaced_indices:
                    if specs[u] in seen_u:
                        continue
                    seen_u.add(specs[u])
                    for i in range(n):
                        old_pl = chosen[i]
                        if old_pl is None or specs[u] == specs[i]:
                            continue
                        base_mask = occ_mask ^ old_pl.cell_mask
                        chosen[i] = None
                        best_u_pl = None
                        best_sc = cur_score
                        for pl_u in all_pls[u]:
                            if pl_u.cell_mask & base_mask:
                                continue
                            chosen[u] = pl_u
                            sc = self._eval_fast(cfgs_all, quals_all, chosen, monster_id, round_num, include_economy)
                            evals += 1
                            if sc > best_sc + 1e-9:
                                best_sc = sc
                                best_u_pl = pl_u
                        if best_u_pl is not None:
                            chosen[u] = best_u_pl
                            occ_mask = base_mask | best_u_pl.cell_mask
                            cur_score = best_sc
                            improved = True
                            break
                        else:
                            chosen[u] = None
                            chosen[i] = old_pl

            if not improved:
                break

        return chosen, occ_mask, cur_score, evals

    def solve(
        self,
        items: Sequence[ItemSpec | PlacedItem | Tuple[str, str]],
        monster_id: str,
        round_num: int,
        rows: Optional[int] = None,
        cols: Optional[int] = None,
        include_economy: bool = True,
        mode: str = "standard",
        seed: int = 42,
        initial_layout: Optional[Sequence[PlacedItem]] = None,
        blocked_mask: int = 0,
        max_rearrange_moves: Optional[int] = None,
        move_penalty_per_item: float = 0.0,
    ) -> SolveResult:
        """Find optimal board placement for `items`.

        Modes:
        - 'fast': ~240 SA steps + 1 polish pass (~0.04s), ideal for shop subset sweeps.
        - 'standard': ~1600 SA steps + 6 restarts + 3 polish passes (~0.18s).
        - 'deep': ~4200 SA steps + 10 restarts + 4 polish passes (~0.6s), ideal for meta / final board.

        Stability controls (when `initial_layout` is supplied):
        - `max_rearrange_moves`: hard cap on how many existing board items may move/rotate/evict
          (`0` = strictly in-place: keep all existing items fixed and only fit new items in open slots).
        - `move_penalty_per_item`: inertia threshold requiring each moved existing item to justify at
          least this much combat-score gain before departing from the in-place layout.
        """
        t0 = time.perf_counter()
        mid = normalize_monster_id(monster_id)
        if rows is None or cols is None:
            r0, c0 = self.gd.board_dims_for_round(round_num)
            rows = rows or r0
            cols = cols or c0

        specs: List[ItemSpec] = []
        for x in items:
            if isinstance(x, ItemSpec):
                specs.append(x)
            elif isinstance(x, PlacedItem):
                specs.append(ItemSpec(x.item_id, x.quality))
            else:
                specs.append(ItemSpec(x[0], x[1]))

        n = len(specs)
        if n == 0:
            lay = build_board_layout(self.gd, [], rows, cols, self.geom)
            rep = self.ev.evaluate_board(lay, mid, round_num, include_economy=include_economy)
            return SolveResult(lay, rep, [], time.perf_counter() - t0, 1)

        cfgs_all = [self.gd.items[sp.item_id] for sp in specs]
        quals_all = [sp.quality for sp in specs]
        if blocked_mask:
            all_pls = [
                [pl for pl in self.geom.valid_placements(sp.item_id, rows, cols) if not (pl.cell_mask & blocked_mask)]
                for sp in specs
            ]
        else:
            all_pls = [self.geom.valid_placements(sp.item_id, rows, cols) for sp in specs]
        affinity = [[self._fast_link_affinity(specs[i], specs[j]) for j in range(n)] for i in range(n)]
        rng = random.Random(seed)
        total_evals = 0
        score_cache: Dict[object, float] = {}

        # Mode parameters (with bitmask-fast evals we get faster wall-clock AND stronger exploration!)
        if mode == "fast":
            restarts, sa_steps, polish_passes = 3, 240, 1
        elif mode == "deep":
            restarts, sa_steps, polish_passes = 10, 4200, 4
        else:
            restarts, sa_steps, polish_passes = 6, 1600, 3

        # Build candidate initial states (BFS link-cluster order FIRST so connected webs form naturally!)
        mon = self.gd.monsters[mid]
        trait_cnt = sum(1 for c in cfgs_all if c.item_type == mon.trait_item_type)
        trait_need_boost = 0 < trait_cnt <= mon.trait_item_amount + 1
        priorities = [self._item_standalone_priority(sp, mid, round_num, trait_need_boost=trait_need_boost) for sp in specs]
        areas = [self.gd.shapes[cfgs_all[i].shape_id].area for i in range(n)]
        has_links = [len(cfgs_all[i].mount_points) for i in range(n)]
        bfs_order = self._build_bfs_cluster_order(specs, affinity, priorities, areas)

        orders: List[List[int]] = [
            bfs_order,
            sorted(range(n), key=lambda i: (-has_links[i], -areas[i], -priorities[i])),
            sorted(range(n), key=lambda i: (-areas[i], -has_links[i], -priorities[i])),
            sorted(range(n), key=lambda i: (-priorities[i], -areas[i])),
        ]
        for _ in range(max(0, restarts - len(orders))):
            orders.append(sorted(range(n), key=lambda i: -(priorities[i] * rng.uniform(0.65, 1.35) + areas[i] * rng.uniform(1.0, 5.0))))

        pl_lookup: List[Dict[Tuple[int, int, int], PrecomputedPlacement]] = [
            {(pl.anchor_x, pl.anchor_y, pl.rotation): pl for pl in pls}
            for pls in all_pls
        ]

        best_chosen: List[Optional[PrecomputedPlacement]] = [None] * n
        best_occ = 0
        best_score = -1e18

        # Build anchor-preserving in-place layout when `initial_layout` is given:
        # 1) Pin surviving & in-place upgraded (1+1 merged) items at their exact physical coordinates.
        # 2) Fit any newly acquired/warehouse items into open cells without disturbing pinned items.
        anchor_chosen: Optional[List[Optional[PrecomputedPlacement]]] = None
        anchor_occ = 0
        anchor_score = -1e18
        anchor_unplaced = n
        pinned_map: Dict[int, PrecomputedPlacement] = {}
        orig_pin_counts: Counter = Counter()

        if initial_layout is not None:
            init_chosen: List[Optional[PrecomputedPlacement]] = [None] * n
            init_occ = 0
            used_spec = [False] * n
            unmatched_init: List[PlacedItem] = []

            def _try_pin(p: PlacedItem, spec_idx: int) -> bool:
                nonlocal init_occ
                pl_match = pl_lookup[spec_idx].get((p.anchor_x, p.anchor_y, p.rotation))
                if pl_match is not None:
                    cmask = pl_match.cell_mask
                    if (cmask & init_occ) or (cmask & blocked_mask):
                        return False
                    init_chosen[spec_idx] = pl_match
                else:
                    cells = self.geom.item_cells(p.item_id, p.anchor_x, p.anchor_y, p.rotation)
                    cmask = 0
                    for x, y in cells:
                        if not (0 <= x < rows and 0 <= y < cols):
                            return False
                        cmask |= 1 << (x * cols + y)
                    if (cmask & init_occ) or (cmask & blocked_mask):
                        return False
                    mps = tuple(
                        (mx, my)
                        for mx, my in self.geom.item_mount_points(p.item_id, p.anchor_x, p.anchor_y, p.rotation)
                        if 0 <= mx < rows and 0 <= my < cols
                    )
                    mmask = 0
                    for mx, my in mps:
                        mmask |= 1 << (mx * cols + my)
                    pl_match = PrecomputedPlacement(
                        p.item_id, p.anchor_x, p.anchor_y, p.rotation, cmask, mmask, cells, mps
                    )
                    init_chosen[spec_idx] = pl_match
                init_occ |= cmask
                used_spec[spec_idx] = True
                pinned_map[spec_idx] = pl_match
                orig_pin_counts[(specs[spec_idx].item_id, specs[spec_idx].quality, pl_match.anchor_x, pl_match.anchor_y, pl_match.rotation)] += 1
                return True

            # Pass 1: exact (item_id, quality) match
            for p in initial_layout:
                matched_idx = None
                for i, sp in enumerate(specs):
                    if not used_spec[i] and sp.item_id == p.item_id and sp.quality == p.quality:
                        matched_idx = i
                        break
                if matched_idx is not None:
                    _try_pin(p, matched_idx)
                else:
                    unmatched_init.append(p)

            # Pass 2: in-place 1+1 merged upgrades (same item_id, higher quality)
            for p in unmatched_init:
                p_qi = QUALITY_TO_INT[p.quality]
                matched_idx = None
                for i, sp in enumerate(specs):
                    if not used_spec[i] and sp.item_id == p.item_id and QUALITY_TO_INT[sp.quality] > p_qi:
                        matched_idx = i
                        break
                if matched_idx is not None:
                    _try_pin(p, matched_idx)

            # Fit newly bought / unpinned items into remaining open cells (0 existing moves!)
            unpinned_idxs = sorted(
                [i for i in range(n) if not used_spec[i]],
                key=lambda i: (-priorities[i], -areas[i]),
            )
            cur_a_occ = init_occ | blocked_mask
            for i in unpinned_idxs:
                best_pl = None
                best_h = -1e18
                for pl in all_pls[i]:
                    if pl.cell_mask & cur_a_occ:
                        continue
                    hv = self._border_compactness(pl.cell_mask, cur_a_occ, rows, cols)
                    pm = pl.mount_mask
                    pc = pl.cell_mask
                    for j in range(n):
                        pj = init_chosen[j]
                        if pj is not None:
                            if pm & pj.cell_mask:
                                hv += affinity[i][j] * 2.5
                            if pj.mount_mask & pc:
                                hv += affinity[j][i] * 2.5
                    if hv > best_h:
                        best_h = hv
                        best_pl = pl
                if best_pl is not None:
                    init_chosen[i] = best_pl
                    cur_a_occ |= best_pl.cell_mask
                    init_occ |= best_pl.cell_mask

            anchor_score = self._eval_fast(cfgs_all, quals_all, init_chosen, mid, round_num, include_economy, score_cache)
            total_evals += 1

            # Polish ONLY the newly added (unpinned) items so pinned items stay at 0 moves!
            for i in unpinned_idxs:
                old_pl = init_chosen[i]
                base_m = (init_occ ^ old_pl.cell_mask) if old_pl is not None else init_occ
                best_pl = old_pl
                best_sc = anchor_score
                for pl in all_pls[i]:
                    if pl is old_pl or (pl.cell_mask & (base_m | blocked_mask)):
                        continue
                    init_chosen[i] = pl
                    sc = self._eval_fast(cfgs_all, quals_all, init_chosen, mid, round_num, include_economy, score_cache)
                    total_evals += 1
                    if sc > best_sc + 1e-9:
                        best_sc = sc
                        best_pl = pl
                init_chosen[i] = best_pl
                if best_pl is not None:
                    init_occ = base_m | best_pl.cell_mask
                else:
                    init_occ = base_m
                anchor_score = best_sc

            anchor_chosen = list(init_chosen)
            anchor_occ = init_occ
            anchor_unplaced = sum(1 for pl in anchor_chosen if pl is None)
            best_chosen, best_occ, best_score = list(anchor_chosen), anchor_occ, anchor_score

            # Fast return for strictly in-place mode (`max_rearrange_moves == 0`): 0 existing moves!
            if max_rearrange_moves == 0:
                _, best_layout, best_report = self._finalize_state(
                    specs, anchor_chosen, mid, round_num, rows, cols, include_economy
                )
                unplaced = [specs[i] for i in range(n) if anchor_chosen[i] is None]
                return SolveResult(best_layout, best_report, unplaced, time.perf_counter() - t0, total_evals)

        def _count_moved_pinned(cand: Sequence[Optional[PrecomputedPlacement]]) -> int:
            if not pinned_map:
                return 0
            cand_counts: Counter = Counter()
            for idx_c, pl_c in enumerate(cand):
                if pl_c is not None:
                    cand_counts[(specs[idx_c].item_id, specs[idx_c].quality, pl_c.anchor_x, pl_c.anchor_y, pl_c.rotation)] += 1
            kept = sum((cand_counts & orig_pin_counts).values())
            return len(pinned_map) - kept

        def _bounded_local_from_anchor(limit_moves: int) -> Tuple[List[Optional[PrecomputedPlacement]], int, float]:
            """Greedily move at most `limit_moves` existing pinned items from `anchor_chosen` for max gain."""
            nonlocal total_evals
            assert anchor_chosen is not None
            cur = list(anchor_chosen)
            cur_occ = anchor_occ
            cur_sc = anchor_score
            moved_pinned: set[int] = set()

            for _ in range(limit_moves):
                best_gain = 1e-9
                best_move: Optional[Tuple[int, PrecomputedPlacement, int, Optional[int], Optional[PrecomputedPlacement]]] = None
                # Candidate A: relocate 1 pinned item (prefer items with link potential or blocking an unplaced item)
                unplaced_now = [u for u in range(n) if cur[u] is None]
                for i, orig_pl in pinned_map.items():
                    if i in moved_pinned:
                        continue
                    pl_now = cur[i]
                    if pl_now is None:
                        continue
                    has_pot = bool(unplaced_now) or any(
                        cur[j] is not None and (affinity[i][j] > 0.0 or affinity[j][i] > 0.0)
                        for j in range(n)
                        if j != i
                    )
                    if not has_pot:
                        continue
                    base_m = cur_occ ^ pl_now.cell_mask
                    for pl in all_pls[i]:
                        if pl is pl_now or (pl.cell_mask & (base_m | blocked_mask)):
                            continue
                        cur[i] = pl
                        sc = self._eval_fast(cfgs_all, quals_all, cur, mid, round_num, include_economy, score_cache)
                        total_evals += 1
                        # If freeing old slot lets an unplaced item fit, test inserting highest-priority unplaced item!
                        ins_u = None
                        ins_pl = None
                        if unplaced_now:
                            new_occ_tmp = base_m | pl.cell_mask | blocked_mask
                            for u in unplaced_now:
                                fit_u = next((pu for pu in all_pls[u] if not (pu.cell_mask & new_occ_tmp)), None)
                                if fit_u is not None:
                                    cur[u] = fit_u
                                    sc_u = self._eval_fast(cfgs_all, quals_all, cur, mid, round_num, include_economy, score_cache)
                                    total_evals += 1
                                    cur[u] = None
                                    if sc_u > sc:
                                        sc = sc_u
                                        ins_u = u
                                        ins_pl = fit_u
                                    break
                        if sc - cur_sc > best_gain:
                            best_gain = sc - cur_sc
                            best_move = (i, pl, base_m | pl.cell_mask | (ins_pl.cell_mask if ins_pl else 0), ins_u, ins_pl)
                    cur[i] = pl_now
                if best_move is None:
                    break
                mi, mpl, mocc, mu, mupl = best_move
                cur[mi] = mpl
                if mu is not None and mupl is not None:
                    cur[mu] = mupl
                cur_occ = mocc
                cur_sc += best_gain
                moved_pinned.add(mi)
            return cur, cur_occ, cur_sc

        # Fast-path for dense boards with tight move budget (<= 3 moves):
        # Skip unconstrained global SA that moves 10+ items only to be rejected; search bounded local moves directly!
        if anchor_chosen is not None and pinned_map and max_rearrange_moves is not None and max_rearrange_moves <= 3:
            if mode == "fast" or max_rearrange_moves <= 2:
                cand_chosen, _, cand_score = _bounded_local_from_anchor(max_rearrange_moves)
                cand_moved = _count_moved_pinned(cand_chosen)
                cand_unplaced = sum(1 for pl in cand_chosen if pl is None)
                extra_fit = max(0, anchor_unplaced - cand_unplaced)
                req_gain = max(0.0, cand_moved * move_penalty_per_item - extra_fit * 45.0)
                final_chosen = anchor_chosen if (cand_moved > 0 and cand_score <= anchor_score + req_gain + 1e-6) else cand_chosen
                _, best_layout, best_report = self._finalize_state(
                    specs, final_chosen, mid, round_num, rows, cols, include_economy
                )
                unplaced = [specs[i] for i in range(n) if final_chosen[i] is None]
                return SolveResult(best_layout, best_report, unplaced, time.perf_counter() - t0, total_evals)

        # Constructive restarts
        seed_states: List[Tuple[float, List[Optional[PrecomputedPlacement]], int]] = []
        if best_score > -1e17:
            seed_states.append((best_score, list(best_chosen), best_occ))

        for r_i, order in enumerate(orders[:restarts]):
            noise = 0.0 if r_i < 2 else 1.2
            ch, occ = self._greedy_construct(
                specs, order, all_pls, affinity, rows, cols, rng, noise=noise, blocked_mask=blocked_mask
            )
            sc = self._eval_fast(cfgs_all, quals_all, ch, mid, round_num, include_economy, score_cache)
            total_evals += 1
            seed_states.append((sc, ch, occ))
            if sc > best_score:
                best_chosen, best_occ, best_score = list(ch), occ, sc

        # Exact quick polish if n <= 2 (skip SA overhead)
        if n <= 2:
            best_chosen, best_occ, best_score, ev_c = self._polish_local(
                specs, cfgs_all, quals_all, best_chosen, best_occ, all_pls, pl_lookup, affinity,
                mid, round_num, include_economy, max_passes=2, score_cache=score_cache,
            )
            total_evals += ev_c
            _, best_layout, best_report = self._finalize_state(
                specs, best_chosen, mid, round_num, rows, cols, include_economy
            )
            unplaced = [specs[i] for i in range(n) if best_chosen[i] is None]
            return SolveResult(best_layout, best_report, unplaced, time.perf_counter() - t0, total_evals)

        # Simulated Annealing starting from top seed(s)
        seed_states.sort(key=lambda t: -t[0])
        num_sa_runs = 1 if mode == "fast" else (2 if mode == "standard" else 3)
        steps_per_run = max(60, sa_steps // num_sa_runs)

        for run_idx in range(min(num_sa_runs, len(seed_states))):
            cur_score, cur_chosen_raw, cur_occ = seed_states[run_idx]
            cur_chosen = list(cur_chosen_raw)
            t_start = 55.0
            t_end = 0.35

            for step in range(steps_per_run):
                frac = step / max(1, steps_per_run - 1)
                temp = t_start * ((t_end / t_start) ** frac)
                move_r = rng.random()

                placed_idxs = [i for i in range(n) if cur_chosen[i] is not None]
                unplaced_idxs = [i for i in range(n) if cur_chosen[i] is None]

                # Whole-board cluster shift (frees wall-blocked mount points in a single step!)
                if placed_idxs and move_r < 0.08:
                    dr, dc = rng.choice([(-1, 0), (1, 0), (0, -1), (0, 1)])
                    shifted: List[Optional[PrecomputedPlacement]] = list(cur_chosen)
                    new_occ = 0
                    ok_shift = True
                    for idx_p in placed_idxs:
                        pl_old = cur_chosen[idx_p]
                        pl_new = pl_lookup[idx_p].get((pl_old.anchor_x + dr, pl_old.anchor_y + dc, pl_old.rotation))
                        if pl_new is None:
                            ok_shift = False
                            break
                        shifted[idx_p] = pl_new
                        new_occ |= pl_new.cell_mask
                    if ok_shift:
                        sc = self._eval_fast(cfgs_all, quals_all, shifted, mid, round_num, include_economy, score_cache)
                        total_evals += 1
                        if sc >= cur_score or rng.random() < math.exp((sc - cur_score) / temp):
                            cur_chosen, cur_score, cur_occ = shifted, sc, new_occ
                            if sc > best_score:
                                best_chosen, best_occ, best_score = list(cur_chosen), cur_occ, sc
                    continue

                if unplaced_idxs and move_r < 0.25:
                    u = rng.choice(unplaced_idxs)
                    cands_u = [pl for pl in all_pls[u] if not (pl.cell_mask & cur_occ)]
                    if cands_u:
                        new_pl = rng.choice(cands_u)
                        cur_chosen[u] = new_pl
                        new_occ = cur_occ | new_pl.cell_mask
                        sc = self._eval_fast(cfgs_all, quals_all, cur_chosen, mid, round_num, include_economy, score_cache)
                        total_evals += 1
                        if sc >= cur_score or rng.random() < math.exp((sc - cur_score) / temp):
                            cur_score, cur_occ = sc, new_occ
                            if sc > best_score:
                                best_chosen, best_occ, best_score = list(cur_chosen), cur_occ, sc
                        else:
                            cur_chosen[u] = None
                        continue
                    elif placed_idxs and all_pls[u]:
                        pl_u = rng.choice(all_pls[u])
                        blockers = [i for i in placed_idxs if cur_chosen[i].cell_mask & pl_u.cell_mask]
                        if 1 <= len(blockers) <= 2:
                            saved = [(b, cur_chosen[b]) for b in blockers]
                            new_occ = cur_occ
                            for b, bpl in saved:
                                cur_chosen[b] = None
                                new_occ ^= bpl.cell_mask
                            cur_chosen[u] = pl_u
                            new_occ |= pl_u.cell_mask
                            for b, _ in saved:
                                bcands = [p for p in all_pls[b] if not (p.cell_mask & new_occ)]
                                if bcands:
                                    bp = rng.choice(bcands)
                                    cur_chosen[b] = bp
                                    new_occ |= bp.cell_mask
                            sc = self._eval_fast(cfgs_all, quals_all, cur_chosen, mid, round_num, include_economy, score_cache)
                            total_evals += 1
                            if sc >= cur_score or rng.random() < math.exp((sc - cur_score) / temp):
                                cur_score, cur_occ = sc, new_occ
                                if sc > best_score:
                                    best_chosen, best_occ, best_score = list(cur_chosen), cur_occ, sc
                            else:
                                cur_chosen[u] = None
                                for b, bpl in saved:
                                    cur_chosen[b] = bpl
                            continue

                if len(placed_idxs) >= 2 and move_r < 0.50:
                    i, j = rng.sample(placed_idxs, 2)
                    old_i, old_j = cur_chosen[i], cur_chosen[j]
                    base_occ = cur_occ ^ old_i.cell_mask ^ old_j.cell_mask
                    cands_i = [p for p in all_pls[i] if not (p.cell_mask & base_occ)]
                    if not cands_i:
                        continue
                    near_i = [p for p in cands_i if p.cell_mask & old_j.cell_mask]
                    new_i = rng.choice(near_i) if (near_i and rng.random() < 0.7) else rng.choice(cands_i)
                    mid_occ = base_occ | new_i.cell_mask
                    cands_j = [p for p in all_pls[j] if not (p.cell_mask & mid_occ)]
                    if not cands_j:
                        continue
                    near_j = [p for p in cands_j if p.cell_mask & old_i.cell_mask]
                    new_j = rng.choice(near_j) if (near_j and rng.random() < 0.7) else rng.choice(cands_j)
                    cur_chosen[i] = new_i
                    cur_chosen[j] = new_j
                    new_occ = mid_occ | new_j.cell_mask
                    sc = self._eval_fast(cfgs_all, quals_all, cur_chosen, mid, round_num, include_economy, score_cache)
                    total_evals += 1
                    if sc >= cur_score or rng.random() < math.exp((sc - cur_score) / temp):
                        cur_score, cur_occ = sc, new_occ
                        if sc > best_score:
                            best_chosen, best_occ, best_score = list(cur_chosen), cur_occ, sc
                    else:
                        cur_chosen[i] = old_i
                        cur_chosen[j] = old_j
                    continue

                if placed_idxs:
                    i = rng.choice(placed_idxs)
                    old_i = cur_chosen[i]
                    base_occ = cur_occ ^ old_i.cell_mask
                    cands_i = [p for p in all_pls[i] if not (p.cell_mask & base_occ) and p is not old_i]
                    if not cands_i:
                        continue
                    if rng.random() < 0.72:
                        # Fast bitmask-guided multi-partner link selection
                        aff_i = affinity[i]
                        other_info = [
                            (cur_chosen[j].cell_mask, cur_chosen[j].mount_mask, aff_i[j], affinity[j][i])
                            for j in placed_idxs
                            if j != i and (aff_i[j] > 0.0 or affinity[j][i] > 0.0)
                        ]
                        if other_info:
                            best_c = cands_i[0]
                            best_lv = -1e9
                            for p in cands_i:
                                pm = p.mount_mask
                                pc = p.cell_mask
                                s_val = 0.0
                                hits = 0
                                for jc, jm, a1, a2 in other_info:
                                    o1 = a1 if (pm & jc) else 0.0
                                    o2 = a2 if (jm & pc) else 0.0
                                    if o1 > 0.0 or o2 > 0.0:
                                        s_val += o1 + o2
                                        hits += 1
                                        if o1 > 0.0 and o2 > 0.0:
                                            s_val += 1.4
                                if hits >= 2:
                                    s_val += (hits - 1) * 2.2
                                s_val += rng.random() * 0.8
                                if s_val > best_lv:
                                    best_lv = s_val
                                    best_c = p
                            new_i = best_c
                        else:
                            new_i = rng.choice(cands_i)
                    else:
                        new_i = rng.choice(cands_i)
                    cur_chosen[i] = new_i
                    new_occ = base_occ | new_i.cell_mask
                    sc = self._eval_fast(cfgs_all, quals_all, cur_chosen, mid, round_num, include_economy, score_cache)
                    total_evals += 1
                    if sc >= cur_score or rng.random() < math.exp((sc - cur_score) / temp):
                        cur_score, cur_occ = sc, new_occ
                        if sc > best_score:
                            best_chosen, best_occ, best_score = list(cur_chosen), cur_occ, sc
                    else:
                        cur_chosen[i] = old_i

        # Final deterministic steepest-ascent + swap polish on the best found state
        best_chosen, best_occ, best_score, ev_c = self._polish_local(
            specs,
            cfgs_all,
            quals_all,
            list(best_chosen),
            best_occ,
            all_pls,
            pl_lookup,
            affinity,
            mid,
            round_num,
            include_economy,
            max_passes=polish_passes,
            score_cache=score_cache,
        )
        total_evals += ev_c

        # Stability / Move-Cap Gate: prevent dense late-game boards from tearing apart for tiny gains!
        if anchor_chosen is not None and pinned_map:
            cand_chosen = best_chosen
            cand_score = best_score
            cand_moved = _count_moved_pinned(cand_chosen)
            if max_rearrange_moves is not None and cand_moved > max_rearrange_moves:
                # Full SA moved too many items; search bounded local moves from the in-place anchor instead
                cand_chosen, _, cand_score = _bounded_local_from_anchor(max_rearrange_moves)
                cand_moved = _count_moved_pinned(cand_chosen)

            cand_unplaced = sum(1 for pl in cand_chosen if pl is None)
            extra_fit = max(0, anchor_unplaced - cand_unplaced)
            req_gain = max(0.0, cand_moved * move_penalty_per_item - extra_fit * 45.0)
            if cand_moved > 0 and cand_score <= anchor_score + req_gain + 1e-6:
                best_chosen = anchor_chosen
            else:
                best_chosen = cand_chosen

        _, best_layout, best_report = self._finalize_state(
            specs, best_chosen, mid, round_num, rows, cols, include_economy
        )
        unplaced = [specs[i] for i in range(n) if best_chosen[i] is None]
        return SolveResult(best_layout, best_report, unplaced, time.perf_counter() - t0, total_evals)
