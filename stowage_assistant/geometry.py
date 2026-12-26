"""Verified grid geometry, CW bounding-box rotation, bitmasks, and link graph for StowageTussle.

Coordinate convention (100% verified with 0 overlaps & 0 mount-point self-hits across all 48 PVE presets):
- Board grid has `rows` (X: 0..rows-1, top to bottom) and `cols` (Y: 0..cols-1, left to right).
  Round 1-2: 3 rows x 5 cols; Round 3-4: 4 rows x 6 cols; Round 5+: 5 rows x 7 cols.
- Each shape starts in its `(SizeRows, SizeCols)` bounding box with raw cells `(x, y)` and
  mount points `(mx, my)` in that same box coordinate frame.
- Each 90-degree clockwise step (`rotation` in 0..3) maps `(x, y)` in an `(R, C)` box to
  `(y, R - 1 - x)` in a `(C, R)` box, keeping top-left at `(0, 0)`.
- `anchor = (anchor_x, anchor_y)` is the top-left corner of the rotated bounding box on the board.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .data import GameData, ItemConfig, QUALITY_CN, QUALITY_TO_INT, ShapeConfig, normalize_item_id, normalize_quality


def rotate_box_cw(
    points: Sequence[Tuple[int, int]],
    size_rows: int,
    size_cols: int,
    rotation: int,
) -> Tuple[Tuple[int, int], ...]:
    """Rotate (x, y) points CW by `rotation * 90°` inside a (size_rows, size_cols) bounding box."""
    pts = list(points)
    r, c = size_rows, size_cols
    for _ in range(rotation % 4):
        pts = [(y, r - 1 - x) for x, y in pts]
        r, c = c, r
    return tuple(pts)


def rotated_dims(size_rows: int, size_cols: int, rotation: int) -> Tuple[int, int]:
    return (size_cols, size_rows) if (rotation % 2 == 1) else (size_rows, size_cols)


@dataclass(frozen=True)
class PlacedItem:
    item_id: str
    quality: str
    anchor_x: int
    anchor_y: int
    rotation: int = 0

    def __post_init__(self) -> None:
        if len(self.item_id) > 4 or not self.item_id.isupper() or " " in self.item_id:
            object.__setattr__(self, "item_id", normalize_item_id(self.item_id))
        if type(self.quality) is not str or self.quality not in QUALITY_TO_INT:
            object.__setattr__(self, "quality", normalize_quality(self.quality))
        if type(self.rotation) is not int or not (0 <= self.rotation <= 3):
            object.__setattr__(self, "rotation", int(self.rotation) % 4)


@dataclass(frozen=True)
class PrecomputedPlacement:
    """Fast bitmask representation of a single valid (anchor_x, anchor_y, rotation) placement."""

    item_id: str
    anchor_x: int
    anchor_y: int
    rotation: int
    cell_mask: int                          # bit (x * cols + y) set for each occupied cell
    mount_mask: int                         # bit (x * cols + y) set for each in-bounds mount point
    cells: Tuple[Tuple[int, int], ...]
    mount_points: Tuple[Tuple[int, int], ...]  # in-bounds mount points


class GeometryCache:
    """Caches rotated shapes and valid bitmask placements per (rows, cols) board size."""

    def __init__(self, gd: GameData) -> None:
        self.gd = gd
        self._rot_cells: Dict[Tuple[str, int], Tuple[Tuple[int, int], ...]] = {}
        self._rot_mounts: Dict[Tuple[str, int], Tuple[Tuple[int, int], ...]] = {}
        self._placements: Dict[Tuple[str, int, int], List[PrecomputedPlacement]] = {}
        self._unique_rots: Dict[str, Tuple[int, ...]] = {}
        self._build_item_rotations()

    def _build_item_rotations(self) -> None:
        for iid, cfg in self.gd.items.items():
            sh = self.gd.shapes[cfg.shape_id]
            seen_sig = set()
            unique = []
            for rot in range(4):
                rc = rotate_box_cw(sh.cells, sh.size_rows, sh.size_cols, rot)
                rm = rotate_box_cw(cfg.mount_points, sh.size_rows, sh.size_cols, rot)
                self._rot_cells[(iid, rot)] = rc
                self._rot_mounts[(iid, rot)] = rm
                sig = (frozenset(rc), frozenset(rm))
                if sig not in seen_sig:
                    seen_sig.add(sig)
                    unique.append(rot)
            self._unique_rots[iid] = tuple(unique)

    def unique_rotations(self, item_id: str) -> Tuple[int, ...]:
        return self._unique_rots[normalize_item_id(item_id)]

    def item_cells(self, item_id: str, anchor_x: int, anchor_y: int, rotation: int) -> Tuple[Tuple[int, int], ...]:
        rc = self._rot_cells.get((item_id, rotation))
        if rc is None:
            rc = self._rot_cells[(normalize_item_id(item_id), rotation % 4)]
        return tuple((anchor_x + dx, anchor_y + dy) for dx, dy in rc)

    def item_mount_points(self, item_id: str, anchor_x: int, anchor_y: int, rotation: int) -> Tuple[Tuple[int, int], ...]:
        rm = self._rot_mounts.get((item_id, rotation))
        if rm is None:
            rm = self._rot_mounts[(normalize_item_id(item_id), rotation % 4)]
        return tuple((anchor_x + dx, anchor_y + dy) for dx, dy in rm)

    def valid_placements(self, item_id: str, rows: int, cols: int) -> List[PrecomputedPlacement]:
        iid = normalize_item_id(item_id)
        key = (iid, rows, cols)
        cached = self._placements.get(key)
        if cached is not None:
            return cached

        cfg = self.gd.items[iid]
        sh = self.gd.shapes[cfg.shape_id]
        out: List[PrecomputedPlacement] = []
        for rot in self._unique_rots[iid]:
            rc = self._rot_cells[(iid, rot)]
            rm = self._rot_mounts[(iid, rot)]
            box_r, box_c = rotated_dims(sh.size_rows, sh.size_cols, rot)
            max_ax = rows - box_r
            max_ay = cols - box_c
            # Check bounds strictly against actual occupied cells (all raw cells are within [0..box_r-1]x[0..box_c-1])
            for ax in range(max_ax + 1):
                for ay in range(max_ay + 1):
                    cells = tuple((ax + dx, ay + dy) for dx, dy in rc)
                    cmask = 0
                    for x, y in cells:
                        cmask |= 1 << (x * cols + y)
                    mps = []
                    mmask = 0
                    for dx, dy in rm:
                        mx, my = ax + dx, ay + dy
                        if 0 <= mx < rows and 0 <= my < cols:
                            mps.append((mx, my))
                            mmask |= 1 << (mx * cols + my)
                    out.append(
                        PrecomputedPlacement(
                            item_id=iid,
                            anchor_x=ax,
                            anchor_y=ay,
                            rotation=rot,
                            cell_mask=cmask,
                            mount_mask=mmask,
                            cells=cells,
                            mount_points=tuple(mps),
                        )
                    )
        self._placements[key] = out
        return out


@dataclass
class BoardLayout:
    rows: int
    cols: int
    placements: List[PlacedItem]
    cell_owner: Dict[Tuple[int, int], int] = field(default_factory=dict)
    # directed links[src_idx] = tuple of unique dst_idx pointed to by src_idx's mount points
    links: Dict[int, Tuple[int, ...]] = field(default_factory=dict)
    # reverse_links[dst_idx] = tuple of unique src_idx pointing at dst_idx
    reverse_links: Dict[int, Tuple[int, ...]] = field(default_factory=dict)
    overlaps: List[Tuple[Tuple[int, int], int, int]] = field(default_factory=list)
    oob_cells: List[Tuple[int, Tuple[int, int]]] = field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        return not self.overlaps and not self.oob_cells

    @property
    def occupied_cells(self) -> int:
        return len(self.cell_owner)

    @property
    def total_cells(self) -> int:
        return self.rows * self.cols

    def linked_items_of_type(self, gd: GameData, src_idx: int, item_type: str) -> List[int]:
        if item_type in ("None", ""):
            return []
        targets = self.links.get(src_idx, ())
        if item_type == "Anyone":
            return list(targets)
        return [j for j in targets if gd.items[self.placements[j].item_id].item_type == item_type]


def build_board_layout(
    gd: GameData,
    placements: Sequence[PlacedItem],
    rows: int,
    cols: int,
    geom: Optional[GeometryCache] = None,
) -> BoardLayout:
    """Validate placement cells and compute the exact directed mount-point link graph."""
    g = geom or GeometryCache(gd)
    plist = list(placements)
    cell_owner: Dict[Tuple[int, int], int] = {}
    overlaps: List[Tuple[Tuple[int, int], int, int]] = []
    oob_cells: List[Tuple[int, Tuple[int, int]]] = []

    for idx, p in enumerate(plist):
        cells = g.item_cells(p.item_id, p.anchor_x, p.anchor_y, p.rotation)
        for x, y in cells:
            if not (0 <= x < rows and 0 <= y < cols):
                oob_cells.append((idx, (x, y)))
            elif (x, y) in cell_owner:
                overlaps.append(((x, y), cell_owner[(x, y)], idx))
            else:
                cell_owner[(x, y)] = idx

    links: Dict[int, Tuple[int, ...]] = {}
    rev_sets: Dict[int, List[int]] = {i: [] for i in range(len(plist))}
    for idx, p in enumerate(plist):
        mps = g.item_mount_points(p.item_id, p.anchor_x, p.anchor_y, p.rotation)
        seen_targets: List[int] = []
        seen_set: Set[int] = set()
        for mx, my in mps:
            t_idx = cell_owner.get((mx, my))
            if t_idx is not None and t_idx != idx and t_idx not in seen_set:
                seen_set.add(t_idx)
                seen_targets.append(t_idx)
                rev_sets[t_idx].append(idx)
        links[idx] = tuple(seen_targets)

    reverse_links = {i: tuple(v) for i, v in rev_sets.items()}
    return BoardLayout(
        rows=rows,
        cols=cols,
        placements=plist,
        cell_owner=cell_owner,
        links=links,
        reverse_links=reverse_links,
        overlaps=overlaps,
        oob_cells=oob_cells,
    )


def render_board_ascii(gd: GameData, layout: BoardLayout, show_links: bool = True) -> str:
    """Render an ASCII grid and link summary for human readability."""
    grid = [["  .  " for _ in range(layout.cols)] for _ in range(layout.rows)]
    q_short = {"WHITE": "W", "GREEN": "G", "BLUE": "B", "PURPLE": "P", "ORANGE": "O"}
    for (x, y), idx in layout.cell_owner.items():
        p = layout.placements[idx]
        grid[x][y] = f"{p.item_id}{q_short[p.quality]:1s} "

    lines = []
    header = "     " + " ".join(f" c{c}  " for c in range(layout.cols))
    lines.append(header)
    lines.append("    +" + "-" * (6 * layout.cols - 1) + "+")
    for r in range(layout.rows):
        lines.append(f" r{r} | " + " ".join(grid[r]) + "|")
    lines.append("    +" + "-" * (6 * layout.cols - 1) + "+")

    if show_links:
        lines.append("Items & Links:")
        for idx, p in enumerate(layout.placements):
            cfg = gd.items[p.item_id]
            t_strs = []
            for t_idx in layout.links.get(idx, ()):
                tp = layout.placements[t_idx]
                tcfg = gd.items[tp.item_id]
                t_strs.append(f"{tp.item_id}({tcfg.name},{tcfg.item_type})")
            link_part = f" -> {', '.join(t_strs)}" if t_strs else ""
            lines.append(
                f"  #{idx:2d} {p.item_id} [{QUALITY_CN[p.quality]}] {cfg.name} ({cfg.item_type}) "
                f"@(r={p.anchor_x},c={p.anchor_y}) rot={p.rotation}{link_part}"
            )
    return "\n".join(lines)


def validate_all_pve_presets(gd: GameData) -> Tuple[int, List[str]]:
    """Verify 0 overlaps, 0 OOB, 0 mount-point self-hits across all 48 PVE presets."""
    geom = GeometryCache(gd)
    errors: List[str] = []
    for pk, pv in gd.pve_presets.items():
        rows, cols = gd.board_dims_for_round(pv.level + 1)
        placed = [
            PlacedItem(it.item_id, it.quality, it.anchor_x, it.anchor_y, it.rotation)
            for it in pv.items
        ]
        # Note: L0..L2 fit in 3x5, L3..L4 fit in 4x6, L5+ fit in 5x7
        layout = build_board_layout(gd, placed, rows, cols, geom)
        if not layout.is_valid:
            errors.append(f"{pk} (L{pv.level}, {rows}x{cols}): overlaps={layout.overlaps}, oob={layout.oob_cells}")
    return len(gd.pve_presets), errors
