"""Collision-free external UI automation & live passive-capture execution for StowageTussle.

Zero process injection / zero memory tampering / zero forged RPCs:
- Reads live shop, gold, and board state passively via Npcap UDP capture.
- Computes optimal buy / merge / sell / placement via ShopAdvisor + BoardSolver.
- Generates collision-free drag/dragrot sequences (automatically staging colliding items
  through the 3x7 warehouse) and executes them via standard Windows SendInput mouse events
  either directly (when current process is elevated as Administrator) or through `tools/elev_input.py`.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from .data import GameData, INT_TO_QUALITY, QUALITY_CN, QUALITY_TO_INT
from .geometry import GeometryCache, PlacedItem
from .live_capture import ROOT_DIR
from .shop import ActionOption, ShopOffer
from .ui_calib import (
    ClientWindowRect,
    enable_dpi_awareness,
    item_drop_screen_pos,
    item_grab_cell_and_pos,
    item_grab_screen_pos,
    send_elev_commands,
)

ELEV_CMD_PATH = ROOT_DIR / "tools" / "elev_cmd.txt"
ELEV_LOG_PATH = ROOT_DIR / "tools" / "elev_log.txt"

WH_ROWS = 3
WH_COLS = 7

# --- Direct Win32 SendInput support (used when current process is elevated Administrator) ---
_u32 = ctypes.windll.user32
_INPUT_MOUSE = 0
_MOUSEEVENTF_MOVE = 0x0001
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_WHEEL = 0x0800
_VK_ESCAPE = 0x1B


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("union", _INPUT_UNION)]


def is_current_process_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _send_mouse(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> None:
    inp = _INPUT()
    inp.type = _INPUT_MOUSE
    inp.union.mi = _MOUSEINPUT(dx, dy, data, flags, 0, None)
    _u32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def _esc_pressed() -> bool:
    return bool(_u32.GetAsyncKeyState(_VK_ESCAPE) & 0x8000)


def focus_game_window(title: str = "异环") -> bool:
    """Bring the game window to foreground so the first click/drag is not swallowed."""
    found: List[int] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _cb(hwnd: int, _lp: int) -> bool:
        if not _u32.IsWindowVisible(hwnd):
            return True
        n = _u32.GetWindowTextLengthW(hwnd)
        if n > 0:
            buf = ctypes.create_unicode_buffer(n + 1)
            _u32.GetWindowTextW(hwnd, buf, n + 1)
            if buf.value.strip() == title:
                found.append(int(hwnd))
                return False
        return True

    _u32.EnumWindows(_cb, 0)
    if not found:
        return False
    hwnd = found[0]
    if _u32.IsIconic(hwnd):
        _u32.ShowWindow(hwnd, 9)  # SW_RESTORE
    fg = _u32.GetForegroundWindow()
    if fg != hwnd:
        cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        fg_tid = _u32.GetWindowThreadProcessId(fg, None) if fg else 0
        tgt_tid = _u32.GetWindowThreadProcessId(hwnd, None)
        if fg_tid and fg_tid != cur_tid:
            _u32.AttachThreadInput(cur_tid, fg_tid, True)
        if tgt_tid and tgt_tid != cur_tid:
            _u32.AttachThreadInput(cur_tid, tgt_tid, True)
        _u32.BringWindowToTop(hwnd)
        _u32.SetForegroundWindow(hwnd)
        if fg_tid and fg_tid != cur_tid:
            _u32.AttachThreadInput(cur_tid, fg_tid, False)
        if tgt_tid and tgt_tid != cur_tid:
            _u32.AttachThreadInput(cur_tid, tgt_tid, False)
        time.sleep(0.14)
    return True


def execute_direct_commands(
    commands: Sequence[str],
    stop_event: Optional[threading.Event] = None,
) -> Tuple[bool, str]:
    """Execute elev_input command list directly in-process via Win32 SendInput (requires Admin for elevated game)."""
    enable_dpi_awareness()
    for raw in commands:
        if (stop_event is not None and stop_event.is_set()) or _esc_pressed():
            _send_mouse(_MOUSEEVENTF_LEFTUP)
            return False, "已紧急停止（按下 ESC 或点击停止）。"
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        p = line.split()
        op = p[0]
        if op == "focus":
            focus_game_window(" ".join(p[1:]) if len(p) > 1 else "异环")
        elif op in ("click", "rclick", "dclick"):
            x, y = int(p[1]), int(p[2])
            _u32.SetCursorPos(x, y)
            time.sleep(0.05)
            dn, up = (_MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP) if op == "rclick" else (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP)
            for _ in range(2 if op == "dclick" else 1):
                _send_mouse(dn)
                time.sleep(0.055)
                _send_mouse(up)
                time.sleep(0.08)
        elif op == "move":
            _u32.SetCursorPos(int(p[1]), int(p[2]))
        elif op == "sleep":
            end_t = time.time() + float(p[1])
            while time.time() < end_t:
                if (stop_event is not None and stop_event.is_set()) or _esc_pressed():
                    return False, "已紧急停止（按下 ESC 或点击停止）。"
                time.sleep(min(0.03, max(0.0, end_t - time.time())))
        elif op in ("drag", "dragrot"):
            x1, y1, x2, y2 = int(p[1]), int(p[2]), int(p[3]), int(p[4])
            rot = int(p[5]) % 4 if op == "dragrot" else 0
            # Send a real MOUSEEVENTF_MOVE hover at (x1, y1) BEFORE LMB down so UE5 Slate always
            # updates its hovered widget (bare SetCursorPos can miss hover after a long jump!).
            _u32.SetCursorPos(x1 - 2, y1)
            _send_mouse(_MOUSEEVENTF_MOVE, 2, 0)
            _u32.SetCursorPos(x1, y1)
            time.sleep(0.07)
            _send_mouse(_MOUSEEVENTF_LEFTDOWN)
            time.sleep(0.08)
            # UE5 Slate requires >=~14-18px cursor movement after LMB down to enter active drag/rotate state
            # (especially critical for in-place rotations where x1==x2 and y1==y2!)
            dx_total = x2 - x1
            dy_total = y2 - y1
            if abs(dx_total) < 18 and abs(dy_total) < 18:
                bx, by = 18, 10
            else:
                bx = 16 if dx_total >= 0 else -16
                by = 8 if dy_total >= 0 else -8
            for k in (1, 2, 3):
                _u32.SetCursorPos(x1 + bx * k // 3, y1 + by * k // 3)
                _send_mouse(_MOUSEEVENTF_MOVE, bx // 6, by // 6)
                time.sleep(0.018)
            time.sleep(0.05)
            cur_x, cur_y = x1 + bx, y1 + by
            steps = 14
            step_dx = 1 if x2 >= cur_x else -1
            step_dy = 1 if y2 >= cur_y else -1
            for i in range(1, steps + 1):
                if (stop_event is not None and stop_event.is_set()) or _esc_pressed():
                    _send_mouse(_MOUSEEVENTF_LEFTUP)
                    return False, "拖拽途中检测到 ESC/停止，已立即释放左键中止。"
                _u32.SetCursorPos(cur_x + (x2 - cur_x) * i // steps, cur_y + (y2 - cur_y) * i // steps)
                _send_mouse(_MOUSEEVENTF_MOVE, step_dx if i % 2 == 0 else 0, step_dy if i % 2 == 1 else 0)
                time.sleep(0.016)
            _u32.SetCursorPos(x2, y2)
            _send_mouse(_MOUSEEVENTF_MOVE, step_dx, 0)
            time.sleep(0.08)
            for r_idx in range(rot):
                if (stop_event is not None and stop_event.is_set()) or _esc_pressed():
                    _send_mouse(_MOUSEEVENTF_LEFTUP)
                    return False, "旋转途中检测到 ESC/停止，已立即释放左键中止。"
                # Alternate +/-8px (outside Windows SM_CXDOUBLECLK=4px, still inside 77px cell)
                # so rapid consecutive right-clicks NEVER collapse into WM_RBUTTONDBLCLK!
                ox = 8 if (r_idx % 2 == 0) else -8
                _u32.SetCursorPos(x2 + ox, y2)
                _send_mouse(_MOUSEEVENTF_MOVE, 2 if ox > 0 else -2, 0)
                time.sleep(0.03)
                _send_mouse(_MOUSEEVENTF_RIGHTDOWN)
                time.sleep(0.055)
                _send_mouse(_MOUSEEVENTF_RIGHTUP)
                time.sleep(0.09)
            if rot:
                # Return to exact (x2, y2) drop center so UE recomputes rotated drop preview cleanly
                _u32.SetCursorPos(x2, y2)
                _send_mouse(_MOUSEEVENTF_MOVE, -2 if (rot % 2 == 1) else 2, 0)
                time.sleep(0.09)
            _send_mouse(_MOUSEEVENTF_LEFTUP)
    return True, "全部鼠标指令执行完毕。"


@dataclass
class ExecutionStep:
    kind: str  # 'sell', 'stage_to_wh', 'move_board', 'restore_from_wh', 'buy', 'buy_merge', 'refresh'
    desc: str
    commands: List[str]
    needs_rotation: bool = False
    shop_slot: Optional[int] = None
    item_id: Optional[str] = None
    source_item: Optional[PlacedItem] = None
    expected_item: Optional[PlacedItem] = None
    in_warehouse: bool = False


@dataclass
class ExecutionPlan:
    steps: List[ExecutionStep]
    requires_dragrot: bool
    warnings: List[str] = field(default_factory=list)
    final_board: List[PlacedItem] = field(default_factory=list)
    final_warehouse: List[PlacedItem] = field(default_factory=list)
    gold_left: int = 0

    def all_commands(self, include_focus: bool = True) -> List[str]:
        out: List[str] = ["focus 异环", "sleep 0.12"] if (include_focus and self.steps) else []
        for s in self.steps:
            out.extend(s.commands)
        return out


def _shortest_equiv_rot(geom: GeometryCache, item_id: str, src_rot: int, dst_rot: int) -> Tuple[int, int]:
    """Return `(chosen_dst_rot, delta_rot)` picking the fewest CW right-clicks among equivalent rotations."""
    tgt_cells = frozenset(geom.item_cells(item_id, 0, 0, dst_rot))
    tgt_mps = frozenset(geom.item_mount_points(item_id, 0, 0, dst_rot))
    best_r = dst_rot % 4
    best_dr = (best_r - src_rot) % 4
    for r in range(4):
        if frozenset(geom.item_cells(item_id, 0, 0, r)) == tgt_cells and frozenset(geom.item_mount_points(item_id, 0, 0, r)) == tgt_mps:
            dr = (r - src_rot) % 4
            if dr < best_dr:
                best_dr = dr
                best_r = r
    return best_r, best_dr


def _cells_mask(geom: GeometryCache, p: PlacedItem, cols: int) -> int:
    m = 0
    for r, c in geom.item_cells(p.item_id, p.anchor_x, p.anchor_y, p.rotation):
        m |= 1 << (r * cols + c)
    return m


def _find_free_board_slot(
    geom: GeometryCache,
    item_id: str,
    quality: str,
    board_occ: int,
    rows: int,
    cols: int,
    preferred_rot: int = 0,
) -> Optional[Tuple[PlacedItem, int]]:
    """Find a guaranteed non-overlapping empty placement inside the active backpack grid."""
    pls = geom.valid_placements(item_id, rows, cols)
    ordered = sorted(pls, key=lambda pl: (0 if pl.rotation == preferred_rot else 1, pl.anchor_x, pl.anchor_y))
    for pl in ordered:
        if not (pl.cell_mask & board_occ):
            return PlacedItem(item_id, quality, pl.anchor_x, pl.anchor_y, pl.rotation), pl.cell_mask
    return None


def _find_free_wh_slot(
    geom: GeometryCache,
    item_id: str,
    quality: str,
    wh_occ: int,
    preferred_rot: int = 0,
) -> Optional[Tuple[PlacedItem, int]]:
    """Find a non-overlapping placement inside the 3x7 warehouse."""
    pls = geom.valid_placements(item_id, WH_ROWS, WH_COLS)
    ordered = sorted(pls, key=lambda pl: (0 if pl.rotation == preferred_rot else 1, pl.anchor_x, pl.anchor_y))
    for pl in ordered:
        if not (pl.cell_mask & wh_occ):
            return PlacedItem(item_id, quality, pl.anchor_x, pl.anchor_y, pl.rotation), pl.cell_mask
    return None


def _drag_cmd(x1: int, y1: int, x2: int, y2: int, delta_rot: int, pause: float = 0.28) -> Tuple[List[str], bool]:
    dr = delta_rot % 4
    if dr == 0:
        return [f"drag {x1} {y1} {x2} {y2}", f"sleep {pause:.2f}"], False
    return [f"dragrot {x1} {y1} {x2} {y2} {dr}", f"sleep {pause + 0.08:.2f}"], True


def check_elev_helper_capabilities(
    cmd_path: Path = ELEV_CMD_PATH,
    log_path: Path = ELEV_LOG_PATH,
    timeout: float = 0.7,
) -> Tuple[bool, bool, str]:
    """Check whether we can send elevated mouse input (directly as Admin OR via elevated elev_input.py).

    Returns (can_control_elevated_game, supports_dragrot, status_msg).
    """
    if is_current_process_admin():
        return True, True, "已提权（当前进程为管理员，直接键鼠控制 + dragrot 就绪）。"

    if not log_path.exists():
        return False, False, "未提权且未启动 tools/elev_input.bat（请双击根目录 启动异象竞逐助手.bat）。"
    before_size = log_path.stat().st_size
    token = f"chk_{int(time.time() * 1000) % 100000}"
    send_elev_commands([f"ping {token}"], cmd_path)

    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.06)
        if log_path.stat().st_size > before_size:
            with log_path.open("r", encoding="utf-8", errors="replace") as f:
                f.seek(before_size)
                chunk = f.read()
            if f"pong v2 elevated=1 {token}" in chunk:
                return True, True, "提权输入助手 v2 [管理员] 在线（支持 DPI 感知 + dragrot）。"
            if f"pong v2 elevated=0 {token}" in chunk:
                return (
                    False,
                    True,
                    "检测到 elev_input.py 处于非管理员权限！异环以管理员运行，Windows UIPI 会拦截所有鼠标指令。"
                    "请关闭旧黑窗并重新运行 tools/elev_input.bat（点击 UAC 是）或直接双击 启动异象竞逐助手.bat。",
                )
            if f"pong v2 {token}" in chunk:
                # Older v2 build without elevated= flag; warn user to check elevation
                return (
                    False,
                    True,
                    "运行中的 elev_input.py 为无权限校验版本（可能未以管理员启动导致点不动游戏）。"
                    "请关闭旧窗口并重新双击 tools/elev_input.bat 或 启动异象竞逐助手.bat。",
                )
            if f"unknown: ping {token}" in chunk:
                return False, False, "运行中的 elev_input.py 为旧版本（不支持 dragrot），请重启 tools/elev_input.bat。"
    return False, False, "提权输入助手未响应（请双击 启动异象竞逐助手.bat 或 tools/elev_input.bat）。"


def send_click_or_commands(
    commands: Sequence[str],
    stop_event: Optional[threading.Event] = None,
) -> Tuple[bool, str]:
    """Dispatch commands directly if Admin, otherwise via elevated elev_input.py."""
    if is_current_process_admin():
        return execute_direct_commands(commands, stop_event=stop_event)
    ok, _has_rot, msg = check_elev_helper_capabilities()
    if not ok:
        return False, msg
    send_elev_commands(commands)
    return True, f"已通过提权助手下发 {len(commands)} 条指令。"


def plan_execution(
    gd: GameData,
    geom: GeometryCache,
    win: ClientWindowRect,
    current_board: Sequence[PlacedItem],
    current_wh: Sequence[PlacedItem],
    option: ActionOption,
    rows: int,
    cols: int,
    auto_refresh: bool = False,
    refresh_action: str = "HOLD_GOLD",
    extra_board_occ: int = 0,
    extra_wh_occ: int = 0,
) -> ExecutionPlan:
    """Plan a 100% collision-free drag/dragrot sequence from current state to `option`'s target state."""
    steps: List[ExecutionStep] = []
    warnings: List[str] = []

    live_items: List[Dict] = []
    board_occ = int(extra_board_occ)
    wh_occ = int(extra_wh_occ)
    next_uid = 0

    for p in current_board:
        m = _cells_mask(geom, p, cols)
        live_items.append({"uid": next_uid, "item": p, "loc": "board", "mask": m})
        board_occ |= m
        next_uid += 1
    for p in current_wh:
        m = _cells_mask(geom, p, WH_COLS)
        live_items.append({"uid": next_uid, "item": p, "loc": "wh", "mask": m})
        wh_occ |= m
        next_uid += 1

    # --- Phase A: Sell unneeded items first (frees both cells & gold) ---
    for sp_sell in option.sell_items:
        match = None
        for entry in sorted(live_items, key=lambda e: 0 if e["loc"] == "wh" else 1):
            if entry["item"].item_id == sp_sell.item_id and entry["item"].quality == sp_sell.quality:
                match = entry
                break
        if match is None:
            warnings.append(f"未在当前盘面/仓库找到待售道具 {sp_sell.item_id}[{QUALITY_CN[sp_sell.quality]}]")
            continue
        p = match["item"]
        x1, y1 = item_grab_screen_pos(win, gd, geom, p, in_warehouse=(match["loc"] == "wh"))
        x2, y2 = win.sell_drop()
        cmds, need_rot = _drag_cmd(x1, y1, x2, y2, 0, pause=0.30)
        steps.append(
            ExecutionStep(
                kind="sell",
                desc=f"卖出 {p.item_id}[{QUALITY_CN[p.quality]}]{gd.items[p.item_id].name}",
                commands=cmds,
                needs_rotation=need_rot,
                item_id=p.item_id,
                source_item=p,
                in_warehouse=(match["loc"] == "wh"),
            )
        )
        if match["loc"] == "board":
            board_occ ^= match["mask"]
        else:
            wh_occ ^= match["mask"]
        live_items.remove(match)

    # --- Phase B: Buy / Merge shop items by dropping onto ANY guaranteed EMPTY slot ---
    # In-game rule (verified): dragging a mergeable shop offer onto ANY empty cell (backpack or
    # warehouse) automatically purchases and merges it in-place into the existing identical item!
    # Dropping onto empty space avoids 100% of occupied-cell / rotation-mismatch buy rejections.
    remaining_buys: List[ShopOffer] = list(option.buy_items)
    bought_merges_done: Set[int] = set()

    changed = True
    while changed:
        changed = False
        for o in list(remaining_buys):
            if o.slot in bought_merges_done:
                continue
            existing = next(
                (e for e in live_items if e["item"].item_id == o.item_id and e["item"].quality == o.quality and o.quality != "ORANGE"),
                None,
            )
            if existing is not None:
                p = existing["item"]
                x1, y1 = win.shop_slot(o.slot)
                # Prefer an empty slot in backpack (rot=0 -> 0 right-clicks), else empty slot in warehouse,
                # else fall back to dropping at existing item's exact rotated bounding-box center.
                free_board = _find_free_board_slot(geom, o.item_id, o.quality, board_occ, rows, cols, preferred_rot=0)
                free_wh = None if free_board is not None else _find_free_wh_slot(geom, o.item_id, o.quality, wh_occ, preferred_rot=0)
                if free_board is not None:
                    drop_it, _ = free_board
                    x2, y2 = item_drop_screen_pos(win, gd, drop_it.item_id, drop_it.anchor_x, drop_it.anchor_y, drop_it.rotation, in_warehouse=False)
                    dr_buy = drop_it.rotation
                    drop_note = f"背包空位({drop_it.anchor_x},{drop_it.anchor_y})"
                elif free_wh is not None:
                    drop_it, _ = free_wh
                    x2, y2 = item_drop_screen_pos(win, gd, drop_it.item_id, drop_it.anchor_x, drop_it.anchor_y, drop_it.rotation, in_warehouse=True)
                    dr_buy = drop_it.rotation
                    drop_note = f"仓库空位({drop_it.anchor_x},{drop_it.anchor_y})"
                else:
                    x2, y2 = item_drop_screen_pos(
                        win, gd, p.item_id, p.anchor_x, p.anchor_y, p.rotation, in_warehouse=(existing["loc"] == "wh")
                    )
                    dr_buy = p.rotation
                    drop_note = f"原位({p.anchor_x},{p.anchor_y})"

                cmds, need_rot = _drag_cmd(x1, y1, x2, y2, dr_buy, pause=0.35)
                new_q = INT_TO_QUALITY[QUALITY_TO_INT[o.quality] + 1]
                upgraded_p = PlacedItem(p.item_id, new_q, p.anchor_x, p.anchor_y, p.rotation)
                steps.append(
                    ExecutionStep(
                        kind="buy_merge",
                        desc=f"购买槽#{o.slot} {o.item_id}[{QUALITY_CN[o.quality]}] 拖至{drop_note}自动合并 -> {QUALITY_CN[new_q]}",
                        commands=cmds,
                        needs_rotation=need_rot,
                        shop_slot=o.slot,
                        item_id=o.item_id,
                        expected_item=upgraded_p,
                        in_warehouse=(existing["loc"] == "wh"),
                    )
                )
                existing["item"] = upgraded_p
                bought_merges_done.add(o.slot)
                remaining_buys.remove(o)
                while True:
                    same = [
                        e
                        for e in live_items
                        if e["item"].item_id == o.item_id
                        and e["item"].quality == existing["item"].quality
                        and existing["item"].quality != "ORANGE"
                    ]
                    if len(same) < 2:
                        break
                    keep_e, drop_e = same[0], same[1]
                    up_q = INT_TO_QUALITY[QUALITY_TO_INT[keep_e["item"].quality] + 1]
                    keep_e["item"] = PlacedItem(
                        keep_e["item"].item_id, up_q, keep_e["item"].anchor_x, keep_e["item"].anchor_y, keep_e["item"].rotation
                    )
                    if drop_e["loc"] == "board":
                        board_occ ^= drop_e["mask"]
                    else:
                        wh_occ ^= drop_e["mask"]
                    live_items.remove(drop_e)
                    existing = keep_e
                changed = True

    # --- Phase C: Match live items to target board placements vs target warehouse ---
    target_board = list(option.solve_result.layout.placements)
    unmatched_targets: List[PlacedItem] = list(target_board)
    assigned_target: Dict[int, PlacedItem] = {}

    for e in live_items:
        if e["loc"] != "board":
            continue
        p = e["item"]
        for t in list(unmatched_targets):
            if t == p:
                assigned_target[e["uid"]] = t
                unmatched_targets.remove(t)
                break

    for e in live_items:
        if e["uid"] in assigned_target:
            continue
        p = e["item"]
        for t in list(unmatched_targets):
            if t.item_id == p.item_id and t.quality == p.quality:
                assigned_target[e["uid"]] = t
                unmatched_targets.remove(t)
                break

    def _stage_to_wh(entry: Dict) -> bool:
        nonlocal board_occ, wh_occ
        p = entry["item"]
        slot = _find_free_wh_slot(geom, p.item_id, p.quality, wh_occ, preferred_rot=p.rotation)
        if slot is None:
            warnings.append(f"仓库空间不足，无法暂存 {p.item_id}[{QUALITY_CN[p.quality]}]")
            return False
        wh_item, wh_mask = slot
        _, (x1, y1) = item_grab_cell_and_pos(win, gd, geom, p, in_warehouse=False)
        eff_rot, dr = _shortest_equiv_rot(geom, p.item_id, p.rotation, wh_item.rotation)
        wh_eff = PlacedItem(wh_item.item_id, wh_item.quality, wh_item.anchor_x, wh_item.anchor_y, eff_rot)
        x2, y2 = item_drop_screen_pos(win, gd, wh_eff.item_id, wh_eff.anchor_x, wh_eff.anchor_y, wh_eff.rotation, in_warehouse=True)
        cmds, need_rot = _drag_cmd(x1, y1, x2, y2, dr, pause=0.28)
        steps.append(
            ExecutionStep(
                kind="stage_to_wh",
                desc=f"暂存 {p.item_id}[{QUALITY_CN[p.quality]}] 到仓库({wh_eff.anchor_x},{wh_eff.anchor_y}) 腾出盘面",
                commands=cmds,
                needs_rotation=need_rot,
                item_id=p.item_id,
                source_item=p,
                expected_item=wh_eff,
                in_warehouse=True,
            )
        )
        board_occ ^= entry["mask"]
        wh_occ |= wh_mask
        entry["item"] = wh_eff
        entry["loc"] = "wh"
        entry["mask"] = wh_mask
        return True

    for e in list(live_items):
        if e["loc"] == "board" and e["uid"] not in assigned_target:
            _stage_to_wh(e)

    def _needs_move(entry: Dict) -> bool:
        if entry["uid"] not in assigned_target:
            return False
        t = assigned_target[entry["uid"]]
        return not (entry["loc"] == "board" and entry["item"] == t)

    guard = 0
    while any(_needs_move(e) for e in live_items) and guard < 60:
        guard += 1
        progressed = False
        for e in live_items:
            if not _needs_move(e):
                continue
            t = assigned_target[e["uid"]]
            t_mask = _cells_mask(geom, t, cols)
            occ_without_self = board_occ ^ (e["mask"] if e["loc"] == "board" else 0)
            if (occ_without_self & t_mask) == 0:
                p = e["item"]
                from_wh = e["loc"] == "wh"
                _, (x1, y1) = item_grab_cell_and_pos(win, gd, geom, p, in_warehouse=from_wh)
                eff_rot, dr = _shortest_equiv_rot(geom, t.item_id, p.rotation, t.rotation)
                t_eff = PlacedItem(t.item_id, t.quality, t.anchor_x, t.anchor_y, eff_rot)
                x2, y2 = item_drop_screen_pos(win, gd, t_eff.item_id, t_eff.anchor_x, t_eff.anchor_y, t_eff.rotation, in_warehouse=False)
                cmds, need_rot = _drag_cmd(x1, y1, x2, y2, dr, pause=0.28)
                steps.append(
                    ExecutionStep(
                        kind="restore_from_wh" if from_wh else "move_board",
                        desc=(
                            f"{'从仓库上阵' if from_wh else '移动'} {t_eff.item_id}[{QUALITY_CN[t_eff.quality]}]{gd.items[t_eff.item_id].name} "
                            f"-> 背包(r={t_eff.anchor_x},c={t_eff.anchor_y}) 转{dr}次(终态rot={t_eff.rotation})"
                        ),
                        commands=cmds,
                        needs_rotation=need_rot,
                        item_id=t_eff.item_id,
                        source_item=p,
                        expected_item=t_eff,
                        in_warehouse=False,
                    )
                )
                if from_wh:
                    wh_occ ^= e["mask"]
                else:
                    board_occ ^= e["mask"]
                board_occ |= t_mask
                e["item"] = t_eff
                e["loc"] = "board"
                e["mask"] = t_mask
                assigned_target[e["uid"]] = t_eff
                progressed = True
                break

        if not progressed:
            pending = [e for e in live_items if _needs_move(e)]
            t0 = assigned_target[pending[0]["uid"]]
            t0_mask = _cells_mask(geom, t0, cols)
            blocker = next(
                (b for b in live_items if b["loc"] == "board" and b["uid"] != pending[0]["uid"] and (b["mask"] & t0_mask)),
                None,
            )
            if blocker is None:
                blocker = next((b for b in pending if b["loc"] == "board"), None)
            if blocker is None or not _stage_to_wh(blocker):
                warnings.append("检测到无法自动解开的盘面死锁，请手动腾出 1 格后再试。")
                break

    # --- Phase D: Buy remaining new shop offers directly onto their solved target positions ---
    if option.free_pick is not None:
        warnings.append(
            f"本回合含免费自选道具 {option.free_pick.item_id}[{QUALITY_CN[option.free_pick.quality]}]，"
            "请先在游戏弹窗中点击选择该道具（免费选弹窗坐标随选项数动态变化）。"
        )

    for o in remaining_buys:
        tgt = next((t for t in unmatched_targets if t.item_id == o.item_id and t.quality == o.quality), None)
        if tgt is not None:
            unmatched_targets.remove(tgt)
            t_mask = _cells_mask(geom, tgt, cols)
            if board_occ & t_mask:
                warnings.append(f"购买 {o.item_id} 目标格被占用，跳过该步以免误放。")
                continue
            x1, y1 = win.shop_slot(o.slot)
            x2, y2 = item_drop_screen_pos(win, gd, tgt.item_id, tgt.anchor_x, tgt.anchor_y, tgt.rotation, in_warehouse=False)
            cmds, need_rot = _drag_cmd(x1, y1, x2, y2, tgt.rotation, pause=0.32)
            steps.append(
                ExecutionStep(
                    kind="buy",
                    desc=(
                        f"购买槽#{o.slot} {o.item_id}[{QUALITY_CN[o.quality]}]{gd.items[o.item_id].name}({o.cost(gd)}金) "
                        f"-> 背包(r={tgt.anchor_x},c={tgt.anchor_y}) rot={tgt.rotation}"
                    ),
                    commands=cmds,
                    needs_rotation=need_rot,
                    shop_slot=o.slot,
                    item_id=o.item_id,
                    expected_item=tgt,
                    in_warehouse=False,
                )
            )
            board_occ |= t_mask
            live_items.append({"uid": next_uid, "item": tgt, "loc": "board", "mask": t_mask})
            next_uid += 1
        else:
            slot = _find_free_wh_slot(geom, o.item_id, o.quality, wh_occ, preferred_rot=0)
            if slot is None:
                warnings.append(f"仓库已满，无法买入暂存 {o.item_id}[{QUALITY_CN[o.quality]}]")
                continue
            wh_item, wh_mask = slot
            x1, y1 = win.shop_slot(o.slot)
            x2, y2 = item_drop_screen_pos(win, gd, wh_item.item_id, wh_item.anchor_x, wh_item.anchor_y, wh_item.rotation, in_warehouse=True)
            cmds, need_rot = _drag_cmd(x1, y1, x2, y2, wh_item.rotation, pause=0.32)
            steps.append(
                ExecutionStep(
                    kind="buy",
                    desc=f"购买槽#{o.slot} {o.item_id}[{QUALITY_CN[o.quality]}] 暂存至仓库({wh_item.anchor_x},{wh_item.anchor_y})",
                    commands=cmds,
                    needs_rotation=need_rot,
                    shop_slot=o.slot,
                    item_id=o.item_id,
                    expected_item=wh_item,
                    in_warehouse=True,
                )
            )
            wh_occ |= wh_mask
            live_items.append({"uid": next_uid, "item": wh_item, "loc": "wh", "mask": wh_mask})
            next_uid += 1

    # --- Phase E: Optional Refresh Click ---
    if auto_refresh and refresh_action in ("FREE_REFRESH", "REFRESH"):
        rx, ry = win.refresh_btn()
        steps.append(
            ExecutionStep(
                kind="refresh",
                desc=f"点击商店刷新按钮 ({rx}, {ry}) [{refresh_action}]",
                commands=[f"click {rx} {ry}", "sleep 0.45"],
                needs_rotation=False,
            )
        )

    requires_dragrot = any(s.needs_rotation for s in steps)
    final_board = [e["item"] for e in live_items if e["loc"] == "board"]
    final_wh = [e["item"] for e in live_items if e["loc"] == "wh"]
    return ExecutionPlan(
        steps=steps,
        requires_dragrot=requires_dragrot,
        warnings=warnings,
        final_board=final_board,
        final_warehouse=final_wh,
        gold_left=option.gold_left,
    )


