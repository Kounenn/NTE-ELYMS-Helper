"""Native WebView2 (`pywebview`) Desktop GUI for StowageTussle — Y2K Liquid Chrome × 曳尔沐「旧梦终端」.

Connects the HTML/CSS/JS Y2K Liquid-Chrome frontend directly to:
- Direct `wpcap.dll` immediate-mode live capture (<5ms packet push via `evaluate_js`)
- Real-time adaptive ShopAdvisor (3 economy modes + dynamic archetype pivoting + merge valuation)
- Collision-free external SendInput auto-play & continuous auto-roll-buy loop
- Multi-resolution visual self-calibration & instant in-app R10 Meta rankings drawer
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import threading
import time
import winsound
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .auto_play import (
    ExecutionPlan,
    check_elev_helper_capabilities,
    execute_plan,
    is_current_process_admin,
    plan_execution,
    send_click_or_commands,
)
from .board_vision import BoardVisionRecognizer
from .data import (
    DEFAULT_DATA_DIR,
    GameData,
    QUALITY_CN,
    load_game_data,
    normalize_item_id,
    normalize_monster_id,
)
from .evaluator import BoardEvaluator
from .geometry import BoardLayout, GeometryCache, PlacedItem, build_board_layout
from .gui import (
    ECONOMY_LABELS,
    META_PRESETS,
    MONSTER_LABELS,
    _format_board_items,
    _parse_items_entry,
    _parse_shop_entry,
)
from .live_capture import LiveCaptureSession, ROOT_DIR
from .paths import (
    is_frozen,
    legacy_session_path,
    resolve_meta_path,
    resolve_profiles_path,
    resolve_session_path,
    resolve_web_ui_dir,
)
from .shop import ShopAdvisor, ShopOffer, ShopRecommendation
from .solver import BoardSolver, ItemSpec
from .ui_calib import (
    ClientWindowRect,
    GridOccupancy,
    HudReadout,
    calibrate_live_window,
    capture_game_client,
    enable_dpi_awareness,
    find_game_window,
    scan_live_grid_occupancy,
    scan_live_hud,
)

WEB_UI_DIR = resolve_web_ui_dir()
GREETING_WAV_PATH = WEB_UI_DIR / "assets" / "elyms_greet_jp.wav"
APP_ICON_PATH = WEB_UI_DIR / "assets" / "elyms_icon.ico"


def _get_work_area_height() -> int:
    """Query physical work-area height via Win32 SystemParametersInfoW(SPI_GETWORKAREA)."""
    try:
        rc = wt.RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rc), 0):
            return max(720, int(rc.bottom - rc.top))
    except Exception:
        pass
    return 1040


class OldDreamBackend:
    """Thread-safe controller exposed to the Y2K WebView2 UI via `js_api`."""

    def __init__(
        self,
        data_dir: str | Path = DEFAULT_DATA_DIR,
        initial_monster: str = "Monster_2",
        initial_round: int = 1,
    ) -> None:
        enable_dpi_awareness()
        self.gd: GameData = load_game_data(data_dir)
        self.geom = GeometryCache(self.gd)
        self.ev = BoardEvaluator(self.gd, self.geom)
        self.solver = BoardSolver(self.gd, self.ev, self.geom)
        self.advisor = ShopAdvisor(self.gd, self.solver, self.ev, self.geom)
        self.vision = BoardVisionRecognizer(self.gd, self.geom)

        self.monster = normalize_monster_id(initial_monster)
        self.rnd = max(1, min(12, int(initial_round)))
        self.gold = self.gd.gold_for_round(self.rnd)
        self.refresh_count = 0
        self.economy_mode = "smart"
        self.preset_value = ""
        self.custom_presets: Dict[str, List[Tuple[str, str]]] = {k: list(v) for k, v in META_PRESETS.items()}

        self.current_board: List[PlacedItem] = [
            PlacedItem(b.item_id, b.quality, b.anchor_x, b.anchor_y, b.rotation)
            for b in self.gd.monsters[self.monster].birth_items
        ]
        self._board_has_default_birth = True
        self._session_path = resolve_session_path()
        self._legacy_session_path = legacy_session_path()
        self._initial_board_synced = False
        self.current_wh: List[PlacedItem] = []
        self.current_shop: List[ShopOffer] = []
        self.current_free: List[ShopOffer] = []
        self.last_rec: Optional[ShopRecommendation] = None
        self.last_plan: Optional[ExecutionPlan] = None
        self.last_win: Optional[ClientWindowRect] = find_game_window()
        self._last_shop_events = 0
        self._last_item_updates = 0
        self._last_gold_events = 0
        self._last_progress_events = 0
        self._last_gold_pkt_ts = 0.0
        self._last_round_pkt_ts = 0.0
        self._last_ref_pkt_ts = 0.0
        self._manual_override_ts = 0.0
        self._last_seen_hud = HudReadout()
        self._hud_synced_once = False
        self._last_synced_shop_text = ""

        self._lock = threading.RLock()
        self._busy = False
        self._busy_mode = ""
        self._stop_event = threading.Event()
        self._solve_seq = 0
        self._committed_archetype: Optional[str] = None
        self._last_solve_sig: Optional[Tuple[Any, ...]] = None
        self._debounce_timer: Optional[threading.Timer] = None
        self._quote = "「在吗在吗」旧梦终端已连线，等待商店发包…"
        self._logs: List[Dict[str, str]] = []
        self._window = None
        self._ui_ready = False
        self._heartbeat_stop = threading.Event()

        # Clean up any leftover old disk pcaps
        cap_dir = ROOT_DIR / "captures"
        if cap_dir.exists():
            for old in cap_dir.glob("live_gui*"):
                try:
                    old.unlink()
                except OSError:
                    pass

        self.cap = LiveCaptureSession(seconds=7200, on_event=self._on_capture_event)

    def attach_window(self, window) -> None:
        self._window = window

    def start_services(self) -> None:
        self.cap.start()
        if self.cap.last_error:
            with self._lock:
                self._quote = "「404 抓包组件未就绪」请先安装 Npcap（仍可手填商店计算）。"
            self._log(f"[警告] {self.cap.last_error}")
        else:
            self._log(f"200 节点彼此相连 · 极速直连抓包已就绪 ({self.cap.read_log_tail(110)})")
        # Immediate cold-start HUD + persistent session + automatic visual board sync (~20-240ms)
        win = self.last_win or find_game_window()
        if win is not None:
            self.last_win = win
            client_im = capture_game_client(win)
            if client_im is not None:
                self._sync_visual_hud(win, client_im=client_im, force=True, push=False)
                occ = scan_live_grid_occupancy(win, client_im=client_im)
                if occ is not None:
                    if not self._try_restore_session(occ):
                        self._purge_unverified_birth_if_needed(occ=occ)
                    self._recover_missing_board_visually(
                        win, client_im=client_im, occ=occ, full_rescan=False, push=False
                    )
                    self._initial_board_synced = True
        threading.Thread(target=self._heartbeat_loop, name="ui-heartbeat", daemon=True).start()

    def shutdown(self) -> None:
        self._stop_event.set()
        self._heartbeat_stop.set()
        with self._lock:
            if self._debounce_timer is not None:
                self._debounce_timer.cancel()
                self._debounce_timer = None
        try:
            self.cap.stop()
        except Exception:
            pass

    # --- Push helpers to WebView2 JS ---
    def trigger_intro(self) -> None:
        win = self._window
        if win is None:
            return
        try:
            win.evaluate_js("window.__ELYMS_PUSH__ && window.__ELYMS_PUSH__.startIntro()")
        except Exception:
            pass

    def _eval_js(self, code: str) -> None:
        win = self._window
        if win is None or not self._ui_ready:
            return
        try:
            win.evaluate_js(code)
        except Exception:
            pass

    def _push_state(self, preset_options_changed: bool = False) -> None:
        payload = self._build_state_payload(preset_options_changed=preset_options_changed)
        self._eval_js(f"window.__ELYMS_PUSH__ && window.__ELYMS_PUSH__.state({json.dumps(payload, ensure_ascii=False)})")

    def _push_telemetry(self) -> None:
        payload = self._build_telemetry_payload()
        self._eval_js(f"window.__ELYMS_PUSH__ && window.__ELYMS_PUSH__.telemetry({json.dumps(payload, ensure_ascii=False)})")

    def _log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self._lock:
            self._logs.append({"ts": ts, "msg": msg})
            if len(self._logs) > 120:
                self._logs = self._logs[-120:]
        self._eval_js(
            f"window.__ELYMS_PUSH__ && window.__ELYMS_PUSH__.log({json.dumps(msg, ensure_ascii=False)}, {json.dumps(ts)})"
        )

    # --- Serialization ---
    def _build_telemetry_payload(self) -> Dict[str, Any]:
        admin_ok = is_current_process_admin()
        if not admin_ok:
            ok_h, _, _ = check_elev_helper_capabilities(timeout=0.05)
            admin_ok = ok_h
        win = find_game_window()
        self.last_win = win
        s = self.cap.snapshot()
        return {
            "admin_ok": admin_ok,
            "window_found": win is not None,
            "window_label": f"{win.width}×{win.height}" if win else "",
            "cap_running": self.cap.is_running,
            "udp_packets": s.udp_packets,
            "shop_events": s.shop_events,
            "ports": list(s.detected_server_ports),
            "quote": self._quote,
        }

    def _serialize_board_view(self, layout: BoardLayout) -> Dict[str, Any]:
        cells: List[Dict[str, Any]] = []
        centers: List[Optional[Tuple[float, float]]] = []
        for p in layout.placements:
            occ = self.geom.item_cells(p.item_id, p.anchor_x, p.anchor_y, p.rotation)
            if not occ:
                centers.append(None)
                continue
            r0, c0 = min(occ)
            avg_r = sum(r for r, _ in occ) / len(occ) + 0.5
            avg_c = sum(c for _, c in occ) / len(occ) + 0.5
            centers.append((avg_c, avg_r))
            it = self.gd.items[p.item_id]
            for r, c in occ:
                cells.append(
                    {
                        "r": r,
                        "c": c,
                        "item_id": p.item_id,
                        "name": it.name,
                        "short_name": it.name[:3],
                        "quality": p.quality,
                        "anchor_x": p.anchor_x,
                        "anchor_y": p.anchor_y,
                        "rotation": p.rotation,
                        "is_label_cell": (r == r0 and c == c0),
                    }
                )
        # Build true effective link edges (deduplicating mutual pairs for clean SVG overlay)
        eff_edges: set[Tuple[int, int]] = set()
        for src_i, targets in layout.links.items():
            sid = layout.placements[src_i].item_id
            for dst_i in targets:
                tid = layout.placements[dst_i].item_id
                if self.ev._eff_link[(sid, tid)]:
                    eff_edges.add((src_i, dst_i))
        links_out: List[Dict[str, Any]] = []
        for src_i, dst_i in sorted(eff_edges):
            c1 = centers[src_i]
            c2 = centers[dst_i]
            if c1 is None or c2 is None:
                continue
            is_mutual = (dst_i, src_i) in eff_edges
            if is_mutual and src_i > dst_i:
                continue
            links_out.append(
                {
                    "x1": round(c1[0] * 100.0, 1),
                    "y1": round(c1[1] * 100.0, 1),
                    "x2": round(c2[0] * 100.0, 1),
                    "y2": round(c2[1] * 100.0, 1),
                    "mutual": is_mutual,
                }
            )
        return {"rows": layout.rows, "cols": layout.cols, "cells": cells, "links": links_out}

    def _serialize_rec_view(self, rec: Optional[ShopRecommendation]) -> Optional[Dict[str, Any]]:
        if rec is None:
            return None
        b = rec.best_option
        rep = b.solve_result.report
        prof = rep.profile
        buy_text = ", ".join(f"#{o.slot}{o.item_id}({QUALITY_CN[o.quality]})" for o in b.buy_items)
        merges_text = ", ".join(f"{iid}:{QUALITY_CN[fq]}→{QUALITY_CN[tq]}" for iid, fq, tq in b.merges)
        free_pick_text = ""
        if b.free_pick is not None:
            fp = b.free_pick
            fname = self.gd.items[fp.item_id].name if fp.item_id in self.gd.items else fp.item_id
            free_pick_text = f"推荐自选：#{fp.slot} {fname}({QUALITY_CN[fp.quality]})"
        # Detect which live shop slots trigger a 1+1 merge with current board/warehouse
        owned_pairs = {(p.item_id, p.quality) for p in self.current_board if p.quality != "ORANGE"} | {
            (w.item_id, w.quality) for w in self.current_wh if w.quality != "ORANGE"
        }
        merge_slots = [o.slot for o in self.current_shop if not o.sold and (o.item_id, o.quality) in owned_pairs]
        mon = self.gd.monsters[rec.monster_id]
        trait_have = sum(
            1 for p in b.solve_result.layout.placements if self.gd.items[p.item_id].item_type == mon.trait_item_type
        )
        trait_desc = (
            f"特性✓({mon.trait_item_type})"
            if prof.trait_active
            else f"特性缺{max(1, mon.trait_item_amount - trait_have)}({mon.trait_item_type})"
        )
        ref_tag = {
            "FREE_REFRESH": "免费刷",
            "REFRESH": f"建议刷({rec.refresh_advice.refresh_cost}G)",
            "HOLD_GOLD": f"留币({rec.gold_reserve_target}G线)" if rec.gold_reserve_target > 0 else "停刷",
            "NO_GOLD": "余额不足",
        }.get(rec.refresh_advice.action, rec.refresh_advice.action)
        return {
            "strategy": rec.active_strategy_label,
            "pve_min_wr": rec.pve_min_wr,
            "baseline_score": rec.baseline_score,
            "board_score": b.board_score,
            "score_delta": b.score_delta,
            "gold_left": b.gold_left,
            "buy_text": buy_text,
            "merges_text": merges_text,
            "buy_slots": list(b.buy_slots),
            "merge_slots": merge_slots,
            "lock_slots": list(rec.lock_slots),
            "lock_reason": rec.lock_reason,
            "free_pick_text": free_pick_text,
            "refresh_tag": ref_tag,
            "refresh_reason": rec.refresh_advice.reason,
            "trait_active": prof.trait_active,
            "trait_desc": trait_desc,
            "eff_dps": round(rep.eff_dps, 1),
            "eff_hp": round(rep.eff_hp, 0),
            "useful_links": prof.useful_links,
            "mutual_links": prof.mutual_links,
        }

    def _build_state_payload(self, preset_options_changed: bool = False) -> Dict[str, Any]:
        with self._lock:
            rows, cols = self.gd.board_dims_for_round(self.rnd)
            if self.last_rec is not None:
                layout = self.last_rec.best_option.solve_result.layout
            else:
                layout = build_board_layout(self.gd, self.current_board, rows, cols, self.geom)
            shop_serialized = [
                {
                    "slot": o.slot,
                    "item_id": o.item_id,
                    "name": self.gd.items[o.item_id].name if o.item_id in self.gd.items else o.item_id,
                    "quality": o.quality,
                    "cost": o.cost(self.gd),
                    "sold": o.sold,
                }
                for o in self.current_shop
            ]
            shop_txt = ", ".join(f"{o.item_id}:{o.quality[0]}" for o in self.current_shop if not o.sold)
            if self.current_shop:
                self._last_synced_shop_text = shop_txt
            payload = self._build_telemetry_payload()
            wh_serialized = [
                {
                    "item_id": w.item_id,
                    "name": self.gd.items[w.item_id].name if w.item_id in self.gd.items else w.item_id,
                    "quality": w.quality,
                }
                for w in self.current_wh
            ]
            payload.update(
                {
                    "monster": self.monster,
                    "round": self.rnd,
                    "gold": self.gold,
                    "refresh_count": self.refresh_count,
                    "economy_mode": self.economy_mode,
                    "preset_value": self.preset_value,
                    "preset_options_changed": preset_options_changed,
                    "board_text": _format_board_items(self.current_board),
                    "board_count": len(self.current_board),
                    "warehouse_items": wh_serialized,
                    "shop_text": shop_txt,
                    "shop_offers": shop_serialized,
                    "free_count": len([o for o in self.current_free if not o.sold]),
                    "board_view": self._serialize_board_view(layout),
                    "rec_view": self._serialize_rec_view(self.last_rec),
                    "busy": self._busy,
                    "busy_mode": self._busy_mode,
                    "monster_options": [{"label": lbl, "value": mid} for lbl, mid in MONSTER_LABELS],
                    "preset_options": [{"label": lbl, "value": val} for lbl, val in self.custom_presets[self.monster]],
                    "economy_options": [{"label": lbl, "value": code} for lbl, code in ECONOMY_LABELS],
                }
            )
            return payload

    # --- Live Capture Push & Authoritative Board Reconciliation ---
    def _remove_board_item(self, board: List[PlacedItem], target: PlacedItem) -> bool:
        """Remove an item moved/deleted from `board` (matches exact pos+rot first, then item_id+anchor)."""
        for idx, old in enumerate(board):
            if old.item_id == target.item_id and old.anchor_x == target.anchor_x and old.anchor_y == target.anchor_y and old.rotation == target.rotation:
                board.pop(idx)
                return True
        for idx, old in enumerate(board):
            if old.item_id == target.item_id and old.anchor_x == target.anchor_x and old.anchor_y == target.anchor_y:
                board.pop(idx)
                return True
        return False

    def _upsert_board_item(self, board: List[PlacedItem], it: PlacedItem, rows: int, cols: int) -> bool:
        if it.item_id not in self.gd.items:
            return False
        cells = self.geom.item_cells(it.item_id, it.anchor_x, it.anchor_y, it.rotation)
        if not cells or any(r < 0 or r >= rows or c < 0 or c >= cols for r, c in cells):
            return False
        new_set = set(cells)
        updated: List[PlacedItem] = []
        changed = False
        for old in board:
            old_cells = set(self.geom.item_cells(old.item_id, old.anchor_x, old.anchor_y, old.rotation))
            if old_cells & new_set:
                if old != it:
                    changed = True
                continue
            updated.append(old)
        updated.append(it)
        if not changed and len(updated) != len(board):
            changed = True
        if changed:
            board[:] = updated
        return changed

    def _reconcile_live_item(self, it: PlacedItem) -> bool:
        rows, cols = self.gd.board_dims_for_round(self.rnd)
        return self._upsert_board_item(self.current_board, it, rows, cols)

    def _mask_of_item(self, it: PlacedItem, cols: int, rows: int) -> int:
        m = 0
        for r, c in self.geom.item_cells(it.item_id, it.anchor_x, it.anchor_y, it.rotation):
            if 0 <= r < rows and 0 <= c < cols:
                m |= 1 << (r * cols + c)
        return m

    # --- Session persistence & mid-match default-birth safety ---
    def _save_session(self) -> None:
        """Persist verified tracked board/warehouse so restarting mid-match preserves real items."""
        try:
            with self._lock:
                if self._board_has_default_birth and len(self.current_board) <= 1 and not self.current_wh:
                    return
                data = {
                    "saved_at": time.time(),
                    "monster": self.monster,
                    "round": self.rnd,
                    "board": [
                        [p.item_id, p.quality, p.anchor_x, p.anchor_y, p.rotation]
                        for p in self.current_board
                    ],
                    "wh": [
                        [w.item_id, w.quality, w.anchor_x, w.anchor_y, w.rotation]
                        for w in self.current_wh
                    ],
                }
            self._session_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _try_restore_session(self, occ: Optional[GridOccupancy]) -> bool:
        """Restore saved mid-match board ONLY if recent (<24h) and every item is visually occupied on screen."""
        if occ is None:
            return False
        candidates = [p for p in (self._session_path, self._legacy_session_path) if p.exists()]
        if not candidates:
            return False
        # Pick the most recently updated session file (migrates smoothly from pre-v3.2 exe folder)
        src_path = max(candidates, key=lambda p: p.stat().st_mtime)
        try:
            raw = json.loads(src_path.read_text(encoding="utf-8"))
            if time.time() - float(raw.get("saved_at", 0.0)) > 24 * 3600:
                return False
            saved_rnd = int(raw.get("round", 0))
            if self.rnd == 1 and saved_rnd > 1:
                return False
            if saved_rnd > self.rnd + 1:
                return False
            rows, cols = occ.rows, occ.cols
            restored_b: List[PlacedItem] = []
            for row in raw.get("board", []):
                it = PlacedItem(str(row[0]), str(row[1]), int(row[2]), int(row[3]), int(row[4]))
                if it.item_id not in self.gd.items:
                    continue
                pm = self._mask_of_item(it, cols, rows)
                if pm == 0 or (pm & occ.board_free_mask) != 0:
                    continue
                restored_b.append(it)
            restored_w: List[PlacedItem] = []
            for row in raw.get("wh", []):
                it = PlacedItem(str(row[0]), str(row[1]), int(row[2]), int(row[3]), int(row[4]))
                if it.item_id not in self.gd.items:
                    continue
                wm = self._mask_of_item(it, 7, 3)
                if wm == 0 or (wm & occ.wh_free_mask) != 0:
                    continue
                restored_w.append(it)
            if not restored_b and not restored_w:
                return False
            with self._lock:
                self.monster = normalize_monster_id(str(raw.get("monster", self.monster)))
                self.current_board = restored_b
                self.current_wh = restored_w
                self._board_has_default_birth = False
            self._log(
                f"[会话恢复] 已从上次对局恢复 {len(restored_b)} 件背包道具 / {len(restored_w)} 件仓库道具（已过视觉占格校验）。"
            )
            if src_path != self._session_path:
                self._save_session()
            return True
        except Exception:
            return False

    def _recover_missing_board_visually(
        self,
        win: ClientWindowRect,
        client_im: Optional[Any] = None,
        occ: Optional[GridOccupancy] = None,
        full_rescan: bool = False,
        push: bool = True,
    ) -> Tuple[int, int]:
        """Use pure-Python visual recognizer to recover cold-start / untracked board & warehouse items.

        Returns `(newly_added_board_count, newly_added_wh_count)`.
        """
        if not self.vision.is_available:
            return 0, 0
        if occ is None:
            occ = scan_live_grid_occupancy(win, client_im=client_im)
        if occ is None:
            return 0, 0

        with self._lock:
            cur_b = list(self.current_board)
            cur_w = list(self.current_wh)
            rows, cols = occ.rows, occ.cols
            if (rows, cols) != self.gd.board_dims_for_round(self.rnd):
                if (rows, cols) == (3, 5) and self.rnd >= 3:
                    self.rnd = 1
                elif (rows, cols) == (4, 6) and (self.rnd < 3 or self.rnd >= 5):
                    self.rnd = 3
                elif (rows, cols) == (5, 7) and self.rnd < 5:
                    self.rnd = 5

        if not full_rescan:
            known_b = 0
            for p in cur_b:
                pm = self._mask_of_item(p, cols, rows)
                if pm != 0 and (pm & occ.board_free_mask) == 0:
                    known_b |= pm
            known_w = 0
            for w in cur_w:
                wm = self._mask_of_item(w, 7, 3)
                if wm != 0 and (wm & occ.wh_free_mask) == 0:
                    known_w |= wm
            if (occ.board_occ_mask & ~known_b) == 0 and (occ.wh_occ_mask & ~known_w) == 0:
                return 0, 0

        scan = self.vision.scan_live_board(
            win,
            client_im=client_im,
            occ=occ,
            known_board=(None if full_rescan else cur_b),
            known_wh=(None if full_rescan else cur_w),
            full_rescan=full_rescan,
        )
        if scan is None:
            return 0, 0

        if full_rescan or len(scan.board_items) != len(cur_b) or len(scan.wh_items) != len(cur_w):
            added_b = len(scan.board_items) if full_rescan else max(0, len(scan.board_items) - len(cur_b))
            added_w = len(scan.wh_items) if full_rescan else max(0, len(scan.wh_items) - len(cur_w))
            # Auto-detect Monster from exclusive item prefixes (D* -> Monster_1, K* -> Monster_2, M* -> Monster_3)
            detected_mon: Optional[str] = None
            all_ids = [p.item_id for p in scan.board_items] + [w.item_id for w in scan.wh_items]
            if any(iid.startswith("D") for iid in all_ids):
                detected_mon = "Monster_1"
            elif any(iid.startswith("K") for iid in all_ids):
                detected_mon = "Monster_2"
            elif any(iid.startswith("M") for iid in all_ids):
                detected_mon = "Monster_3"
            preset_changed = False
            with self._lock:
                if detected_mon and detected_mon != self.monster:
                    self.monster = detected_mon
                    self.preset_value = ""
                    self._committed_archetype = None
                    preset_changed = True
                self.current_board = list(scan.board_items)
                self.current_wh = list(scan.wh_items)
                if scan.board_items or scan.wh_items:
                    self._board_has_default_birth = False
                self._last_solve_sig = None
                self.last_rec = None
            self._save_session()
            mode_tag = "全盘重扫" if full_rescan else "视觉补全"
            unm_note = (
                f"（另有 {scan.unmatched_board_mask.bit_count()} 格被遮挡已跳过）"
                if scan.unmatched_board_mask
                else ""
            )
            mon_note = f" · 识别怪物={self.gd.monsters[self.monster].name}" if preset_changed else ""
            self._log(
                f"[{mode_tag}] 已识别当前盘面：背包 {len(scan.board_items)} 件 / 仓库 {len(scan.wh_items)} 件"
                f"（耗时 {scan.elapsed_ms:.0f}ms）{mon_note}{unm_note}"
            )
            if push:
                self._push_state(preset_options_changed=preset_changed)
                if not self._busy and (self.current_shop or len(scan.board_items) >= 2):
                    self._trigger_async_solve(silent_empty=True, force=True)
            return added_b, added_w
        return 0, 0

    def _purge_unverified_birth_if_needed(
        self,
        board: Optional[List[PlacedItem]] = None,
        occ: Optional[GridOccupancy] = None,
    ) -> bool:
        """Never leave hardcoded R1 default birth item at (0,1) when launching mid-match!

        If the assistant launches in Round 2+ (or Round 1 with extra untracked items already placed),
        (0,1) may be occupied by a different item (e.g. 1x2 K05). Keeping a fake K01@(0,1) causes
        the auto-player to drag that unknown item and collide!
        """
        with self._lock:
            if not self._board_has_default_birth:
                return False
            birth_specs = {
                (b.item_id, b.quality, b.anchor_x, b.anchor_y, b.rotation)
                for b in self.gd.monsters[self.monster].birth_items
            }
            should_purge = self.rnd >= 2
            if not should_purge and occ is not None:
                birth_mask = 0
                for b in self.gd.monsters[self.monster].birth_items:
                    birth_mask |= self._mask_of_item(
                        PlacedItem(b.item_id, b.quality, b.anchor_x, b.anchor_y, b.rotation),
                        occ.cols,
                        occ.rows,
                    )
                if (occ.board_occ_mask & ~birth_mask) != 0 or (birth_mask & occ.board_free_mask) != 0:
                    should_purge = True
            if not should_purge:
                return False

            def _filter(lst: List[PlacedItem]) -> int:
                before = len(lst)
                lst[:] = [
                    p
                    for p in lst
                    if (p.item_id, p.quality, p.anchor_x, p.anchor_y, p.rotation) not in birth_specs
                ]
                return before - len(lst)

            removed = _filter(self.current_board)
            if board is not None and board is not self.current_board:
                removed = max(removed, _filter(board))
            self._board_has_default_birth = False

        if removed > 0:
            self._log(
                f"[状态校准] 检测到当前为第 {self.rnd} 回合（中途接入），已移除未核实的 R1 默认出生格占位，"
                "现有未同步道具将自动锁定为避障区（防止误拖撞格）。"
            )
        return removed > 0

    def _infer_refresh_count_from_cost(self, cost: int, cur_cnt: int) -> int:
        if self.gd.refresh_cost(cur_cnt) == cost:
            return cur_cnt
        for i in range(25):
            if self.gd.refresh_cost(i) == cost:
                return i
        return cur_cnt

    def _sync_visual_hud(
        self,
        win: ClientWindowRect,
        client_im: Optional[Any] = None,
        force: bool = False,
        push: bool = True,
    ) -> bool:
        """Visual HUD cold-start & verification fallback (Round / Gold / Refresh Cost, ~10-25ms).

        Packets always take precedence for 2.0s after arrival; visual HUD bridges mid-round cold
        starts, free 0G refreshes (no gold packet), or environments without Npcap.
        """
        try:
            hud = scan_live_hud(win, client_im=client_im)
        except Exception:
            return False
        if hud.round_num is None and hud.gold is None and hud.refresh_cost is None:
            return False

        now = time.monotonic()
        changed_parts: List[str] = []
        with self._lock:
            prev_hud = self._last_seen_hud
            self._last_seen_hud = hud
            cold_start = not self._hud_synced_once
            self._hud_synced_once = True
            manual_cool = (not force) and (now - self._manual_override_ts < 15.0)

            if hud.round_num is not None:
                hud_changed = prev_hud.round_num is not None and hud.round_num != prev_hud.round_num
                if force or cold_start or hud_changed or (not manual_cool and now - self._last_round_pkt_ts > 2.0):
                    if now - self._last_round_pkt_ts > 2.0 or (force and self._last_round_pkt_ts == 0.0):
                        if hud.round_num != self.rnd:
                            old_r = self.rnd
                            self.rnd = hud.round_num
                            changed_parts.append(f"回合 R{old_r}→R{self.rnd}")

            if hud.gold is not None:
                hud_changed = prev_hud.gold is not None and hud.gold != prev_hud.gold
                if force or cold_start or hud_changed or (not manual_cool and now - self._last_gold_pkt_ts > 2.0):
                    if now - self._last_gold_pkt_ts > 2.0 or (force and self._last_gold_pkt_ts == 0.0):
                        if hud.gold != self.gold:
                            old_g = self.gold
                            self.gold = hud.gold
                            changed_parts.append(f"金币 {old_g}→{self.gold}G")

            if hud.refresh_cost is not None:
                hud_changed = prev_hud.refresh_cost is not None and hud.refresh_cost != prev_hud.refresh_cost
                if force or cold_start or hud_changed or (not manual_cool and now - self._last_ref_pkt_ts > 2.0):
                    if now - self._last_ref_pkt_ts > 2.0 or (force and self._last_ref_pkt_ts == 0.0):
                        inferred = self._infer_refresh_count_from_cost(hud.refresh_cost, self.refresh_count)
                        if inferred != self.refresh_count:
                            old_rc = self.refresh_count
                            self.refresh_count = inferred
                            changed_parts.append(f"已刷 {old_rc}→{inferred}(x{hud.refresh_cost}G)")

        if changed_parts:
            self._purge_unverified_birth_if_needed()
            self._log(f"[画面同步] 已对齐游戏状态: {' · '.join(changed_parts)}")
            if push:
                self._push_state()
                if not self._busy and self.current_shop:
                    self._trigger_async_solve(silent_empty=True)
            return True
        return False

    def _sync_visual_occupancy(
        self,
        win: ClientWindowRect,
        board: List[PlacedItem],
        wh: List[PlacedItem],
        focus_first: bool = True,
    ) -> Tuple[int, int, int, int]:
        """Read live HUD + backpack/warehouse pixels (~20ms) to sync round/gold, board size, prune ghosts, and lock obstacles.

        Returns `(rows, cols, extra_board_occ_mask, extra_wh_occ_mask)`.
        """
        if focus_first:
            send_click_or_commands(
                ["focus 异环", f"move {win.origin_x + 36} {win.origin_y + 36}", "sleep 0.10"],
                stop_event=self._stop_event,
            )
        client_im = capture_game_client(win)
        if client_im is not None:
            self._sync_visual_hud(win, client_im=client_im, force=True, push=False)

        rows, cols = self.gd.board_dims_for_round(self.rnd)
        occ = scan_live_grid_occupancy(win, client_im=client_im)
        if occ is None:
            return rows, cols, 0, 0

        if (occ.rows, occ.cols) != (rows, cols):
            old_dims = f"{rows}×{cols}"
            rows, cols = occ.rows, occ.cols
            with self._lock:
                if (rows, cols) == (3, 5) and self.rnd >= 3:
                    self.rnd = 1
                elif (rows, cols) == (4, 6) and (self.rnd < 3 or self.rnd >= 5):
                    self.rnd = 3
                elif (rows, cols) == (5, 7) and self.rnd < 5:
                    self.rnd = 5
            self._log(f"[视觉同步] 检测到游戏实际盘面为 {rows}×{cols}（原 {old_dims}），已自动对齐回合尺寸！")

        # Drop unverified R1 default birth item before occupancy diffing so mid-match launches never grab an unknown item at (0,1)
        self._purge_unverified_birth_if_needed(board=board, occ=occ)

        # Prune phantom tracked items if ANY of their expected cells is 100% visually empty on screen
        pruned_b: List[str] = []
        kept_b: List[PlacedItem] = []
        known_b = 0
        for p in board:
            pm = self._mask_of_item(p, cols, rows)
            if pm != 0 and (pm & occ.board_free_mask) != 0:
                pruned_b.append(f"{p.item_id}@({p.anchor_x},{p.anchor_y})")
                continue
            kept_b.append(p)
            known_b |= pm
        if pruned_b:
            board[:] = kept_b
            self._log(f"[视觉校对] 移除背包幽灵占位（实际为空格）: {', '.join(pruned_b)}")

        pruned_w: List[str] = []
        kept_w: List[PlacedItem] = []
        known_w = 0
        for w in wh:
            wm = self._mask_of_item(w, 7, 3)
            if wm != 0 and (wm & occ.wh_free_mask) != 0:
                pruned_w.append(f"{w.item_id}@({w.anchor_x},{w.anchor_y})")
                continue
            kept_w.append(w)
            known_w |= wm
        if pruned_w:
            wh[:] = kept_w
            self._log(f"[视觉校对] 移除仓库幽灵占位（实际为空格）: {', '.join(pruned_w)}")

        extra_b = occ.board_occ_mask & ~known_b
        extra_w = occ.wh_occ_mask & ~known_w
        if (extra_b or extra_w) and self.vision.is_available:
            scan = self.vision.scan_live_board(
                win,
                client_im=client_im,
                occ=occ,
                known_board=board,
                known_wh=wh,
                full_rescan=False,
            )
            if scan is not None:
                added_b = len(scan.board_items) - len(board)
                added_w = len(scan.wh_items) - len(wh)
                if added_b > 0 or added_w > 0:
                    board[:] = scan.board_items
                    wh[:] = scan.wh_items
                    extra_b = scan.unmatched_board_mask
                    extra_w = scan.unmatched_wh_mask
                    self._log(
                        f"[视觉补全] 自动识别补齐 {added_b} 件背包道具 / {added_w} 件仓库道具"
                        f"（耗时 {scan.elapsed_ms:.0f}ms）！"
                    )
        if extra_b:
            self._log(f"[视觉避障] 检测到 {extra_b.bit_count()} 格未识别实占背包位，已自动锁定避让防撞格。")
        if extra_w:
            self._log(f"[视觉避障] 检测到 {extra_w.bit_count()} 格未识别实占仓库位，暂存与买合将自动避开。")
        return rows, cols, extra_b, extra_w

    def _execute_plan_verified(
        self,
        plan: ExecutionPlan,
        win: ClientWindowRect,
        live_board: List[PlacedItem],
        live_wh: List[PlacedItem],
        live_shop: List[ShopOffer],
        rows: int,
        cols: int,
    ) -> Tuple[bool, bool, bool, Optional[int], List[ShopOffer]]:
        """Execute `plan` step-by-step while verifying each move/buy against live s2c packets.

        Prevents dragging a shop purchase onto an occupied cell if an earlier move bounced or
        snapped differently, and immediately updates `live_board` with server-authoritative coords.
        Returns `(completed_all, needs_resolve_retry, move_blocked, latest_gold, latest_shop)`.
        """
        step_snap: Dict[str, Any] = {}
        needs_retry = False
        move_blocked = False
        latest_gold: Optional[int] = None
        latest_shop: List[ShopOffer] = list(live_shop)

        def _before(_idx: int, _st) -> None:
            s_pre, _ = self.cap.poll()
            step_snap["upds"] = len(s_pre.item_updates)
            step_snap["gh"] = len(s_pre.gold_history)
            step_snap["se"] = s_pre.shop_events
            step_snap["sold_slots"] = {o.slot for o in s_pre.latest_shop if o.sold}

        def _after(idx: int, st) -> bool:
            nonlocal needs_retry, move_blocked, latest_gold, latest_shop
            if st.kind == "refresh":
                return True

            # Wait briefly for authoritative server echo for this step
            wait_sec = 0.55 if st.kind in ("buy", "buy_merge") else 0.24
            deadline = time.time() + wait_sec
            s_now, _ = self.cap.poll()
            confirmed = False
            while time.time() < deadline and not self._stop_event.is_set():
                s_now, _ = self.cap.poll()
                new_upds = s_now.item_updates[step_snap["upds"] :]
                s2c_upds = [u for u in new_upds if u.direction == "s2c"]
                gold_changed = len(s_now.gold_history) > step_snap["gh"]
                slot_sold = (
                    st.shop_slot is not None
                    and any(o.slot == st.shop_slot and o.sold for o in s_now.latest_shop)
                    and st.shop_slot not in step_snap["sold_slots"]
                )
                if st.kind in ("buy", "buy_merge"):
                    if slot_sold or gold_changed or any(u.kind == "item_data" and u.item.item_id == st.item_id for u in s2c_upds):
                        confirmed = True
                        break
                else:
                    if s2c_upds or (st.kind == "sell" and gold_changed):
                        confirmed = True
                        break
                time.sleep(0.025)

            if s_now.latest_gold is not None and len(s_now.gold_history) > step_snap["gh"]:
                latest_gold = s_now.latest_gold
                with self._lock:
                    self._last_gold_events = len(s_now.gold_history)
                    self._last_gold_pkt_ts = time.monotonic()
            if s_now.shop_events > step_snap["se"]:
                with self._lock:
                    self._last_shop_events = s_now.shop_events
                latest_shop = list(s_now.latest_shop)

            new_upds = s_now.item_updates[step_snap["upds"] :]
            with self._lock:
                self._last_item_updates = max(self._last_item_updates, len(s_now.item_updates))

            # Apply authoritative s2c board updates cleanly (be careful: warehouse <-> backpack
            # transfers echo BOTH old-location and new-location s2c item_data packets!)
            s2c_items = [u.item for u in new_upds if u.direction == "s2c" and u.kind == "item_data"]
            server_placed: List[PlacedItem] = []
            if st.kind == "stage_to_wh":
                # Do NOT upsert warehouse s2c item_data onto backpack `live_board`!
                pass
            elif st.kind == "restore_from_wh":
                # Only the LAST s2c item_data for this item is its new backpack placement
                matching = [it for it in s2c_items if it.item_id == st.item_id]
                if matching:
                    self._upsert_board_item(live_board, matching[-1], rows, cols)
                    server_placed.append(matching[-1])
            else:
                for u in new_upds:
                    if u.direction != "s2c":
                        continue
                    if u.kind == "lattice_move":
                        self._remove_board_item(live_board, u.item)
                    elif u.kind == "item_data":
                        if st.kind == "buy" and st.in_warehouse:
                            continue
                        self._upsert_board_item(live_board, u.item, rows, cols)
                        server_placed.append(u.item)

            if st.kind in ("buy", "buy_merge"):
                if not confirmed:
                    self._log(
                        f"[安全暂停] 槽#{st.shop_slot} {st.item_id} 拖拽后未收到服务器成交确认"
                        "（目标格可能被未同步物品占用），已立即停手防错位！"
                    )
                    return False
                if st.kind == "buy" and st.in_warehouse and st.expected_item is not None and not server_placed:
                    live_wh.append(st.expected_item)
                elif st.kind == "buy" and not st.in_warehouse and st.expected_item is not None and not server_placed:
                    self._upsert_board_item(live_board, st.expected_item, rows, cols)
                elif st.kind == "buy_merge" and not server_placed and st.expected_item is not None:
                    # Fallback if merged inside warehouse without backpack s2c item_data
                    if st.in_warehouse:
                        for wi, w in enumerate(live_wh):
                            if w.item_id == st.expected_item.item_id and w.anchor_x == st.expected_item.anchor_x and w.anchor_y == st.expected_item.anchor_y:
                                live_wh[wi] = st.expected_item
                                break
                    else:
                        self._upsert_board_item(live_board, st.expected_item, rows, cols)
                return True

            if st.kind == "sell" and st.source_item is not None:
                if st.in_warehouse:
                    self._remove_board_item(live_wh, st.source_item)
                else:
                    self._remove_board_item(live_board, st.source_item)
                return True

            if st.kind == "stage_to_wh":
                # Verify via server echo OR live pixel scan that source cells actually vacated the backpack!
                moved_ok = bool(s2c_items) or any(u.direction == "s2c" and u.kind == "lattice_move" for u in new_upds)
                if not moved_ok and st.source_item is not None:
                    send_click_or_commands(
                        [f"move {win.origin_x + 36} {win.origin_y + 36}", "sleep 0.06"],
                        stop_event=self._stop_event,
                    )
                    occ_chk = scan_live_grid_occupancy(win)
                    if occ_chk is not None and (occ_chk.rows, occ_chk.cols) == (rows, cols):
                        src_m = self._mask_of_item(st.source_item, cols, rows)
                        moved_ok = (src_m != 0) and ((src_m & occ_chk.board_occ_mask) == 0)
                    else:
                        moved_ok = True
                if not moved_ok:
                    move_blocked = True
                    self._log(
                        f"[安全暂停] 暂存 {st.item_id} 到仓库失败（原背包格仍被占用），准备切换原地兜底！"
                    )
                    return False
                if st.source_item is not None:
                    self._remove_board_item(live_board, st.source_item)
                wh_final = s2c_items[-1] if s2c_items else st.expected_item
                if wh_final is not None:
                    live_wh.append(wh_final)
                return True

            if st.kind == "restore_from_wh":
                moved_ok = bool(server_placed)
                if not moved_ok and st.source_item is not None:
                    send_click_or_commands(
                        [f"move {win.origin_x + 36} {win.origin_y + 36}", "sleep 0.06"],
                        stop_event=self._stop_event,
                    )
                    occ_chk = scan_live_grid_occupancy(win)
                    if occ_chk is not None:
                        wh_m = self._mask_of_item(st.source_item, 7, 3)
                        moved_ok = (wh_m != 0) and ((wh_m & occ_chk.wh_occ_mask) == 0)
                    else:
                        moved_ok = True
                if not moved_ok:
                    move_blocked = True
                    self._log(
                        f"[安全暂停] 从仓库上阵 {st.item_id} 未生效（仓库格仍被占用），准备切换原地兜底！"
                    )
                    return False
                if st.source_item is not None:
                    self._remove_board_item(live_wh, st.source_item)
                if not server_placed and st.expected_item is not None:
                    self._upsert_board_item(live_board, st.expected_item, rows, cols)
                return True

            if st.kind == "move_board":
                if not server_placed:
                    # Move did not elicit server echo — mark blocked so caller degrades cleanly to 0-move in-place buy/merge!
                    move_blocked = True
                    future_needs_space = any(
                        ns.kind in ("buy", "move_board", "restore_from_wh") and not ns.in_warehouse
                        for ns in plan.steps[idx + 1 :]
                    )
                    if future_needs_space:
                        self._log(
                            f"[安全暂停] 移动 {st.item_id} 未收到服务器位移确认（目标格可能有阻挡），自动降级防撞格！"
                        )
                        return False
                elif st.expected_item is not None and server_placed[-1] != st.expected_item:
                    real_it = server_placed[-1]
                    if real_it.item_id != st.item_id and st.source_item is not None:
                        # A DIFFERENT real item was sitting at source_item's old cell — drop the stale phantom!
                        self._remove_board_item(live_board, st.source_item)
                        self._log(
                            f"[状态自愈] 原位实际道具为 {real_it.item_id}（非 {st.item_id}），已清除幽灵占位并按实落位置重算！"
                        )
                        needs_retry = True
                        return False
                    self._log(
                        f"[坐标校对] {real_it.item_id} 实落 ({real_it.anchor_x},{real_it.anchor_y}) r={real_it.rotation} "
                        f"!= 预期 ({st.expected_item.anchor_x},{st.expected_item.anchor_y}) r={st.expected_item.rotation}"
                    )
                    # Verify real position doesn't block any upcoming planned step's target cells
                    real_cells = set(self.geom.item_cells(real_it.item_id, real_it.anchor_x, real_it.anchor_y, real_it.rotation))
                    for ns in plan.steps[idx + 1 :]:
                        if ns.expected_item is not None and not ns.in_warehouse and ns.kind in ("buy", "move_board", "restore_from_wh"):
                            ns_cells = set(self.geom.item_cells(ns.expected_item.item_id, ns.expected_item.anchor_x, ns.expected_item.anchor_y, ns.expected_item.rotation))
                            if real_cells & ns_cells:
                                move_blocked = True
                                self._log("[安全校验] 实落位置与后续目标格冲突，自动降级防撞格！")
                                needs_retry = True
                                return False
            return True

        ok = execute_plan(
            plan,
            dry_run=False,
            stop_event=self._stop_event,
            on_progress=self._log,
            on_step_before=_before,
            on_step_done=_after,
        )
        return ok, needs_retry, move_blocked, latest_gold, latest_shop

    def _on_capture_event(self, _kind: str, _summary) -> None:
        """Triggered from wpcap immediate-mode thread (<5ms after server packet arrives)."""
        summary, _ = self.cap.poll()
        shop_updated = False
        board_changed = False
        state_changed = False
        now = time.monotonic()
        with self._lock:
            if summary.progress_events > self._last_progress_events and summary.latest_progress is not None:
                self._last_progress_events = summary.progress_events
                self._last_round_pkt_ts = now
                pr = summary.latest_progress
                new_rnd = max(1, min(12, pr.round_num))
                if new_rnd != self.rnd:
                    old_rnd = self.rnd
                    self.rnd = new_rnd
                    self.refresh_count = 0
                    self._last_ref_pkt_ts = now
                    state_changed = True
                    # Genuine new match started (R1, 0 wins, None) -> cleanly reset to birth item & archetype memory!
                    if new_rnd == 1 and pr.wins == 0 and pr.last_result == "None" and old_rnd > 1:
                        self.current_board = [
                            PlacedItem(b.item_id, b.quality, b.anchor_x, b.anchor_y, b.rotation)
                            for b in self.gd.monsters[self.monster].birth_items
                        ]
                        self.current_wh = []
                        self._board_has_default_birth = True
                        self._committed_archetype = None
                        self._last_solve_sig = None
                        board_changed = True
                        self._log(f"[抓包同步] 检测到新对局 R1，已自动重置初始背包！")
                    else:
                        self._log(f"[抓包同步] 回合变更: R{old_rnd} → R{new_rnd}（胜{pr.wins} · 重来:{pr.retries}）")

            if len(summary.gold_history) > self._last_gold_events and summary.latest_gold is not None:
                self._last_gold_events = len(summary.gold_history)
                self._last_gold_pkt_ts = now
                if summary.latest_gold != self.gold:
                    self.gold = summary.latest_gold
                    state_changed = True

            if not self._busy and len(summary.item_updates) > self._last_item_updates:
                new_upds = summary.item_updates[self._last_item_updates :]
                self._last_item_updates = len(summary.item_updates)
                rows, cols = self.gd.board_dims_for_round(self.rnd)
                for u in new_upds:
                    if u.direction != "s2c":
                        continue
                    if u.kind == "lattice_move":
                        if self._remove_board_item(self.current_board, u.item) or self._remove_board_item(
                            self.current_wh, u.item
                        ):
                            board_changed = True
                    elif u.kind == "item_data":
                        it = u.item
                        # Guard against manual warehouse drops (row 0..2) clobbering real backpack items!
                        routed_wh = False
                        if it.anchor_x <= 2 and self.vision.is_available:
                            it_cells = set(self.geom.item_cells(it.item_id, it.anchor_x, it.anchor_y, it.rotation))
                            collides_other = any(
                                old.item_id != it.item_id
                                and (set(self.geom.item_cells(old.item_id, old.anchor_x, old.anchor_y, old.rotation)) & it_cells)
                                for old in self.current_board
                            )
                            if collides_other:
                                win_chk = self.last_win or find_game_window()
                                if win_chk is not None and self.vision.verify_item_location(win_chk, it) == "warehouse":
                                    if self._upsert_board_item(self.current_wh, it, 3, 7):
                                        board_changed = True
                                        self._board_has_default_birth = False
                                    self._log(
                                        f"同步仓库变动: {it.item_id}[{QUALITY_CN[it.quality]}] @({it.anchor_x},{it.anchor_y}) rot={it.rotation}"
                                    )
                                    routed_wh = True
                        if not routed_wh:
                            if self._upsert_board_item(self.current_board, it, rows, cols):
                                board_changed = True
                                self._board_has_default_birth = False
                            self._log(
                                f"同步道具变动: {it.item_id}[{QUALITY_CN[it.quality]}] @({it.anchor_x},{it.anchor_y}) rot={it.rotation}"
                            )
            if summary.shop_events > self._last_shop_events:
                self._last_shop_events = summary.shop_events
                self.current_shop = list(summary.latest_shop)
                self.current_free = list(summary.latest_free_offers)
                if summary.latest_refresh_count is not None:
                    self._last_ref_pkt_ts = now
                    self.refresh_count = summary.latest_refresh_count
                shop_updated = True
                self._quote = "「好的！握手！」已捕获最新商店信号，正在放大功率求解…"
                self._log(
                    f"实时同步商店(#{summary.shop_events}) R{self.rnd} 金币={self.gold} 已刷={self.refresh_count}: "
                    + ", ".join(
                        f"#{o.slot}{o.item_id}[{QUALITY_CN[o.quality]}]{'(已买)' if o.sold else ''}"
                        for o in self.current_shop
                    )
                )

        if state_changed:
            self._purge_unverified_birth_if_needed()
        if board_changed:
            self._save_session()
        if shop_updated or board_changed or state_changed:
            # Push 4 shop cards & synced round/gold immediately (<15ms!), then run debounced background solver
            self._push_state()
            if not self._busy:
                if shop_updated:
                    # Fresh shop arrives: cancel any pending board debounce and solve right away
                    with self._lock:
                        if self._debounce_timer is not None:
                            self._debounce_timer.cancel()
                            self._debounce_timer = None
                    self._trigger_async_solve(silent_empty=True)
                elif (board_changed or state_changed) and self.current_shop:
                    # Burst of item_data packets while moving/dragging: debounce 220ms to coalesce into 1 clean solve!
                    with self._lock:
                        if self._debounce_timer is not None:
                            self._debounce_timer.cancel()
                        t_db = threading.Timer(0.22, lambda: (not self._busy) and self._trigger_async_solve(silent_empty=True))
                        t_db.daemon = True
                        self._debounce_timer = t_db
                        t_db.start()
        else:
            self._push_telemetry()

    def _heartbeat_loop(self) -> None:
        tick = 0
        while not self._heartbeat_stop.wait(0.8):
            if not self._ui_ready:
                continue
            tick += 1
            # Lightweight visual HUD sync every 1.6s when idle (catches cold-start / free refresh / non-Npcap)
            if tick % 2 == 0 and not self._busy:
                win = find_game_window()
                if win is not None:
                    self.last_win = win
                    if not self._initial_board_synced:
                        client_im = capture_game_client(win)
                        if client_im is not None:
                            self._sync_visual_hud(win, client_im=client_im, force=True, push=False)
                            occ = scan_live_grid_occupancy(win, client_im=client_im)
                            if occ is not None:
                                if len(self.current_board) <= 1 and not self.current_wh:
                                    if not self._try_restore_session(occ):
                                        self._purge_unverified_birth_if_needed(occ=occ)
                                self._recover_missing_board_visually(
                                    win, client_im=client_im, occ=occ, full_rescan=False, push=True
                                )
                                self._initial_board_synced = True
                                self._push_state()
                                continue
                    if self._sync_visual_hud(win, force=False, push=True):
                        continue
            self._push_telemetry()

    # --- Internal input sync & async solver ---
    def _apply_ui_inputs(self, cfg: Optional[Dict[str, Any]]) -> Tuple[List[PlacedItem], List[ShopOffer], Optional[List[str]]]:
        with self._lock:
            if cfg:
                self.monster = normalize_monster_id(cfg.get("monster", self.monster))
                self.rnd = max(1, min(12, int(cfg.get("round", self.rnd))))
                self.gold = max(0, int(cfg.get("gold", self.gold)))
                self.refresh_count = max(0, int(cfg.get("refresh_count", self.refresh_count)))
                self.economy_mode = str(cfg.get("economy_mode", self.economy_mode))
                self.preset_value = str(cfg.get("preset_value", self.preset_value))

                rows, cols = self.gd.board_dims_for_round(self.rnd)
                old_board_txt = _format_board_items(self.current_board)
                new_board_txt = str(cfg.get("board_text", ""))
                raw_board = _parse_items_entry(self.gd, new_board_txt)
                if all(isinstance(x, PlacedItem) for x in raw_board):
                    self.current_board = list(raw_board)  # type: ignore[arg-type]
                elif raw_board:
                    sr = self.solver.solve(raw_board, self.monster, self.rnd, rows=rows, cols=cols, mode="fast")
                    self.current_board = list(sr.layout.placements)
                else:
                    self.current_board = []
                if new_board_txt.strip() != old_board_txt.strip():
                    self._board_has_default_birth = False

                manual_shop = str(cfg.get("shop_text", "")).strip()
                if self.current_shop and (not manual_shop or manual_shop == self._last_synced_shop_text):
                    offers = list(self.current_shop)
                elif manual_shop:
                    offers = _parse_shop_entry(self.gd, manual_shop)
                    self.current_shop = offers
                else:
                    offers = list(self.current_shop)
            else:
                offers = list(self.current_shop)

            target_items = [normalize_item_id(x) for x in self.preset_value.split(",") if x.strip()] if self.preset_value else None
            return list(self.current_board), offers, target_items

    def _trigger_async_solve(self, silent_empty: bool = False, auto_refresh: bool = False, force: bool = False) -> None:
        with self._lock:
            board = list(self.current_board)
            wh = list(self.current_wh)
            offers = list(self.current_shop)
            free_o = list(self.current_free)
            monster = self.monster
            rnd = self.rnd
            gold = self.gold
            ref_cnt = self.refresh_count
            econ = self.economy_mode
            prev_arch = self._committed_archetype
            target_items = [normalize_item_id(x) for x in self.preset_value.split(",") if x.strip()] if self.preset_value else None
            if not offers and not free_o and len(board) + len(wh) < 2:
                if not silent_empty:
                    self._log("当前商店为空且背包不足2件！请先点「↻ 刷新同步」（或在「商店」栏手填如 G05:W,G07:W）。")
                return
            state_sig = (
                monster, rnd, gold, ref_cnt, econ, self.preset_value,
                tuple(sorted((p.item_id, p.quality, p.anchor_x, p.anchor_y, p.rotation) for p in board)),
                tuple(sorted((w.item_id, w.quality) for w in wh)),
                tuple((o.slot, o.item_id, o.quality, o.sold) for o in offers),
                tuple((o.slot, o.item_id, o.quality, o.sold) for o in free_o),
            )
            if not force and state_sig == self._last_solve_sig and self.last_rec is not None:
                return
            self._last_solve_sig = state_sig
            self._solve_seq += 1
            seq = self._solve_seq

        def _bg() -> None:
            try:
                rows, cols = self.gd.board_dims_for_round(rnd)
                rec = self.advisor.recommend(
                    monster_id=monster,
                    round_num=rnd,
                    gold=gold,
                    board_items=board,
                    shop_offers=offers,
                    warehouse_items=[ItemSpec(w.item_id, w.quality) for w in wh],
                    free_offers=free_o,
                    refresh_count=ref_cnt,
                    target_items=target_items,
                    allow_sell=True,
                    economy_mode=econ,
                    prev_archetype=prev_arch,
                )
                win = find_game_window()
                plan = (
                    plan_execution(
                        gd=self.gd,
                        geom=self.geom,
                        win=win,
                        current_board=board,
                        current_wh=wh,
                        option=rec.best_option,
                        rows=rows,
                        cols=cols,
                        auto_refresh=auto_refresh,
                        refresh_action=rec.refresh_advice.action,
                    )
                    if win is not None
                    else None
                )
                with self._lock:
                    if seq != self._solve_seq:
                        return
                    self.last_win = win
                    self.last_rec = rec
                    self.last_plan = plan
                    if rec.active_archetype_name:
                        self._committed_archetype = rec.active_archetype_name
                    if rec.pve_min_wr >= 1.15:
                        self._quote = f"「大战之前，当然要补满状态啦！」PVE预估 {rec.pve_min_wr:.2f}x · {rec.active_strategy_label}"
                    else:
                        self._quote = f"「信号连接不够强力！让我来放大功率！」当前 PVE={rec.pve_min_wr:.2f}x 建议补强"
                self._push_state()
                mv_tag = f" 搬动{rec.board_moves_required}件" if rec.board_moves_required > 0 else " 原地保位"
                self._log(
                    f"规划完成 [{rec.active_strategy_label} | PVE={rec.pve_min_wr:.2f}x |{mv_tag}]: "
                    f"{len(plan.steps) if plan else 0}步 | 分 {rec.baseline_score:.0f}->{rec.best_option.board_score:.0f} | {rec.refresh_advice.reason}"
                )
            except Exception as exc:
                self._log(f"[计算异常] {exc}")

        threading.Thread(target=_bg, daemon=True).start()

    # --- JS API methods exposed to WebView2 ---
    def play_greeting(self) -> Dict[str, Any]:
        """Play Elyms short Japanese greeting WAV asynchronously via Win32 winsound (0ms block, bypasses WebView autoplay)."""
        if not GREETING_WAV_PATH.exists():
            return {"played": False, "error": "greeting audio missing"}
        try:
            winsound.PlaySound(
                str(GREETING_WAV_PATH),
                winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
            )
            return {"played": True}
        except Exception as exc:
            return {"played": False, "error": repr(exc)}

    def get_initial_state(self) -> Dict[str, Any]:
        self._ui_ready = True
        st = self._build_state_payload()
        with self._lock:
            st["logs"] = list(self._logs)
        return st

    def set_on_top(self, flag: bool) -> bool:
        if self._window is not None:
            self._window.on_top = bool(flag)
        return bool(flag)

    def minimize_window(self) -> None:
        if self._window is not None:
            self._window.minimize()

    def close_window(self) -> None:
        self.shutdown()
        if self._window is not None:
            self._window.destroy()

    def change_monster(self, monster_id: str) -> Dict[str, Any]:
        with self._lock:
            self.monster = normalize_monster_id(monster_id)
            self.preset_value = ""
            self.current_board = [
                PlacedItem(b.item_id, b.quality, b.anchor_x, b.anchor_y, b.rotation)
                for b in self.gd.monsters[self.monster].birth_items
            ]
            self._board_has_default_birth = True
            self._committed_archetype = None
            self._last_solve_sig = None
            self.current_wh = []
            self.last_rec = None
            self.last_plan = None
            self._quote = f"「302 祈愿重新定向」已切换怪物为 {self.gd.monsters[self.monster].name}。"
        self._log(f"已切换怪物为 {self.gd.monsters[self.monster].name} 并重置初始背包。")
        return self._build_state_payload(preset_options_changed=True)

    def update_config(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            old_t = (self.rnd, self.gold, self.refresh_count)
        self._apply_ui_inputs(cfg)
        with self._lock:
            if (self.rnd, self.gold, self.refresh_count) != old_t:
                self._manual_override_ts = time.monotonic()
            self.last_rec = None
        return self._build_state_payload()

    def reset_birth_board(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        self._apply_ui_inputs(cfg)
        with self._lock:
            self.current_board = [
                PlacedItem(b.item_id, b.quality, b.anchor_x, b.anchor_y, b.rotation)
                for b in self.gd.monsters[self.monster].birth_items
            ]
            self._board_has_default_birth = True
            self.current_wh = []
            self.last_rec = None
            self.last_plan = None
        self._log(f"已重置为 {self.gd.monsters[self.monster].name} 初始背包。")
        return self._build_state_payload()

    def compute_recommendation(self, cfg: Dict[str, Any], silent_empty: bool = False) -> Dict[str, Any]:
        self._apply_ui_inputs(cfg)
        self._trigger_async_solve(silent_empty=silent_empty, auto_refresh=bool(cfg.get("auto_refresh", False)), force=True)
        return {"started": True}

    def scan_board_visual(self) -> Dict[str, Any]:
        """One-click non-intrusive visual full-board + warehouse + HUD scan (~200ms, zero clicks)."""
        if self._busy:
            return {"ok": False, "error": "当前正在执行代操，请稍后再识图。"}
        if not self.vision.is_available:
            return {"ok": False, "error": "缺少视觉特征库 item_signatures.json。"}
        win = find_game_window()
        if win is None:
            return {"ok": False, "error": "未检测到可见的《异环》窗口（请勿最小化游戏）。"}
        self.last_win = win
        client_im = capture_game_client(win)
        if client_im is None:
            return {"ok": False, "error": "截取游戏画面失败，请确认游戏未最小化。"}
        self._sync_visual_hud(win, client_im=client_im, force=True, push=False)
        occ = scan_live_grid_occupancy(win, client_im=client_im)
        if occ is None:
            return {"ok": False, "error": "当前画面不在背包/商店界面（请先回到配装页面再点识图）。"}
        self._recover_missing_board_visually(win, client_im=client_im, occ=occ, full_rescan=True, push=True)
        self._initial_board_synced = True
        with self._lock:
            nb, nw = len(self.current_board), len(self.current_wh)
            self._quote = f"「记忆锚点」视觉识图同步完成：{nb} 件背包 / {nw} 件仓库。"
        self._push_state()
        return {"ok": True, "board_count": nb, "wh_count": nw}

    def stop_action(self) -> Dict[str, Any]:
        self._stop_event.set()
        self._quote = "「好的！握手！」已触发急停，所有自动拖拽立即中止。"
        self._log("已发送停止信号（中止当前自动操作）。")
        self._push_telemetry()
        return {"stopped": True}

    def click_refresh_sync(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        if self._busy:
            return {"error": "当前正在执行任务，请先等待完成或点击停止。"}
        self._apply_ui_inputs(cfg)
        win = find_game_window()
        if win is None:
            self._log("404 遥望一座孤岛：未检测到《异环》窗口，无法点击刷新。")
            return {"error": "未检测到《异环》窗口。"}

        self._stop_event.clear()
        with self._lock:
            self._busy = True
            self._busy_mode = "refresh"
        self._push_state()

        def _worker() -> None:
            try:
                s_pre, _ = self.cap.poll()
                prev_ev = s_pre.shop_events
                rx, ry = win.refresh_btn()
                self._log(f"点击游戏刷新 ({rx}, {ry}) 等待新商店包...")
                ok, msg = send_click_or_commands(
                    ["focus 异环", "sleep 0.10", f"click {rx} {ry}", "sleep 0.22"],
                    stop_event=self._stop_event,
                )
                if not ok:
                    self._log(f"[刷新失败] {msg}")
                    return
                deadline = time.time() + 1.8
                synced = False
                while time.time() < deadline and not self._stop_event.is_set():
                    s_now, _ = self.cap.poll()
                    if s_now.shop_events > prev_ev:
                        synced = True
                        with self._lock:
                            self._last_shop_events = s_now.shop_events
                            self.current_shop = list(s_now.latest_shop)
                            self.current_free = list(s_now.latest_free_offers)
                            if s_now.latest_gold is not None:
                                self.gold = s_now.latest_gold
                                self._last_gold_pkt_ts = time.monotonic()
                            if s_now.latest_refresh_count is not None:
                                self.refresh_count = s_now.latest_refresh_count
                                self._last_ref_pkt_ts = time.monotonic()
                            else:
                                self.refresh_count += 1
                        break
                    time.sleep(0.025)
                if not synced:
                    self._log("504 访问响应超时：1.8s 内未收到新商店包（请确认处于商店界面且余额充足）。")
            finally:
                self._save_session()
                with self._lock:
                    self._busy = False
                    self._busy_mode = ""
                self._push_state()
                self._trigger_async_solve(silent_empty=True)

        threading.Thread(target=_worker, daemon=True).start()
        return {"started": True}

    def lock_recommended_slots(self, slots: Sequence[int]) -> Dict[str, Any]:
        """One-click external Win32 click on recommended shop-slot padlocks (zero injection)."""
        if self._busy:
            return {"error": "当前正在执行任务，请先等待完成。"}
        valid_slots = [int(s) for s in slots if 0 <= int(s) < 4]
        if not valid_slots:
            return {"error": "当前没有需要锁定的商店槽位。"}
        can_ctrl, _, msg = check_elev_helper_capabilities(timeout=0.25)
        if not can_ctrl:
            return {"error": f"{msg}\n请以管理员身份运行本助手。"}
        win = find_game_window()
        if win is None:
            return {"error": "404 遥望一座孤岛：未检测到《异环》窗口。"}

        cmds = ["focus 异环", "sleep 0.10"]
        for s in valid_slots:
            lx, ly = win.shop_lock(s)
            cmds.append(f"click {lx} {ly}")
            cmds.append("sleep 0.12")
        ok, res_msg = send_click_or_commands(cmds)
        if ok:
            self._log(f"[智能锁槽] 已点击锁定商店槽位 {valid_slots}。")
            return {"ok": True, "locked": valid_slots}
        self._log(f"[锁槽失败] {res_msg}")
        return {"error": res_msg}

    def start_single_autoplay(
        self,
        cfg: Dict[str, Any],
        refresh_first: bool = False,
        rearrange_only: bool = False,
    ) -> Dict[str, Any]:
        if self._busy:
            return {"error": "已有代操任务运行中。"}
        can_ctrl, has_rot, msg = check_elev_helper_capabilities(timeout=0.3)
        if not can_ctrl:
            hint = "请关闭本窗口，右键本程序选择「以管理员身份运行」并在 UAC 弹窗点「是」。" if is_frozen() else "请关闭本窗口，双击工作目录里的【启动异象竞逐助手.bat】并在 UAC 弹窗点「是」。"
            return {"error": f"{msg}\n\n{hint}"}
        win = find_game_window()
        if win is None:
            return {"error": "404 遥望一座孤岛：未检测到可见的《异环》窗口。"}

        board, offers, target_items = self._apply_ui_inputs(cfg)
        if not offers and not self.current_free and not refresh_first and not rearrange_only:
            return {"need_refresh_confirm": True, "can_rearrange_only": (len(board) + len(self.current_wh) >= 2)}

        auto_ref = bool(cfg.get("auto_refresh", False))
        self._stop_event.clear()
        with self._lock:
            self._busy = True
            self._busy_mode = "single"
            self._quote = "「后台连线」旧梦终端正在执行无碰撞单次代操（按 ESC 急停）…"
        self._push_state()

        def _worker() -> None:
            try:
                cur_shop = list(offers)
                cur_free = list(self.current_free)
                cur_gold = self.gold
                cur_ref = self.refresh_count
                if refresh_first:
                    s_pre, _ = self.cap.poll()
                    prev_ev = s_pre.shop_events
                    rx, ry = win.refresh_btn()
                    ok_r, rmsg = send_click_or_commands(["focus 异环", "sleep 0.10", f"click {rx} {ry}", "sleep 0.22"], stop_event=self._stop_event)
                    if not ok_r:
                        self._log(f"[刷新失败] {rmsg}")
                        return
                    dl = time.time() + 1.8
                    while time.time() < dl and not self._stop_event.is_set():
                        s_now, _ = self.cap.poll()
                        if s_now.shop_events > prev_ev:
                            self._last_shop_events = s_now.shop_events
                            cur_shop = list(s_now.latest_shop)
                            cur_free = list(s_now.latest_free_offers)
                            if s_now.latest_gold is not None:
                                cur_gold = s_now.latest_gold
                                with self._lock:
                                    self.gold = cur_gold
                                    self._last_gold_events = len(s_now.gold_history)
                                    self._last_gold_pkt_ts = time.monotonic()
                            if s_now.latest_refresh_count is not None:
                                cur_ref = s_now.latest_refresh_count
                                with self._lock:
                                    self.refresh_count = cur_ref
                                    self._last_ref_pkt_ts = time.monotonic()
                            else:
                                cur_ref += 1
                                with self._lock:
                                    self.refresh_count = cur_ref
                            break
                        time.sleep(0.025)
                    if not cur_shop:
                        self._log("504 访问响应超时：未捕获刷新后的商店包。")
                        return

                live_board = list(board)
                live_wh = list(self.current_wh)
                ok = False
                rec = None
                plan = None
                fallback_in_place = False
                for attempt in range(2):
                    rows, cols, extra_b, extra_w = self._sync_visual_occupancy(
                        win, live_board, live_wh, focus_first=(attempt == 0)
                    )
                    if attempt == 0:
                        with self._lock:
                            cur_gold = self.gold
                            cur_ref = self.refresh_count
                    rec = self.advisor.recommend(
                        monster_id=self.monster,
                        round_num=self.rnd,
                        gold=cur_gold,
                        board_items=live_board,
                        shop_offers=cur_shop,
                        warehouse_items=[ItemSpec(w.item_id, w.quality) for w in live_wh],
                        free_offers=cur_free,
                        refresh_count=cur_ref,
                        target_items=target_items,
                        allow_sell=True,
                        economy_mode=self.economy_mode,
                        blocked_mask=extra_b,
                        prev_archetype=self._committed_archetype,
                        max_rearrange_moves=(0 if fallback_in_place else None),
                        force_full_rearrange=(rearrange_only and not fallback_in_place),
                    )
                    if rec.active_archetype_name:
                        with self._lock:
                            self._committed_archetype = rec.active_archetype_name
                    plan = plan_execution(
                        gd=self.gd,
                        geom=self.geom,
                        win=win,
                        current_board=live_board,
                        current_wh=live_wh,
                        option=rec.best_option,
                        rows=rows,
                        cols=cols,
                        auto_refresh=auto_ref,
                        refresh_action=rec.refresh_advice.action,
                        extra_board_occ=extra_b,
                        extra_wh_occ=extra_w,
                    )
                    if plan.requires_dragrot and not has_rot:
                        self._log("当前方案需要右键旋转 (dragrot)，请以管理员运行本程序。")
                        return
                    if not plan.steps:
                        self._log("当前盘面已保持稳定且无需购买。")
                        ok = True
                        break
                    ok, needs_retry, move_blocked, srv_gold, srv_shop = self._execute_plan_verified(
                        plan, win, live_board, live_wh, cur_shop, rows, cols
                    )
                    if srv_gold is not None:
                        cur_gold = srv_gold
                    elif ok:
                        cur_gold = plan.gold_left
                    if srv_shop:
                        cur_shop = list(srv_shop)
                    if self._stop_event.is_set() or ok:
                        break
                    if move_blocked and not fallback_in_place and not rearrange_only:
                        fallback_in_place = True
                        self._log("[兜底降级] 高占格移动遇阻，自动切换「原地仅买合（0搬家）」完成本轮操作！")
                        time.sleep(0.14)
                        continue
                    if not needs_retry:
                        break
                    time.sleep(0.14)
                with self._lock:
                    self.current_board = list(live_board)
                    self.current_wh = list(live_wh)
                    if live_board or live_wh:
                        self._board_has_default_birth = False
                    self.gold = cur_gold
                    if cur_shop:
                        self.current_shop = list(cur_shop)
                    if ok:
                        self.refresh_count = cur_ref + (1 if (plan and any(s.kind == "refresh" for s in plan.steps)) else 0)
                        self.last_rec = rec
                        self.last_plan = None
                        self._quote = "「大战之前，当然要补满状态啦！」单次代操已完成。"
                    else:
                        self.last_rec = None
                        self.last_plan = None
                        self._quote = "「安全暂停」已按服务器回包保留真实盘面，可再点一次重试。"
            except Exception as exc:
                self._log(f"[执行出错] {exc}")
            finally:
                self._save_session()
                with self._lock:
                    self._busy = False
                    self._busy_mode = ""
                self._push_state()

        threading.Thread(target=_worker, daemon=True).start()
        return {"started": True}

    def start_auto_loop(self, cfg: Dict[str, Any], refresh_first: bool = False) -> Dict[str, Any]:
        if self._busy:
            return {"error": "已有代操任务运行中。"}
        can_ctrl, has_rot, msg = check_elev_helper_capabilities(timeout=0.3)
        if not can_ctrl:
            hint = "请关闭本窗口，右键本程序选择「以管理员身份运行」并在 UAC 弹窗点「是」。" if is_frozen() else "请关闭本窗口，双击工作目录里的【启动异象竞逐助手.bat】并在 UAC 弹窗点「是」。"
            return {"error": f"{msg}\n\n{hint}"}
        if not has_rot:
            return {"error": "自动刷买循环需要 dragrot 支持，请使用 启动异象竞逐助手.bat。"}
        win = find_game_window()
        if win is None:
            return {"error": "404 遥望一座孤岛：未检测到可见的《异环》窗口。"}

        board, offers, target_items = self._apply_ui_inputs(cfg)
        if not offers and not self.current_free and not refresh_first:
            return {"need_refresh_confirm": True}

        econ = self.economy_mode
        econ_cn = next((t for t, c in ECONOMY_LABELS if c == econ), econ)
        self._stop_event.clear()
        with self._lock:
            self._busy = True
            self._busy_mode = "loop"
            self._quote = f"「后台连线 · 全功率运行」{econ_cn} 自动刷买循环中（按 ESC 急停）…"
        self._push_state()
        self._log(f"=== 启动自动刷买循环 | 模式: {econ_cn} | R{self.rnd} | 起始金币: {self.gold}G ===")

        def _sleep_abortable(sec: float) -> bool:
            end_t = time.time() + sec
            while time.time() < end_t:
                if self._stop_event.is_set():
                    return False
                time.sleep(min(0.03, max(0.0, end_t - time.time())))
            return True

        def _worker() -> None:
            try:
                cur_board = list(board)
                cur_wh = list(self.current_wh)
                cur_shop = list(offers)
                cur_free = list(self.current_free)
                cur_gold = int(self.gold)
                cur_ref = int(self.refresh_count)
                rows, cols = self.gd.board_dims_for_round(self.rnd)

                def _sync_push(rec_obj=None) -> None:
                    with self._lock:
                        self.current_board = list(cur_board)
                        self.current_wh = list(cur_wh)
                        self.current_shop = list(cur_shop)
                        self.current_free = list(cur_free)
                        self.gold = cur_gold
                        self.refresh_count = cur_ref
                        if rec_obj is not None:
                            self.last_rec = rec_obj
                    self._push_state()

                def _click_refresh_and_wait() -> bool:
                    nonlocal cur_shop, cur_free, cur_gold, cur_ref
                    win_now = find_game_window() or self.last_win
                    if win_now is None:
                        self._log("[循环中止] 游戏窗口已消失。")
                        return False
                    s_before, _ = self.cap.poll()
                    prev_ev = s_before.shop_events
                    prev_gh = len(s_before.gold_history)
                    ref_cost = self.gd.refresh_cost(cur_ref)
                    rx, ry = win_now.refresh_btn()
                    self._log(f"  -> 点击刷新 (第{cur_ref + 1}次, {ref_cost}G) 等待极速抓包同步...")
                    ok_c, cmsg = send_click_or_commands(
                        ["focus 异环", "sleep 0.10", f"click {rx} {ry}", "sleep 0.22"],
                        stop_event=self._stop_event,
                    )
                    if not ok_c:
                        self._log(f"[循环中止] 刷新点击失败: {cmsg}")
                        return False
                    deadline = time.time() + 1.8
                    got_new = False
                    while time.time() < deadline and not self._stop_event.is_set():
                        s_now, _ = self.cap.poll()
                        if s_now.shop_events > prev_ev:
                            got_new = True
                            self._last_shop_events = s_now.shop_events
                            cur_shop = list(s_now.latest_shop)
                            cur_free = list(s_now.latest_free_offers)
                            if s_now.latest_gold is not None and len(s_now.gold_history) > prev_gh:
                                cur_gold = s_now.latest_gold
                                self._last_gold_pkt_ts = time.monotonic()
                            else:
                                cur_gold = max(0, cur_gold - ref_cost)
                            if s_now.latest_refresh_count is not None:
                                cur_ref = s_now.latest_refresh_count
                                self._last_ref_pkt_ts = time.monotonic()
                            else:
                                cur_ref += 1
                            break
                        time.sleep(0.025)
                    if not got_new:
                        self._log("504 访问响应超时：点击刷新后 1.8s 内未收到新商店包，循环安全停止。")
                        return False
                    self._log(
                        f"  <- 同步新商店(#{self._last_shop_events}) 余额={cur_gold}G: "
                        + ", ".join(f"#{o.slot}{o.item_id}[{QUALITY_CN[o.quality]}]" for o in cur_shop if not o.sold)
                    )
                    _sync_push()
                    return _sleep_abortable(0.14)

                if refresh_first:
                    if not _click_refresh_and_wait():
                        return

                empty_rolls = 0
                retry_count = 0
                rearranges_done = 0
                in_place_only = False
                last_was_pure_rearrange = False
                max_loop_rearranges = 2
                for cycle in range(1, 21):
                    if self._stop_event.is_set():
                        self._log("[循环中止] 收到停止信号。")
                        break
                    win_now = find_game_window() or self.last_win
                    if win_now is None:
                        self._log("[循环中止] 游戏窗口已消失。")
                        break
                    rows, cols, extra_b, extra_w = self._sync_visual_occupancy(
                        win_now, cur_board, cur_wh, focus_first=(cycle == 1)
                    )
                    if cycle == 1:
                        with self._lock:
                            cur_gold = self.gold
                            cur_ref = self.refresh_count
                    if any(not o.sold for o in cur_free):
                        rec_fp = self.advisor.recommend(
                            self.monster, self.rnd, cur_gold, cur_board, cur_shop,
                            [ItemSpec(w.item_id, w.quality) for w in cur_wh], cur_free, cur_ref,
                            target_items, True, economy_mode=econ, blocked_mask=extra_b,
                            prev_archetype=self._committed_archetype,
                            max_rearrange_moves=(0 if in_place_only else None),
                        )
                        fp = rec_fp.best_option.free_pick
                        fp_s = f"{fp.item_id}[{QUALITY_CN[fp.quality]}]{self.gd.items[fp.item_id].name}" if fp else "任意高价值件"
                        self._log(f"[循环暂停] 检测到免费自选弹窗！推荐选择: {fp_s}，请在游戏内点击后再继续。")
                        break

                    cycle_max_moves = 0 if (in_place_only or last_was_pure_rearrange or rearranges_done >= max_loop_rearranges) else None
                    rec = self.advisor.recommend(
                        self.monster, self.rnd, cur_gold, cur_board, cur_shop,
                        [ItemSpec(w.item_id, w.quality) for w in cur_wh], cur_free, cur_ref,
                        target_items, True, economy_mode=econ, blocked_mask=extra_b,
                        prev_archetype=self._committed_archetype,
                        max_rearrange_moves=cycle_max_moves,
                    )
                    if rec.active_archetype_name:
                        with self._lock:
                            self._committed_archetype = rec.active_archetype_name
                    b = rec.best_option
                    _sync_push(rec_obj=rec)
                    buy_desc = ", ".join(f"#{o.slot}{o.item_id}({QUALITY_CN[o.quality]})" for o in b.buy_items) or "不买"
                    mv_mode = "原地0搬" if cycle_max_moves == 0 else f"搬动{rec.board_moves_required}件"
                    self._log(
                        f"[第{cycle}轮 | {cur_gold}G | {rec.active_strategy_label} | PVE={rec.pve_min_wr:.2f}x | {mv_mode}] "
                        f"买=[{buy_desc}] 合并={len(b.merges)} 分 {rec.baseline_score:.0f}->{b.board_score:.0f}"
                    )

                    plan = plan_execution(
                        self.gd, self.geom, win_now, cur_board, cur_wh, b, rows, cols,
                        auto_refresh=False, refresh_action=rec.refresh_advice.action,
                        extra_board_occ=extra_b, extra_wh_occ=extra_w,
                    )
                    did_shop_tx = any(s.kind in ("buy", "buy_merge", "sell") for s in plan.steps)
                    did_board_move = any(s.kind in ("move_board", "stage_to_wh", "restore_from_wh") for s in plan.steps)
                    if plan.steps:
                        ok_exec, needs_retry, move_blocked, srv_gold, srv_shop = self._execute_plan_verified(
                            plan, win_now, cur_board, cur_wh, cur_shop, rows, cols
                        )
                        if srv_gold is not None:
                            cur_gold = srv_gold
                        elif ok_exec:
                            cur_gold = plan.gold_left
                        if srv_shop:
                            cur_shop = list(srv_shop)
                        if not ok_exec and move_blocked and not in_place_only and not self._stop_event.is_set():
                            in_place_only = True
                            retry_count += 1
                            _sync_push()
                            self._log("[兜底降级] 高占格移动遇阻，本轮后续锁定「原地仅买合（0搬家）」防卡死！")
                            if retry_count <= 2 and _sleep_abortable(0.16):
                                continue
                            break
                        if needs_retry and retry_count < 1 and not self._stop_event.is_set():
                            retry_count += 1
                            _sync_push()
                            if not _sleep_abortable(0.15):
                                break
                            continue
                        if not ok_exec:
                            _sync_push()
                            self._log("[循环中止] 拖拽校验未通过或已手动停止，已保留服务器真实盘面。")
                            break
                        retry_count = 0
                        if did_board_move:
                            rearranges_done += 1
                            if rearranges_done >= max_loop_rearranges and not in_place_only:
                                in_place_only = True
                                self._log(f"[稳态保底] 本轮已完成 {rearranges_done} 次盘面整理，后续刷买自动锁定原地买合防反复搬家。")
                        if did_shop_tx:
                            empty_rolls = 0
                            last_was_pure_rearrange = False
                        else:
                            empty_rolls += 1
                            last_was_pure_rearrange = True
                        _sync_push(rec_obj=rec)
                    else:
                        empty_rolls += 1
                        last_was_pure_rearrange = False

                    if rec.refresh_advice.action not in ("FREE_REFRESH", "REFRESH"):
                        self._log(f"[循环结束] {rec.refresh_advice.reason}")
                        if rec.lock_slots:
                            self._log(f"[智能锁槽] {rec.lock_reason}（可点商店区「🔒 一键锁槽」）")
                        _sync_push(rec_obj=rec)
                        break
                    if empty_rolls >= 6:
                        self._log(f"[循环结束] 连续 {empty_rolls} 次无有效买入提升（剩 {cur_gold}G），触发兜底停手防空转。")
                        break
                    if not _click_refresh_and_wait():
                        break
                    last_was_pure_rearrange = False

                _sync_push()
                with self._lock:
                    self._quote = f"「大战之前，当然要补满状态啦！」刷买循环完成，剩余 {cur_gold}G。"
                self._log(f"=== 自动刷买循环结束 | 剩余金币: {cur_gold}G | 本回合已刷: {cur_ref} 次 ===")
            except Exception as exc:
                self._log(f"[自动循环异常] {exc}")
            finally:
                self._save_session()
                with self._lock:
                    self._busy = False
                    self._busy_mode = ""
                self._push_state()

        threading.Thread(target=_worker, daemon=True).start()
        return {"started": True}

    def next_round(self, cfg: Dict[str, Any], click_battle: bool = False) -> Dict[str, Any]:
        self._apply_ui_inputs(cfg)
        if click_battle:
            win = find_game_window()
            if win is not None:
                sx, sy = win.start_battle_btn()
                ok, msg = send_click_or_commands(["focus 异环", "sleep 0.10", f"click {sx} {sy}"])
                self._log(f"点击开始战斗 ({sx}, {sy}): {msg}" if ok else f"点击失败: {msg}")
        with self._lock:
            self.rnd = min(12, self.rnd + 1)
            self.refresh_count = 0
            self.gold += self.gd.gold_for_round(self.rnd)
            self._manual_override_ts = 0.0
            self.last_rec = None
            self.last_plan = None
            self._quote = f"「304 今日一如往昔」已切至第 {self.rnd} 回合，等待下回合商店信号…"
        self._log(f"切换至第 {self.rnd} 回合（盘面 {self.gd.board_dims_for_round(self.rnd)}），估算金币={self.gold}G。")
        return self._build_state_payload()

    def calibrate_resolution(self) -> Dict[str, Any]:
        self._log("隐藏旧梦终端并截取《异环》窗口执行多分辨率视觉自标定...")
        win_obj = self._window
        if win_obj is not None:
            try:
                win_obj.hide()
            except Exception:
                pass
        time.sleep(0.24)
        try:
            win, prof, diag = calibrate_live_window()
            self.last_win = win
            detail = (
                f"分辨率：{prof.width}×{prof.height}（{prof.source}）\n"
                f"背包首格：({prof.col0_x:.1f}, {prof.bag_row0_y:.1f}) · 步长 {prof.pitch_x:.1f}×{prof.pitch_y:.1f}\n"
                f"刷新按钮：({prof.refresh_x:.1f}, {prof.refresh_y:.1f}) · 检出 {len(diag['detected'])}/6 控件\n"
                f"已自动写入 ui_profiles.json！"
            )
            self._log(f"标定完成 [{prof.width}×{prof.height}] ({prof.source}) 检出 {len(diag['detected'])}/6。")
            with self._lock:
                self._quote = f"「记忆锚点」已锁定 {prof.width}×{prof.height} 网格坐标！"
            return {"ok": True, "detail": detail}
        except Exception as exc:
            self._log(f"[标定失败] {exc}")
            return {"ok": False, "error": f"{exc}\n\n请确认《异环》正处于异象竞逐商店界面且未被遮挡。"}
        finally:
            if win_obj is not None:
                try:
                    win_obj.show()
                except Exception:
                    pass
            self._push_state()

    def get_meta_rankings(self) -> List[Dict[str, Any]]:
        meta_path = resolve_meta_path()
        if not meta_path.exists():
            return []
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        rows = data if isinstance(data, list) else data.get("rankings", [])
        out: List[Dict[str, Any]] = []
        for idx, row in enumerate(rows[:15], 1):
            mid = row.get("monster_id", "")
            mname = self.gd.monsters[mid].name if mid in self.gd.monsters else mid
            r_copy = dict(row)
            r_copy["rank"] = row.get("rank", idx)
            r_copy["monster_name"] = mname
            out.append(r_copy)
        return out

    def apply_meta_target(self, monster_id: str, core_csv: str) -> Dict[str, Any]:
        mid = normalize_monster_id(monster_id)
        cores = ",".join(normalize_item_id(x) for x in core_csv.split(",") if x.strip())
        with self._lock:
            changed_monster = mid != self.monster
            self.monster = mid
            label = f"榜单套用 ({cores})"
            if not any(v == cores for _, v in self.custom_presets[mid]):
                self.custom_presets[mid].append((label, cores))
            self.preset_value = cores
            if changed_monster:
                self.current_board = [
                    PlacedItem(b.item_id, b.quality, b.anchor_x, b.anchor_y, b.rotation)
                    for b in self.gd.monsters[mid].birth_items
                ]
            self._quote = f"「302 祈愿重新定向」已锁定榜单核心流派：{cores}"
        self._log(f"已从最强榜套用目标流派: [{self.gd.monsters[mid].name}] {cores}")
        self._trigger_async_solve(silent_empty=True)
        return self._build_state_payload(preset_options_changed=True)


def launch_web_gui(
    data_dir: str | Path = DEFAULT_DATA_DIR,
    monster: str = "Monster_2",
    round_num: int = 1,
) -> int:
    """Launch the Y2K Liquid-Chrome × 曳尔沐 WebView2 desktop window (falls back to Tkinter if unavailable)."""
    try:
        import webview
    except Exception:
        from .gui import launch_gui
        return launch_gui(data_dir=data_dir, monster=monster, round_num=round_num)

    backend = OldDreamBackend(data_dir=data_dir, initial_monster=monster, initial_round=round_num)
    work_h = _get_work_area_height()
    w = 524
    h = min(960, max(780, work_h - 44))
    x, y = 24, max(20, (work_h - h) // 2)
    if backend.last_win is not None and backend.last_win.origin_x >= w + 16:
        x = backend.last_win.origin_x - w - 14

    index_url = str((WEB_UI_DIR / "index.html").resolve())
    win = webview.create_window(
        title="旧梦终端 · 异象竞逐配装代操助手",
        url=index_url,
        js_api=backend,
        width=w,
        height=h,
        x=x,
        y=y,
        resizable=True,
        min_size=(470, 740),
        frameless=True,
        easy_drag=False,
        shadow=True,
        on_top=True,
        background_color="#060a14",
        text_select=False,
    )
    backend.attach_window(win)
    win.events.loaded += backend.trigger_intro
    win.events.closed += lambda: backend.shutdown()
    icon_arg = str(APP_ICON_PATH) if APP_ICON_PATH.exists() else None
    webview.start(backend.start_services, gui="edgechromium", http_server=False, icon=icon_arg)
    backend.shutdown()
    return 0
