"""Pure-Python + Pillow visual board & warehouse item recognizer for StowageTussle.

Reads the live backpack (3x5 / 4x6 / 5x7) and warehouse (3x7) directly from a read-only
`PrintWindow` game frame with zero OpenCV/NumPy dependencies:
- Compact 12x12 per-cell gamma-corrected descriptors (`item_signatures.json`, ~156 KB)
- Link-beam immune robust Huber-L1 + RGB Pearson NCC scoring
- Exact-cover MRV branch-and-bound tiling over visually occupied cells (~150-250ms full 5x7 board)
- Full-resolution outer silhouette halo sampling for 100% quality border classification
- Sub-millisecond `verify_item_location()` to distinguish backpack vs warehouse drops
"""

from __future__ import annotations

import base64
import json
import math
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .data import GameData
from .geometry import GeometryCache, PlacedItem
from .paths import resolve_signatures_path
from .ui_calib import (
    ClientWindowRect,
    GridOccupancy,
    capture_game_client,
    scan_live_grid_occupancy,
)

# Relative vertical shift from bright-run tile center to true UE5 item icon center (~3.85px at 1080p)
ICON_Y_OFFSET_RATIO = 0.05


@dataclass(frozen=True)
class VisualBoardScan:
    rows: int
    cols: int
    board_items: List[PlacedItem]
    wh_items: List[PlacedItem]
    unmatched_board_mask: int
    unmatched_wh_mask: int
    elapsed_ms: float


def _rot_patch_cw(
    pixels: List[Tuple[int, int, int, int]],
    w: int,
    h: int,
    k: int,
) -> Tuple[List[Tuple[int, int, int, int]], int, int]:
    """Rotate flat RGBA list (w*h) clockwise by k*90 degrees."""
    k %= 4
    if k == 0:
        return pixels, w, h
    if k == 1:
        nw, nh = h, w
        out = [pixels[0]] * (nw * nh)
        for y in range(h):
            row_off = y * w
            dst_x = h - 1 - y
            for x in range(w):
                out[x * nw + dst_x] = pixels[row_off + x]
        return out, nw, nh
    if k == 2:
        return pixels[::-1], w, h
    nw, nh = h, w
    out = [pixels[0]] * (nw * nh)
    for y in range(h):
        row_off = y * w
        for x in range(w):
            out[(w - 1 - x) * nw + y] = pixels[row_off + x]
    return out, nw, nh


def _rot_pt_cw(x: int, y: int, sz: int, k: int) -> Tuple[int, int]:
    k %= 4
    if k == 0:
        return x, y
    if k == 1:
        return sz - 1 - y, x
    if k == 2:
        return sz - 1 - x, sz - 1 - y
    return y, sz - 1 - x