def print_execution_plan(plan: ExecutionPlan) -> None:
    print(f"=== 自动执行计划 ({len(plan.steps)} 步 | 需要旋转={plan.requires_dragrot}) ===")
    for i, st in enumerate(plan.steps, 1):
        print(f"  {i:2d}. [{st.kind:15s}] {st.desc}")
        print(f"      cmd: {' ; '.join(st.commands)}")
    for w in plan.warnings:
        print(f"  [!] 警告: {w}")


def execute_plan(
    plan: ExecutionPlan,
    dry_run: bool = True,
    stop_event: Optional[threading.Event] = None,
    on_progress: Optional[Callable[[str], None]] = None,
    on_step_before: Optional[Callable[[int, ExecutionStep], None]] = None,
    on_step_done: Optional[Callable[[int, ExecutionStep], bool]] = None,
) -> bool:
    """Execute planned commands directly (when Admin) or via elevated tools/elev_input.py."""
    emit = on_progress or print
    if on_progress is None:
        print_execution_plan(plan)
    if dry_run:
        emit("[DRY-RUN] 仅预览坐标与步骤，未发送任何键鼠指令。加 --execute 可实际执行。")
        return True
    if not plan.steps:
        emit("无需移动或购买，跳过执行。")
        return True

    online, has_dragrot, msg = check_elev_helper_capabilities()
    emit(f"[输入权限检查] {msg}")
    if not online:
        return False
    if plan.requires_dragrot and not has_dragrot:
        emit("[ABORT] 当前计划需要右键旋转 (`dragrot`)，但运行中的 elev_input.py 仍是旧版本。")
        return False

    if is_current_process_admin():
        emit("正在激活《异环》窗口并直接执行键鼠拖拽（按 ESC 可随时紧急中止）...")
        ok_focus, fmsg = execute_direct_commands(["focus 异环", "sleep 0.14"], stop_event=stop_event)
        if not ok_focus:
            emit(f"[中止] {fmsg}")
            return False
        for i, st in enumerate(plan.steps, 1):
            if on_step_before is not None:
                on_step_before(i - 1, st)
            emit(f"  执行 [{i}/{len(plan.steps)}] {st.desc}")
            ok_step, smsg = execute_direct_commands(st.commands, stop_event=stop_event)
            if not ok_step:
                emit(f"[中止] {smsg}")
                return False
            if on_step_done is not None and not on_step_done(i - 1, st):
                return False
        emit(f"[完成] 全部 {len(plan.steps)} 步自动买+摆已完成！")
        return True

    cmds = plan.all_commands(include_focus=True)
    send_elev_commands(cmds)
    est_wait = sum(float(c.split()[1]) for c in cmds if c.startswith("sleep ")) + 0.55 * len(plan.steps)
    emit(f"[EXECUTED] 已下发 {len(cmds)} 条指令到 tools/elev_cmd.txt（预计耗时 ~{est_wait:.1f}s）。")
    return True