class BoardVisionRecognizer:
    """Lazy-loaded pure-Python visual recognizer for all 69 StowageTussle items."""

    def __init__(
        self,
        gd: GameData,
        geom: GeometryCache,
        signatures_path: Optional[Path] = None,
    ) -> None:
        self.gd = gd
        self.geom = geom
        self.signatures_path = signatures_path or resolve_signatures_path()
        self._lock = threading.Lock()
        self._loaded = False
        self._csz = 12
        self._hsz = 38
        # (item_id, rot) -> (cell_data_map, rel_cells_tuple, box_r, box_c)
        # cell_data_map[(dr, dc)] = (fg_idx, fg_rgb, bg_idx, halo_norm_pts)
        self._templates: Dict[
            Tuple[str, int],
            Tuple[
                Dict[Tuple[int, int], Tuple[List[int], List[Tuple[int, int, int]], List[int], List[Tuple[float, float]]]],
                Tuple[Tuple[int, int], ...],
                int,
                int,
            ],
        ] = {}

    @property
    def is_available(self) -> bool:
        return self.signatures_path.exists()

    def _ensure_loaded(self) -> bool:
        if self._loaded:
            return bool(self._templates)
        with self._lock:
            if self._loaded:
                return bool(self._templates)
            self._loaded = True
            if not self.signatures_path.exists():
                return False
            try:
                raw_doc = json.loads(self.signatures_path.read_text(encoding="utf-8"))
                csz = int(raw_doc.get("cell_sz", 12))
                hsz = int(raw_doc.get("halo_sz", 38))
                self._csz = csz
                self._hsz = hsz
                items_map = raw_doc.get("items", {})
                templates = {}
                for iid, info in items_map.items():
                    if iid not in self.gd.items:
                        continue
                    br0 = int(info["br"])
                    bc0 = int(info["bc"])
                    raw_bytes = base64.b64decode(info["rgba"])
                    pix0 = [
                        (raw_bytes[i], raw_bytes[i + 1], raw_bytes[i + 2], raw_bytes[i + 3])
                        for i in range(0, len(raw_bytes), 4)
                    ]
                    w0, h0 = bc0 * csz, br0 * csz
                    halos0: Dict[Tuple[int, int], List[Tuple[int, int]]] = {}
                    for k_rc, b64h in info.get("halos", {}).items():
                        r0_s, c0_s = k_rc.split(",")
                        hb = base64.b64decode(b64h)
                        halos0[(int(r0_s), int(c0_s))] = [(hb[i], hb[i + 1]) for i in range(0, len(hb), 2)]

                    for rot in range(4):
                        pix, nw, nh = _rot_patch_cw(pix0, w0, h0, rot)
                        bc, br = nw // csz, nh // csz
                        rel_cells = tuple(self.geom.item_cells(iid, 0, 0, rot))
                        cell_data = {}
                        for r, c in rel_cells:
                            sub = [
                                pix[(r * csz + yy) * nw + (c * csz + xx)]
                                for yy in range(csz)
                                for xx in range(csz)
                            ]
                            alpha_g = [p[3] for p in sub]
                            fg_idx: List[int] = []
                            fg_rgb: List[Tuple[int, int, int]] = []
                            bg_idx: List[int] = []
                            for idx, (rr, gg, bb, aa) in enumerate(sub):
                                if aa >= 180:
                                    fg_idx.append(idx)
                                    fg_rgb.append((rr, gg, bb))
                                elif aa < 40:
                                    yy, xx = divmod(idx, csz)
                                    near = False
                                    for dy in (-1, 0, 1):
                                        ny = yy + dy
                                        if not (0 <= ny < csz):
                                            continue
                                        for dx in (-1, 0, 1):
                                            nx = xx + dx
                                            if 0 <= nx < csz and alpha_g[ny * csz + nx] >= 120:
                                                near = True
                                                break
                                        if near:
                                            break
                                    if not near:
                                        bg_idx.append(idx)

                            if rot == 0:
                                r0, c0 = r, c
                            elif rot == 1:
                                r0, c0 = br0 - 1 - c, r
                            elif rot == 2:
                                r0, c0 = br0 - 1 - r, bc0 - 1 - c
                            else:
                                r0, c0 = c, bc0 - 1 - r
                            h_pts = []
                            for hx, hy in halos0.get((r0, c0), []):
                                rx, ry = _rot_pt_cw(hx, hy, hsz, rot)
                                h_pts.append((rx / hsz, ry / hsz))
                            cell_data[(r, c)] = (fg_idx, fg_rgb, bg_idx, h_pts)
                        templates[(iid, rot)] = (cell_data, rel_cells, br, bc)
                self._templates = templates
                return bool(self._templates)
            except Exception:
                self._templates = {}
                return False

    def _score_cell(
        self,
        live_dat: Sequence[Tuple[int, int, int]],
        fg_idx: Sequence[int],
        fg_rgb: Sequence[Tuple[int, int, int]],
        bg_idx: Sequence[int],
    ) -> float:
        if not fg_idx:
            return -1.0
        n = 0
        sum_l1 = 0.0
        la: List[int] = []
        ca: List[int] = []
        for idx, (cr, cg, cb) in zip(fg_idx, fg_rgb):
            lr, lg, lb = live_dat[idx]
            # Skip bright golden/white link-beam glare unless template itself is bright warm/white
            if (
                (lr > 235 and lg > 225 and lb > 175)
                or (lr > 225 and lg > 195 and (lr - lb) > 55)
            ) and not (cr > 205 and cg > 185):
                continue
            diff = abs(lr - cr) + abs(lg - cg) + abs(lb - cb)
            sum_l1 += diff if diff < 150 else 150
            la.append(lr)
            la.append(lg)
            la.append(lb)
            ca.append(cr)
            ca.append(cg)
            ca.append(cb)
            n += 1
        if n < max(4, len(fg_idx) // 4):
            return -1.0
        l1_sim = max(0.0, 1.0 - (sum_l1 / n) / 170.0)
        m = len(la)
        ml = sum(la) / m
        mc = sum(ca) / m
        num = dl = dc = 0.0
        for a, b in zip(la, ca):
            da = a - ml
            db = b - mc
            num += da * db
            dl += da * da
            dc += db * db
        corr = num / (math.sqrt(dl * dc) + 1e-6)
        if bg_idx:
            bg_ok = 0
            for idx in bg_idx:
                lr, lg, lb = live_dat[idx]
                luma = (lr + lg + lb) / 3.0
                if (140.0 <= luma <= 238.0 and (max(lr, lg, lb) - min(lr, lg, lb)) < 42) or (
                    lr > 225 and lg > 200
                ):
                    bg_ok += 1
            bg_bonus = 0.14 * (bg_ok / len(bg_idx))
        else:
            bg_bonus = 0.07
        return 0.52 * l1_sim + 0.48 * max(-0.2, corr) + bg_bonus

    def _detect_quality(
        self,
        im: Any,
        col0_x: float,
        row0_y_adj: float,
        pitch_x: float,
        pitch_y: float,
        iid: str,
        rot: int,
        ar: int,
        ac: int,
    ) -> str:
        cell_data, rel_cells, _, _ = self._templates[(iid, rot)]
        px = im.load()
        W, H = im.size
        votes = {"ORANGE": 0, "PURPLE": 0, "BLUE": 0, "GREEN": 0}
        tot = 0
        for dr, dc in rel_cells:
            h_pts = cell_data[(dr, dc)][3]
            x0 = col0_x + (ac + dc - 0.5) * pitch_x
            y0 = row0_y_adj + (ar + dr - 0.5) * pitch_y
            for fx, fy in h_pts:
                ix = min(W - 1, max(0, int(round(x0 + fx * pitch_x))))
                iy = min(H - 1, max(0, int(round(y0 + fy * pitch_y))))
                r, g, b = px[ix, iy]
                tot += 1
                mx, mn = max(r, g, b), min(r, g, b)
                d = mx - mn
                v = mx / 255.0
                s = (d / mx) if mx > 0 else 0.0
                if s < 0.34 or v < 0.35:
                    continue
                if d == 0:
                    h = 0.0
                elif mx == r:
                    h = (60.0 * ((g - b) / d)) % 360.0
                elif mx == g:
                    h = (60.0 * ((b - r) / d) + 120.0) % 360.0
                else:
                    h = (60.0 * ((r - g) / d) + 240.0) % 360.0
                if 30.0 <= h <= 62.0 and s >= 0.55 and v >= 0.55 and b < 135:
                    votes["ORANGE"] += 1
                elif 260.0 <= h <= 340.0 and s >= 0.35 and v >= 0.42:
                    votes["PURPLE"] += 1
                elif 195.0 <= h <= 255.0 and s >= 0.40 and v >= 0.42:
                    votes["BLUE"] += 1
                elif 95.0 <= h <= 165.0 and s >= 0.42 and v >= 0.42:
                    votes["GREEN"] += 1

        top_q = max(votes, key=lambda k: votes[k])
        if votes[top_q] < max(4, int(tot * 0.06)):
            return "WHITE"
        if top_q == "ORANGE":
            for other in ("PURPLE", "BLUE", "GREEN"):
                if votes[other] >= max(6, int(votes["ORANGE"] * 0.65)):
                    return other
        return top_q

    def recognize_region(
        self,
        im: Any,
        rows: int,
        cols: int,
        col0_x: float,
        row0_y: float,
        pitch_x: float,
        pitch_y: float,
        occ_mask: int,
        min_cell_score: float = 0.44,
        min_item_score: float = 0.64,
    ) -> Tuple[List[PlacedItem], int]:
        """Recognize non-overlapping items covering `occ_mask` inside a `(rows x cols)` grid.

        Returns `(placed_items, unmatched_occ_mask)`.
        """
        if occ_mask == 0 or not self._ensure_loaded():
            return [], occ_mask

        from PIL import Image

        csz = self._csz
        y_adj = row0_y + ICON_Y_OFFSET_RATIO * pitch_y
        W, H = im.size

        occ_cells = set()
        live_cells: Dict[Tuple[int, int], List[Tuple[int, int, int]]] = {}
        for r in range(rows):
            for c in range(cols):
                if not (occ_mask & (1 << (r * cols + c))):
                    continue
                occ_cells.add((r, c))
                x0 = max(0, int(round(col0_x + (c - 0.5) * pitch_x)))
                y0 = max(0, int(round(y_adj + (r - 0.5) * pitch_y)))
                x1 = min(W, int(round(col0_x + (c + 0.5) * pitch_x)))
                y1 = min(H, int(round(y_adj + (r + 0.5) * pitch_y)))
                if x1 - x0 < 6 or y1 - y0 < 6:
                    continue
                dat = list(
                    im.crop((x0, y0, x1, y1))
                    .resize((csz, csz), Image.Resampling.BILINEAR)
                    .get_flattened_data()
                )
                live_cells[(r, c)] = dat

        cands: List[Tuple[float, float, int, str, int, int, int, Tuple[Tuple[int, int], ...]]] = []
        for (iid, rot), (cell_data, rel_cells, br, bc) in self._templates.items():
            for ar in range(rows - br + 1):
                for ac in range(cols - bc + 1):
                    abs_cells = tuple((ar + dr, ac + dc) for dr, dc in rel_cells)
                    if not all(rc in live_cells for rc in abs_cells):
                        continue
                    cell_scores: List[float] = []
                    bad = False
                    for dr, dc in rel_cells:
                        fg_idx, fg_rgb, bg_idx, _ = cell_data[(dr, dc)]
                        sc = self._score_cell(live_cells[(ar + dr, ac + dc)], fg_idx, fg_rgb, bg_idx)
                        if sc < min_cell_score:
                            bad = True
                            break
                        cell_scores.append(sc)
                    if bad:
                        continue
                    avg_sc = sum(cell_scores) / len(cell_scores)
                    if avg_sc < min_item_score:
                        continue
                    total_sc = sum(cell_scores) + 0.04 * (len(abs_cells) - 1)
                    mask = 0
                    for r, c in abs_cells:
                        mask |= 1 << (r * cols + c)
                    cands.append((total_sc, avg_sc, mask, iid, rot, ar, ac, abs_cells))

        by_bit: Dict[int, List[Tuple[float, float, int, str, int, int, int, Tuple[Tuple[int, int], ...]]]] = {}
        for c_item in cands:
            for r, c in c_item[7]:
                by_bit.setdefault(1 << (r * cols + c), []).append(c_item)
        for b in by_bit:
            by_bit[b].sort(key=lambda x: (-x[1], -x[0]))
            by_bit[b] = by_bit[b][:8]

        cell_ub = {b: (lst[0][1] + 0.05 if lst else 0.0) for b, lst in by_bit.items()}
        best_sol: List[Tuple[float, float, int, str, int, int, int, Tuple[Tuple[int, int], ...]]] = []
        best_score = -1e9
        nodes = 0

        def dfs(
            rem_mask: int,
            cur_score: float,
            cur_sol: List[Tuple[float, float, int, str, int, int, int, Tuple[Tuple[int, int], ...]]],
        ) -> None:
            nonlocal best_sol, best_score, nodes
            nodes += 1
            if nodes > 22000:
                return
            if rem_mask == 0:
                if cur_score > best_score:
                    best_score = cur_score
                    best_sol = list(cur_sol)
                return
            ub = cur_score
            tm = rem_mask
            while tm:
                lsb = tm & -tm
                ub += cell_ub.get(lsb, 0.0)
                tm ^= lsb
            if ub <= best_score:
                return

            best_bit = 0
            best_opts = None
            tm = rem_mask
            while tm:
                lsb = tm & -tm
                opts = [c for c in by_bit.get(lsb, []) if (c[2] & rem_mask) == c[2]]
                if best_opts is None or len(opts) < len(best_opts):
                    best_bit = lsb
                    best_opts = opts
                    if len(opts) <= 1:
                        break
                tm ^= lsb
            if not best_opts:
                # Leave obscured/unrecognized cell unmatched rather than aborting entire board
                dfs(rem_mask ^ best_bit, cur_score - 0.15, cur_sol)
                return
            for cand in best_opts:
                cur_sol.append(cand)
                dfs(rem_mask ^ cand[2], cur_score + cand[0], cur_sol)
                cur_sol.pop()
            # Also allow skipping this cell if all candidates are borderline
            if best_opts[0][1] < 0.72:
                dfs(rem_mask ^ best_bit, cur_score - 0.15, cur_sol)

        dfs(occ_mask, 0.0, [])

        matched_mask = 0
        out_items: List[PlacedItem] = []
        for cand in sorted(best_sol, key=lambda x: (x[5], x[6])):
            _, _, mask, iid, rot, ar, ac, _ = cand
            matched_mask |= mask
            qual = self._detect_quality(im, col0_x, y_adj, pitch_x, pitch_y, iid, rot, ar, ac)
            out_items.append(PlacedItem(iid, qual, ar, ac, rot))

        return out_items, (occ_mask & ~matched_mask)

    def score_item_at(
        self,
        im: Any,
        win: ClientWindowRect,
        item: PlacedItem,
        in_warehouse: bool = False,
    ) -> float:
        """Fast (<1ms) match score for a single `PlacedItem` at its exact backpack or warehouse cells."""
        if not self._ensure_loaded():
            return -1.0
        key = (item.item_id, item.rotation % 4)
        if key not in self._templates:
            return -1.0
        from PIL import Image

        pr = win.active_profile()
        rows, cols = (3, 7) if in_warehouse else (5, 7)
        row0_y = pr.wh_row0_y if in_warehouse else pr.bag_row0_y
        pitch_y = pr.wh_pitch_y if in_warehouse else pr.pitch_y
        y_adj = row0_y + ICON_Y_OFFSET_RATIO * pitch_y
        W, H = im.size
        csz = self._csz

        cell_data, rel_cells, _, _ = self._templates[key]
        scores: List[float] = []
        for dr, dc in rel_cells:
            r, c = item.anchor_x + dr, item.anchor_y + dc
            if not (0 <= r < rows and 0 <= c < cols):
                return -1.0
            x0 = max(0, int(round(pr.col0_x + (c - 0.5) * pr.pitch_x)))
            y0 = max(0, int(round(y_adj + (r - 0.5) * pitch_y)))
            x1 = min(W, int(round(pr.col0_x + (c + 0.5) * pr.pitch_x)))
            y1 = min(H, int(round(y_adj + (r + 0.5) * pitch_y)))
            if x1 - x0 < 6 or y1 - y0 < 6:
                return -1.0
            dat = list(
                im.crop((x0, y0, x1, y1))
                .resize((csz, csz), Image.Resampling.BILINEAR)
                .get_flattened_data()
            )
            fg_idx, fg_rgb, bg_idx, _ = cell_data[(dr, dc)]
            scores.append(self._score_cell(dat, fg_idx, fg_rgb, bg_idx))
        return (sum(scores) / len(scores)) if scores else -1.0

    def verify_item_location(
        self,
        win: ClientWindowRect,
        item: PlacedItem,
        client_im: Optional[Any] = None,
    ) -> Optional[str]:
        """Distinguish whether `item` visually resides in `'backpack'`, `'warehouse'`, or `None`."""
        im = client_im if client_im is not None else capture_game_client(win)
        if im is None:
            return None
        b_sc = self.score_item_at(im, win, item, in_warehouse=False)
        w_sc = self.score_item_at(im, win, item, in_warehouse=True) if item.anchor_x <= 2 else -1.0
        if w_sc >= 0.68 and w_sc > b_sc + 0.12:
            return "warehouse"
        if b_sc >= 0.65 and b_sc >= w_sc:
            return "backpack"
        if w_sc >= 0.65:
            return "warehouse"
        return None

    def scan_live_board(
        self,
        win: ClientWindowRect,
        client_im: Optional[Any] = None,
        occ: Optional[GridOccupancy] = None,
        known_board: Optional[Sequence[PlacedItem]] = None,
        known_wh: Optional[Sequence[PlacedItem]] = None,
        full_rescan: bool = False,
    ) -> Optional[VisualBoardScan]:
        """Scan live game frame and return recognized backpack + warehouse items.

        When `full_rescan=False`, preserves visually-valid items in `known_board`/`known_wh`
        and only runs template recognition on untracked occupied cells.
        """
        t0 = time.perf_counter()
        im = client_im if client_im is not None else capture_game_client(win)
        if im is None:
            return None
        if occ is None:
            occ = scan_live_grid_occupancy(win, client_im=im)
        if occ is None:
            return None

        pr = win.active_profile()
        rows, cols = occ.rows, occ.cols

        kept_b: List[PlacedItem] = []
        known_b_mask = 0
        if not full_rescan and known_board:
            for p in known_board:
                cells = self.geom.item_cells(p.item_id, p.anchor_x, p.anchor_y, p.rotation)
                if not cells or any(r < 0 or r >= rows or c < 0 or c >= cols for r, c in cells):
                    continue
                pm = 0
                for r, c in cells:
                    pm |= 1 << (r * cols + c)
                if (pm & occ.board_free_mask) != 0 or (pm & known_b_mask) != 0:
                    continue
                kept_b.append(p)
                known_b_mask |= pm

        kept_w: List[PlacedItem] = []
        known_w_mask = 0
        if not full_rescan and known_wh:
            for w in known_wh:
                cells = self.geom.item_cells(w.item_id, w.anchor_x, w.anchor_y, w.rotation)
                if not cells or any(r < 0 or r >= 3 or c < 0 or c >= 7 for r, c in cells):
                    continue
                wm = 0
                for r, c in cells:
                    wm |= 1 << (r * 7 + c)
                if (wm & occ.wh_free_mask) != 0 or (wm & known_w_mask) != 0:
                    continue
                kept_w.append(w)
                known_w_mask |= wm

        scan_b_mask = occ.board_occ_mask if full_rescan else (occ.board_occ_mask & ~known_b_mask)
        scan_w_mask = occ.wh_occ_mask if full_rescan else (occ.wh_occ_mask & ~known_w_mask)

        new_b, unm_b = self.recognize_region(
            im, rows, cols, pr.col0_x, pr.bag_row0_y, pr.pitch_x, pr.pitch_y, scan_b_mask
        )
        new_w, unm_w = self.recognize_region(
            im, 3, 7, pr.col0_x, pr.wh_row0_y, pr.pitch_x, pr.wh_pitch_y, scan_w_mask
        )

        final_b = (new_b if full_rescan else (kept_b + new_b))
        final_w = (new_w if full_rescan else (kept_w + new_w))
        return VisualBoardScan(
            rows=rows,
            cols=cols,
            board_items=final_b,
            wh_items=final_w,
            unmatched_board_mask=unm_b,
            unmatched_wh_mask=unm_w,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )
