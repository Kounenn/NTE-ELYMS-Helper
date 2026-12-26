"""Always-on-top Tkinter GUI overlay for StowageTussle (异象竞逐) Assistant.

Features:
- Real-time passive Npcap UDP capture (auto-detects dynamic NTE DS ports, sync=True).
- Live auto-sync of shop 4-slots, free-pick offers, and exact gold balance.
- Manual override & quick board editor for mid-round starts.
- Visual 5x7 color-coded board preview + buy/merge/sell/refresh recommendation.
- One-click elevated external auto-play (「一键代操」) with collision-free warehouse staging,
  right-click rotation (`dragrot`), game window auto-focus, and instant ESC abort.
- Built-in multi-resolution visual self-calibration (720p ~ 4K / ultrawide / 16:10).
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .auto_play import (
    ExecutionPlan,
    check_elev_helper_capabilities,
    execute_plan,
    is_current_process_admin,
    plan_execution,
    send_click_or_commands,
)
from .data import (
    DEFAULT_DATA_DIR,
    GameData,
    QUALITY_CN,
    load_game_data,
    normalize_item_id,
    normalize_monster_id,
    normalize_quality,
)
from .evaluator import BoardEvaluator
from .geometry import BoardLayout, GeometryCache, PlacedItem, build_board_layout
from .live_capture import LiveCaptureSession, ROOT_DIR
from .paths import resolve_meta_path
from .shop import ShopAdvisor, ShopOffer, ShopRecommendation
from .solver import BoardSolver, ItemSpec
from .ui_calib import (
    ClientWindowRect,
    calibrate_live_window,
    enable_dpi_awareness,
    find_game_window,
)

# Color palette (sleek dark gaming overlay)
BG_MAIN = "#11161f"
BG_CARD = "#1a2230"
BG_INPUT = "#242f42"
FG_TEXT = "#e6edf3"
FG_MUTED = "#94a3b8"
ACCENT_EMERALD = "#10b981"
ACCENT_EMERALD_HOVER = "#059669"
ACCENT_BLUE = "#2563eb"
ACCENT_AMBER = "#d97706"
ACCENT_RED = "#dc2626"
ACCENT_CYAN = "#38bdf8"

QUALITY_COLORS: Dict[str, Tuple[str, str]] = {
    "WHITE": ("#cbd5e1", "#0f172a"),
    "GREEN": ("#4ade80", "#052e16"),
    "BLUE": ("#60a5fa", "#0c1d3d"),
    "PURPLE": ("#c084fc", "#2e1065"),
    "ORANGE": ("#fb923c", "#431407"),
}

MONSTER_LABELS = [
    ("空铠甲 (Monster_2)", "Monster_2"),
    ("分解者 (Monster_1)", "Monster_1"),
    ("棉绒绒 (Monster_3)", "Monster_3"),
]

ECONOMY_LABELS = [
    ("智能留币冲上限 (推荐·R5/R7发力)", "smart"),
    ("暴力花光金币 (All-in刷买到底)", "spend_all"),
    ("平衡EV (收益>阈值才刷)", "balanced"),
]

META_PRESETS: Dict[str, List[Tuple[str, str]]] = {
    "Monster_2": [
        ("自动最优 (动态追踪流派)", ""),
        ("T0 双武器架极限技能流 (K01+K05+K02+G03+G04+G31)", "K01,K05,K02,G03,G04,G31"),
        ("T0 破甲创生爆发流 (K01+K05+H04+H05+H01+H06)", "K01,K05,H04,H05,H01,H06"),
        ("T0 破甲处刑爆发流 (K01+K05+K02+K04+G03+G05)", "K01,K05,K02,K04,G03,G05"),
        ("T1 不死荆棘铁处女流 (K02+K01+K03+K04+G20+G29)", "K02,K01,K03,K04,G20,G29"),
        ("T1 护盾疾速连携流 (K01+K03+K04+G05+G07+G29)", "K01,K03,K04,G05,G07,G29"),
    ],
    "Monster_3": [
        ("自动最优 (动态追踪流派)", ""),
        ("T0 破甲双技暴击秒杀流 (M01+M02+M04+G03+G04+G05)", "M01,M02,M04,G03,G04,G05"),
        ("T0 创生叠层爆破流 (M01+M02+H04+H05+H01+H06)", "M01,M02,H04,H05,H01,H06"),
        ("T1 覆纹浸染高频碎甲流 (M02+M01+M04+H12+H13+H14)", "M02,M01,M04,H12,H13,H14"),
        ("T1 药柜无限药剂吸血流 (M01+M02+G28+M06+G33+G34)", "M01,M02,G28,M06,G33,G34"),
    ],
    "Monster_1": [
        ("自动最优 (动态追踪流派)", ""),
        ("T0 分解射线爆破流 (D04+D01+G03+G04+G05+G22)", "D04,D01,G03,G04,G05,G22"),
        ("T1 创生美食机枪流 (D04+G01+H02+H03+D02+G07)", "D04,G01,H02,H03,D02,G07"),
        ("T1 毒伤减伤续航流 (D01+D04+G12+G10+G19+G13)", "D01,D04,G12,G10,G19,G13"),
        ("T1 剧毒浊燃金月流 (D01+D02+D03+D05+G12+H18)", "D01,D02,D03,D05,G12,H18"),
    ],
}


def _parse_items_entry(gd: GameData, text: str) -> List[PlacedItem | ItemSpec]:
    """Parse shorthand like 'K01:G@0,1,0; G05:W' or 'K01:G, G05:W'."""
    out: List[PlacedItem | ItemSpec] = []
    if not text.strip():
        return out
    tokens = [t.strip() for t in text.replace(";", ",").replace("，", ",").split(",") if t.strip()]
    # Re-merge @r,c,rot coordinates if comma-separated
    merged_tokens: List[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if "@" in tok and i + 1 < len(tokens) and tokens[i + 1].isdigit():
            # e.g. K01:G@0 , 1 (, 0)
            parts = [tok, tokens[i + 1]]
            i += 2
            if i < len(tokens) and tokens[i].isdigit() and len(tokens[i]) == 1 and int(tokens[i]) <= 3:
                parts.append(tokens[i])
                i += 1
            merged_tokens.append(",".join(parts))
        else:
            merged_tokens.append(tok)
            i += 1

    for tok in merged_tokens:
        coord_part = ""
        if "@" in tok:
            tok, coord_part = tok.split("@", 1)
        if ":" in tok:
            raw_id, raw_q = tok.split(":", 1)
            q = normalize_quality(raw_q)
        else:
            raw_id, q = tok, "WHITE"
        iid = normalize_item_id(raw_id)
        if iid not in gd.items:
            continue
        if coord_part:
            nums = [int(x) for x in coord_part.split(",") if x.strip().lstrip("-").isdigit()]
            if len(nums) >= 2:
                rot = nums[2] % 4 if len(nums) >= 3 else 0
                out.append(PlacedItem(iid, q, nums[0], nums[1], rot))
                continue
        out.append(ItemSpec(iid, q))
    return out


def _parse_shop_entry(gd: GameData, text: str) -> List[ShopOffer]:
    offers: List[ShopOffer] = []
    if not text.strip():
        return offers
    tokens = [t.strip() for t in text.replace(";", ",").replace("，", ",").split(",") if t.strip()]
    for idx, tok in enumerate(tokens[:4]):
        if tok in ("-", "_", "无", "sold"):
            continue
        if ":" in tok:
            raw_id, raw_q = tok.split(":", 1)
            q = normalize_quality(raw_q)
        else:
            raw_id, q = tok, "WHITE"
        iid = normalize_item_id(raw_id)
        if iid in gd.items:
            offers.append(ShopOffer(idx, iid, q, sold=False, is_free=False))
    return offers


def _format_board_items(items: Sequence[PlacedItem]) -> str:
    return "; ".join(f"{p.item_id}:{p.quality[0]}@{p.anchor_x},{p.anchor_y},{p.rotation}" for p in items)


class StowageAssistantGUI:
    def __init__(self, data_dir: str | Path = DEFAULT_DATA_DIR, initial_monster: str = "Monster_2", initial_round: int = 1) -> None:
        enable_dpi_awareness()
        self.gd: GameData = load_game_data(data_dir)
        self.geom = GeometryCache(self.gd)
        self.ev = BoardEvaluator(self.gd, self.geom)
        self.solver = BoardSolver(self.gd, self.ev, self.geom)
        self.advisor = ShopAdvisor(self.gd, self.solver, self.ev, self.geom)

        self.monster = normalize_monster_id(initial_monster)
        self.rnd = max(1, min(12, int(initial_round)))
        self.gold = self.gd.gold_for_round(self.rnd)
        self.refresh_count = 0
        self.current_board: List[PlacedItem] = [
            PlacedItem(b.item_id, b.quality, b.anchor_x, b.anchor_y, b.rotation)
            for b in self.gd.monsters[self.monster].birth_items
        ]
        self.current_wh: List[PlacedItem] = []
        self.current_shop: List[ShopOffer] = []
        self.current_free: List[ShopOffer] = []
        self.last_rec: Optional[ShopRecommendation] = None
        self.last_plan: Optional[ExecutionPlan] = None
        self.last_win: Optional[ClientWindowRect] = find_game_window()

        self._last_shop_events = 0
        self._last_item_updates = 0
        self._last_synced_shop_text = ""
        self._busy = False
        self._stop_event = threading.Event()
        self._event_scheduled = False
        self._solve_seq = 0
        self._meta_win: Optional[tk.Toplevel] = None
        self._meta_text_cache: Optional[str] = None
        self._ui_queue: "queue.SimpleQueue[Callable[[], None]]" = queue.SimpleQueue()

        # Clean up any leftover disk live_gui_*.pcap files from older versions (new wpcap mode uses 0 disk!)
        cap_dir = ROOT_DIR / "captures"
        if cap_dir.exists():
            for old in cap_dir.glob("live_gui*"):
                try:
                    old.unlink()
                except OSError:
                    pass
        self.cap = LiveCaptureSession(seconds=7200, on_event=self._on_capture_event)

        # Build Tk window
        self.root = tk.Tk()
        self.root.title("异象竞逐 · 配装与一键代操助手")
        self.root.configure(bg=BG_MAIN)
        self.root.attributes("-topmost", True)
        self.root.resizable(True, True)
        self._place_window()
        self._setup_styles()
        self._build_ui()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.cap.start()
        self._log(f"极速内存抓包已启动（Npcap Immediate Mode，仅过滤《异环》端口，零磁盘占用）: {self.cap.read_log_tail(120)}")
        self._refresh_status_pills()
        self._draw_board(build_board_layout(self.gd, self.current_board, *self.gd.board_dims_for_round(self.rnd), self.geom))
        self.root.after(20, self._drain_ui_queue)
        self.root.after(400, self._poll_live_capture)

    def _post_ui(self, fn: Callable[[], None]) -> None:
        """Thread-safe dispatch to Tkinter main thread (avoids Python 3.14 Tcl/Tk cross-thread errors)."""
        self._ui_queue.put(fn)

    def _drain_ui_queue(self) -> None:
        try:
            while True:
                fn = self._ui_queue.get_nowait()
                try:
                    fn()
                except Exception as exc:
                    print(f"[UI callback err] {exc}")
        except queue.Empty:
            pass
        finally:
            try:
                self.root.after(20, self._drain_ui_queue)
            except Exception:
                pass

    def _place_window(self) -> None:
        w, h = 460, 835
        sw = self.root.winfo_screenwidth()
        x = max(8, min(16, sw - w - 12))
        if self.last_win is not None and self.last_win.origin_x >= w + 16:
            x = self.last_win.origin_x - w - 12
        self.root.geometry(f"{w}x{h}+{x}+36")

    def _setup_styles(self) -> None:
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TCombobox", fieldbackground=BG_INPUT, background=BG_CARD, foreground=FG_TEXT)
        style.configure("TSpinbox", fieldbackground=BG_INPUT, background=BG_CARD, foreground=FG_TEXT)

    def _build_ui(self) -> None:
        # 1. Header & Status Pills
        hdr = tk.Frame(self.root, bg=BG_CARD, padx=10, pady=8)
        hdr.pack(fill="x", padx=8, pady=(8, 4))

        top_row = tk.Frame(hdr, bg=BG_CARD)
        top_row.pack(fill="x")
        tk.Label(
            top_row, text="异象竞逐 · 零注入配装代操助手", bg=BG_CARD, fg=FG_TEXT, font=("Microsoft YaHei UI", 11, "bold")
        ).pack(side="left")
        self.var_topmost = tk.BooleanVar(value=True)
        tk.Checkbutton(
            top_row,
            text="置顶",
            variable=self.var_topmost,
            command=lambda: self.root.attributes("-topmost", self.var_topmost.get()),
            bg=BG_CARD,
            fg=FG_MUTED,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            activeforeground=FG_TEXT,
            font=("Microsoft YaHei UI", 8),
        ).pack(side="right")

        pills = tk.Frame(hdr, bg=BG_CARD)
        pills.pack(fill="x", pady=(6, 0))
        self.lbl_admin = tk.Label(pills, text="● 检查权限中...", bg=BG_CARD, fg=FG_MUTED, font=("Microsoft YaHei UI", 8, "bold"))
        self.lbl_admin.pack(anchor="w")
        self.lbl_win = tk.Label(pills, text="● 检查游戏窗口...", bg=BG_CARD, fg=FG_MUTED, font=("Microsoft YaHei UI", 8))
        self.lbl_win.pack(anchor="w")
        self.lbl_cap = tk.Label(pills, text="● 抓包初始化中...", bg=BG_CARD, fg=FG_MUTED, font=("Microsoft YaHei UI", 8))
        self.lbl_cap.pack(anchor="w")

        # 2. Match Config Card
        cfg = tk.Frame(self.root, bg=BG_CARD, padx=10, pady=8)
        cfg.pack(fill="x", padx=8, pady=4)

        r1 = tk.Frame(cfg, bg=BG_CARD)
        r1.pack(fill="x", pady=(0, 5))
        tk.Label(r1, text="怪物:", bg=BG_CARD, fg=FG_MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.var_monster = tk.StringVar(value=next(lbl for lbl, mid in MONSTER_LABELS if mid == self.monster))
        self.cmb_monster = ttk.Combobox(r1, textvariable=self.var_monster, values=[lbl for lbl, _ in MONSTER_LABELS], state="readonly", width=16)
        self.cmb_monster.pack(side="left", padx=(4, 8))
        self.cmb_monster.bind("<<ComboboxSelected>>", self._on_monster_changed)

        tk.Label(r1, text="回合:", bg=BG_CARD, fg=FG_MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.var_round = tk.IntVar(value=self.rnd)
        sp_r = tk.Spinbox(r1, from_=1, to=12, textvariable=self.var_round, width=3, bg=BG_INPUT, fg=FG_TEXT, insertbackground=FG_TEXT, relief="flat", command=self._on_round_changed)
        sp_r.pack(side="left", padx=(3, 8))

        tk.Label(r1, text="金币:", bg=BG_CARD, fg="#fbbf24", font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
        self.var_gold = tk.IntVar(value=self.gold)
        tk.Spinbox(r1, from_=0, to=999, textvariable=self.var_gold, width=4, bg=BG_INPUT, fg="#fde047", insertbackground=FG_TEXT, relief="flat").pack(side="left", padx=(3, 8))

        tk.Label(r1, text="已刷:", bg=BG_CARD, fg=FG_MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.var_refresh_cnt = tk.IntVar(value=0)
        tk.Spinbox(r1, from_=0, to=20, textvariable=self.var_refresh_cnt, width=2, bg=BG_INPUT, fg=FG_TEXT, insertbackground=FG_TEXT, relief="flat").pack(side="left", padx=(3, 0))

        r2 = tk.Frame(cfg, bg=BG_CARD)
        r2.pack(fill="x", pady=(0, 5))
        tk.Label(r2, text="流派:", bg=BG_CARD, fg=FG_MUTED, font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.var_preset = tk.StringVar(value=META_PRESETS[self.monster][0][0])
        self.cmb_preset = ttk.Combobox(r2, textvariable=self.var_preset, values=[x[0] for x in META_PRESETS[self.monster]], state="readonly", width=34)
        self.cmb_preset.pack(side="left", padx=(4, 0), fill="x", expand=True)

        r2b = tk.Frame(cfg, bg=BG_CARD)
        r2b.pack(fill="x", pady=(0, 5))
        tk.Label(r2b, text="经济:", bg=BG_CARD, fg="#fbbf24", font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
        self.var_economy = tk.StringVar(value=ECONOMY_LABELS[0][0])
        self.cmb_economy = ttk.Combobox(r2b, textvariable=self.var_economy, values=[x[0] for x in ECONOMY_LABELS], state="readonly", width=34)
        self.cmb_economy.pack(side="left", padx=(4, 0), fill="x", expand=True)
        self.cmb_economy.bind("<<ComboboxSelected>>", lambda _e: self._compute_recommendation_async(silent_empty=True))

        # Board items entry (auto-updated + editable)
        r3 = tk.Frame(cfg, bg=BG_CARD)
        r3.pack(fill="x", pady=(0, 4))
        tk.Label(r3, text="背包:", bg=BG_CARD, fg=FG_MUTED, font=("Microsoft YaHei UI", 8)).pack(side="left")
        self.var_board = tk.StringVar(value=_format_board_items(self.current_board))
        tk.Entry(r3, textvariable=self.var_board, bg=BG_INPUT, fg=FG_TEXT, insertbackground=FG_TEXT, relief="flat", font=("Consolas", 8)).pack(side="left", fill="x", expand=True, padx=4)
        tk.Button(r3, text="初始", command=self._reset_birth_board, bg="#334155", fg=FG_TEXT, relief="flat", font=("Microsoft YaHei UI", 8), padx=5).pack(side="right")

        # Manual shop entry (auto-filled by PCAP, or user can type shorthand mid-round)
        r4 = tk.Frame(cfg, bg=BG_CARD)
        r4.pack(fill="x")
        tk.Label(r4, text="商店:", bg=BG_CARD, fg=FG_MUTED, font=("Microsoft YaHei UI", 8)).pack(side="left")
        self.var_shop = tk.StringVar(value="")
        tk.Entry(r4, textvariable=self.var_shop, bg=BG_INPUT, fg=ACCENT_CYAN, insertbackground=FG_TEXT, relief="flat", font=("Consolas", 8)).pack(side="left", fill="x", expand=True, padx=4)
        self.var_auto_refresh = tk.BooleanVar(value=False)
        tk.Checkbutton(
            r4,
            text="自动刷",
            variable=self.var_auto_refresh,
            bg=BG_CARD,
            fg=FG_MUTED,
            selectcolor=BG_INPUT,
            activebackground=BG_CARD,
            font=("Microsoft YaHei UI", 8),
        ).pack(side="right")

        # 3. Live 4-Slot Shop Bar
        shop_frame = tk.Frame(self.root, bg=BG_CARD, padx=8, pady=6)
        shop_frame.pack(fill="x", padx=8, pady=4)
        tk.Label(shop_frame, text="当前抓包商店（刷新或换回合后自动同步）", bg=BG_CARD, fg=FG_MUTED, font=("Microsoft YaHei UI", 8)).pack(anchor="w")
        slots_row = tk.Frame(shop_frame, bg=BG_CARD)
        slots_row.pack(fill="x", pady=(4, 0))
        self.slot_labels: List[tk.Label] = []
        for idx in range(4):
            lbl = tk.Label(
                slots_row,
                text=f"槽#{idx}\n等待同步",
                bg=BG_INPUT,
                fg=FG_MUTED,
                font=("Microsoft YaHei UI", 8),
                width=12,
                height=2,
                relief="flat",
                bd=1,
            )
            lbl.pack(side="left", fill="x", expand=True, padx=2)
            self.slot_labels.append(lbl)

        # 4. Primary Action Buttons
        btn_card = tk.Frame(self.root, bg=BG_MAIN, padx=8, pady=2)
        btn_card.pack(fill="x")

        row_primary = tk.Frame(btn_card, bg=BG_MAIN)
        row_primary.pack(fill="x", pady=(2, 4))
        self.btn_calc = tk.Button(
            row_primary,
            text="计算推荐",
            command=self._on_compute_clicked,
            bg=ACCENT_BLUE,
            fg="#ffffff",
            activebackground="#1d4ed8",
            relief="flat",
            font=("Microsoft YaHei UI", 9, "bold"),
            pady=7,
            cursor="hand2",
        )
        self.btn_calc.pack(side="left", fill="x", expand=True, padx=(0, 3))

        self.btn_auto = tk.Button(
            row_primary,
            text="⚡ 单次代操",
            command=self._on_autoplay_clicked,
            bg=ACCENT_EMERALD,
            fg="#ffffff",
            activebackground=ACCENT_EMERALD_HOVER,
            relief="flat",
            font=("Microsoft YaHei UI", 9, "bold"),
            pady=7,
            cursor="hand2",
        )
        self.btn_auto.pack(side="left", fill="x", expand=True, padx=3)

        self.btn_loop = tk.Button(
            row_primary,
            text="🤖 自动刷买循环",
            command=self._on_auto_loop_clicked,
            bg="#7c3aed",
            fg="#ffffff",
            activebackground="#6d28d9",
            relief="flat",
            font=("Microsoft YaHei UI", 9, "bold"),
            pady=7,
            cursor="hand2",
        )
        self.btn_loop.pack(side="left", fill="x", expand=True, padx=3)

        self.btn_stop = tk.Button(
            row_primary,
            text="停止",
            command=self._on_stop_clicked,
            bg=ACCENT_RED,
            fg="#ffffff",
            activebackground="#b91c1c",
            relief="flat",
            font=("Microsoft YaHei UI", 9, "bold"),
            pady=7,
            width=5,
            cursor="hand2",
        )
        self.btn_stop.pack(side="left", padx=(3, 0))

        row_secondary = tk.Frame(btn_card, bg=BG_MAIN)
        row_secondary.pack(fill="x", pady=(0, 4))
        tk.Button(
            row_secondary,
            text="🔄 点击刷新并同步",
            command=self._on_refresh_shop_clicked,
            bg=ACCENT_AMBER,
            fg="#ffffff",
            relief="flat",
            font=("Microsoft YaHei UI", 8, "bold"),
            pady=5,
            cursor="hand2",
        ).pack(side="left", fill="x", expand=True, padx=(0, 3))
        tk.Button(
            row_secondary,
            text="⚔ 开战/下回合",
            command=self._on_next_round_clicked,
            bg="#475569",
            fg="#ffffff",
            relief="flat",
            font=("Microsoft YaHei UI", 8, "bold"),
            pady=5,
            cursor="hand2",
        ).pack(side="left", fill="x", expand=True, padx=3)
        tk.Button(
            row_secondary,
            text="📐 校准分辨率",
            command=self._on_calibrate_clicked,
            bg="#334155",
            fg="#ffffff",
            relief="flat",
            font=("Microsoft YaHei UI", 8, "bold"),
            pady=5,
            cursor="hand2",
        ).pack(side="left", fill="x", expand=True, padx=3)
        tk.Button(
            row_secondary,
            text="🏆 最强榜",
            command=self._on_show_meta_clicked,
            bg="#334155",
            fg="#fde047",
            relief="flat",
            font=("Microsoft YaHei UI", 8, "bold"),
            pady=5,
            cursor="hand2",
        ).pack(side="left", fill="x", expand=True, padx=(3, 0))

        # 5. Visual 5x7 Board Preview Canvas
        board_card = tk.Frame(self.root, bg=BG_CARD, padx=8, pady=6)
        board_card.pack(fill="x", padx=8, pady=4)
        self.lbl_rec_summary = tk.Label(
            board_card,
            text="盘面预览（等待计算或抓包同步...）",
            bg=BG_CARD,
            fg=ACCENT_CYAN,
            font=("Microsoft YaHei UI", 9, "bold"),
            anchor="w",
            justify="left",
        )
        self.lbl_rec_summary.pack(fill="x", pady=(0, 4))

        self.canvas = tk.Canvas(board_card, width=406, height=230, bg="#0d1117", highlightthickness=0)
        self.canvas.pack()

        # 6. Log & Step Preview Box
        log_card = tk.Frame(self.root, bg=BG_CARD, padx=8, pady=6)
        log_card.pack(fill="both", expand=True, padx=8, pady=(4, 8))
        tk.Label(log_card, text="决策与执行日志（操作中按 ESC 可随时紧急停止）", bg=BG_CARD, fg=FG_MUTED, font=("Microsoft YaHei UI", 8)).pack(anchor="w")
        self.txt_log = tk.Text(
            log_card,
            height=9,
            bg="#0d1117",
            fg="#cbd5e1",
            insertbackground=FG_TEXT,
            relief="flat",
            font=("Consolas", 8),
            wrap="word",
        )
        self.txt_log.pack(fill="both", expand=True, pady=(3, 0))

    # --- Helpers ---
    def _log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        def _append():
            self.txt_log.insert("end", f"[{ts}] {msg}\n")
            self.txt_log.see("end")
        if threading.current_thread() is threading.main_thread():
            _append()
        else:
            self._post_ui(_append)

    def _refresh_status_pills(self) -> None:
        # 1. Elevation status
        if is_current_process_admin():
            self.lbl_admin.config(text="● 权限: 管理员直接操控 [已就绪，可直接驱动《异环》]", fg="#4ade80")
        else:
            ok, _rot, msg = check_elev_helper_capabilities(timeout=0.25)
            if ok:
                self.lbl_admin.config(text="● 权限: 提权助手 v2 [管理员在线]", fg="#4ade80")
            else:
                self.lbl_admin.config(
                    text="● 权限: 未提权！请关闭后双击 启动异象竞逐助手.bat（点UAC是）",
                    fg="#f87171",
                )

        # 2. Game window status
        self.last_win = find_game_window()
        if self.last_win is not None:
            pr = self.last_win.active_profile()
            self.lbl_win.config(
                text=f"● 窗口: 异环 {self.last_win.width}×{self.last_win.height} @({self.last_win.origin_x},{self.last_win.origin_y}) [{pr.source}]",
                fg="#38bdf8",
            )
        else:
            self.lbl_win.config(text="● 窗口: 未检测到《异环》窗口（请先进入游戏）", fg="#fbbf24")

    def _update_shop_cards(self, offers: Sequence[ShopOffer]) -> None:
        by_slot = {o.slot: o for o in offers}
        parts = []
        for idx in range(4):
            o = by_slot.get(idx)
            if o is None:
                self.slot_labels[idx].config(text=f"槽#{idx}\n空/未同步", bg=BG_INPUT, fg=FG_MUTED)
            else:
                it = self.gd.items.get(o.item_id)
                name = it.name[:6] if it else o.item_id
                if o.sold:
                    self.slot_labels[idx].config(text=f"槽#{idx} {o.item_id}\n{name} [已买]", bg="#1e293b", fg="#64748b")
                else:
                    bg, fg = QUALITY_COLORS.get(o.quality, (BG_INPUT, FG_TEXT))
                    cost = o.cost(self.gd)
                    self.slot_labels[idx].config(
                        text=f"槽#{idx} {o.item_id}({QUALITY_CN[o.quality]})\n{name} {cost}G",
                        bg=bg,
                        fg=fg,
                    )
                    parts.append(f"{o.item_id}:{o.quality[0]}")
        if offers:
            txt = ", ".join(parts)
            self._last_synced_shop_text = txt
            self.var_shop.set(txt)

    def _draw_board(self, layout: BoardLayout) -> None:
        c = self.canvas
        c.delete("all")
        rows_u, cols_u = layout.rows, layout.cols
        cell_w, cell_h = 54, 42
        pad_x, pad_y = 14, 10
        # Draw full 5x7 frame showing unlocked vs locked cells
        for r in range(5):
            for col in range(7):
                x0 = pad_x + col * cell_w
                y0 = pad_y + r * cell_h
                x1, y1 = x0 + cell_w - 3, y0 + cell_h - 3
                unlocked = r < rows_u and col < cols_u
                fill = "#1e293b" if unlocked else "#0f141c"
                outline = "#334155" if unlocked else "#1a202c"
                c.create_rectangle(x0, y0, x1, y1, fill=fill, outline=outline, width=1)

        # Draw placed items
        for idx, p in enumerate(layout.placements):
            cells = self.geom.item_cells(p.item_id, p.anchor_x, p.anchor_y, p.rotation)
            bg, fg = QUALITY_COLORS.get(p.quality, ("#94a3b8", "#0f172a"))
            for r, col in cells:
                x0 = pad_x + col * cell_w + 1
                y0 = pad_y + r * cell_h + 1
                x1, y1 = x0 + cell_w - 5, y0 + cell_h - 5
                c.create_rectangle(x0, y0, x1, y1, fill=bg, outline="#0f172a", width=2)
            # Label on top-left cell of item
            r0, c0 = min(cells)
            cx = pad_x + c0 * cell_w + (cell_w - 3) / 2
            cy = pad_y + r0 * cell_h + (cell_h - 3) / 2
            short = self.gd.items[p.item_id].name[:3]
            rot_txt = f"↻{p.rotation}" if p.rotation else ""
            c.create_text(cx, cy - 6, text=f"{p.item_id}{rot_txt}", fill=fg, font=("Consolas", 8, "bold"))
            c.create_text(cx, cy + 7, text=short, fill=fg, font=("Microsoft YaHei UI", 7))

    # --- Instant Event-Driven Live Capture Sync ---
    def _on_capture_event(self, _kind: str, _summary) -> None:
        """Called from wpcap immediate-mode thread (<5ms after packet arrives); coalesces UI dispatch."""
        if self._event_scheduled:
            return
        self._event_scheduled = True
        self._post_ui(self._process_capture_update)

    def _reconcile_live_item(self, it: PlacedItem) -> bool:
        """Merge a live s2c item_data update into self.current_board without creating overlaps."""
        if it.item_id not in self.gd.items:
            return False
        rows, cols = self.gd.board_dims_for_round(self.rnd)
        cells = self.geom.item_cells(it.item_id, it.anchor_x, it.anchor_y, it.rotation)
        if not cells or any(r < 0 or r >= rows or c < 0 or c >= cols for r, c in cells):
            return False
        new_set = set(cells)
        updated: List[PlacedItem] = []
        changed = False
        for old in self.current_board:
            old_cells = set(self.geom.item_cells(old.item_id, old.anchor_x, old.anchor_y, old.rotation))
            if old_cells & new_set:
                if old != it:
                    changed = True
                continue
            updated.append(old)
        updated.append(it)
        if not changed and len(updated) != len(self.current_board):
            changed = True
        if changed:
            self.current_board = updated
            self.var_board.set(_format_board_items(self.current_board))
        return changed

    def _process_capture_update(self) -> None:
        self._event_scheduled = False
        try:
            summary, _ = self.cap.poll()
            self._update_capture_pill(summary)

            board_changed = False
            if summary.latest_gold is not None and summary.latest_gold != self.gold:
                self.gold = summary.latest_gold
                self.var_gold.set(self.gold)

            if len(summary.item_updates) > self._last_item_updates:
                new_upds = summary.item_updates[self._last_item_updates :]
                self._last_item_updates = len(summary.item_updates)
                for u in new_upds:
                    if u.direction == "s2c" and u.kind == "item_data":
                        it = u.item
                        if not self._busy and self._reconcile_live_item(it):
                            board_changed = True
                        self._log(f"同步道具变动: {it.item_id}[{QUALITY_CN[it.quality]}] @({it.anchor_x},{it.anchor_y}) rot={it.rotation}")

            shop_updated = summary.shop_events > self._last_shop_events
            if shop_updated:
                self._last_shop_events = summary.shop_events
                self.current_shop = list(summary.latest_shop)
                self.current_free = list(summary.latest_free_offers)
                self._update_shop_cards(self.current_shop)
                self._log(
                    f"实时同步商店(#{summary.shop_events}) 金币={self.gold}: "
                    + ", ".join(
                        f"#{o.slot}{o.item_id}[{QUALITY_CN[o.quality]}]{'(已买)' if o.sold else ''}"
                        for o in self.current_shop
                    )
                )

            if not self._busy:
                if shop_updated or (board_changed and self.current_shop):
                    self._compute_recommendation_async(silent_empty=True)
                elif board_changed:
                    rows, cols = self.gd.board_dims_for_round(self.rnd)
                    self._draw_board(build_board_layout(self.gd, self.current_board, rows, cols, self.geom))
        except Exception as exc:
            self._log(f"实时同步异常: {exc}")

    def _update_capture_pill(self, summary) -> None:
        ports_str = ",".join(str(p) for p in summary.detected_server_ports) if summary.detected_server_ports else "仅游戏端口"
        if self.cap.is_running:
            col = "#4ade80" if summary.udp_packets > 0 else "#fbbf24"
            self.lbl_cap.config(
                text=f"● 抓包: 极速直连 (游戏UDP={summary.udp_packets} | 商店={summary.shop_events} | 端口={ports_str})",
                fg=col,
            )
        else:
            err = self.cap.last_error or "请检查 Npcap"
            self.lbl_cap.config(text=f"● 抓包: 已停止 ({err[:36]})", fg="#f87171")

    def _poll_live_capture(self) -> None:
        """Lightweight O(1) heartbeat for UDP packet counter (<0.05ms, never blocks UI)."""
        try:
            summary, had_event = self.cap.poll()
            self._update_capture_pill(summary)
            if had_event or summary.shop_events > self._last_shop_events or len(summary.item_updates) > self._last_item_updates:
                self._process_capture_update()
        except Exception:
            pass
        finally:
            self.root.after(400, self._poll_live_capture)

    # --- Event Handlers ---
    def _on_monster_changed(self, _evt=None) -> None:
        lbl = self.var_monster.get()
        self.monster = next(mid for l, mid in MONSTER_LABELS if l == lbl)
        presets = META_PRESETS[self.monster]
        self.cmb_preset["values"] = [x[0] for x in presets]
        self.var_preset.set(presets[0][0])
        self._reset_birth_board()

    def _on_round_changed(self) -> None:
        self.rnd = max(1, min(12, int(self.var_round.get())))
        rows, cols = self.gd.board_dims_for_round(self.rnd)
        self._draw_board(build_board_layout(self.gd, self.current_board, rows, cols, self.geom))

    def _reset_birth_board(self) -> None:
        self.current_board = [
            PlacedItem(b.item_id, b.quality, b.anchor_x, b.anchor_y, b.rotation)
            for b in self.gd.monsters[self.monster].birth_items
        ]
        self.current_wh = []
        self.var_board.set(_format_board_items(self.current_board))
        rows, cols = self.gd.board_dims_for_round(self.rnd)
        self._draw_board(build_board_layout(self.gd, self.current_board, rows, cols, self.geom))
        self._log(f"已重置为 {self.gd.monsters[self.monster].name} 初始背包。")

    def _sync_inputs_from_ui(self) -> Tuple[List[PlacedItem], List[ShopOffer], Optional[List[str]]]:
        self.rnd = max(1, min(12, int(self.var_round.get())))
        self.gold = max(0, int(self.var_gold.get()))
        self.refresh_count = max(0, int(self.var_refresh_cnt.get()))

        rows, cols = self.gd.board_dims_for_round(self.rnd)
        raw_board = _parse_items_entry(self.gd, self.var_board.get())
        if all(isinstance(x, PlacedItem) for x in raw_board):
            board = list(raw_board)  # type: ignore[arg-type]
        elif raw_board:
            sr = self.solver.solve(raw_board, self.monster, self.rnd, rows=rows, cols=cols, mode="fast")
            board = list(sr.layout.placements)
        else:
            board = []
        self.current_board = board

        # Prefer live PCAP offers unless the user manually edited the shop entry box
        manual_txt = self.var_shop.get().strip()
        if self.current_shop and (not manual_txt or manual_txt == self._last_synced_shop_text):
            offers = list(self.current_shop)
        elif manual_txt:
            offers = _parse_shop_entry(self.gd, manual_txt)
            self._update_shop_cards(offers)
        else:
            offers = list(self.current_shop)

        preset_lbl = self.var_preset.get()
        target_str = next((t for l, t in META_PRESETS[self.monster] if l == preset_lbl), "")
        target_items = [normalize_item_id(x) for x in target_str.split(",") if x.strip()] if target_str else None
        return board, offers, target_items

    def _current_economy_mode(self) -> str:
        lbl = self.var_economy.get()
        return next((code for text, code in ECONOMY_LABELS if text == lbl), "smart")

    def _compute_recommendation(self, silent_empty: bool = False) -> Optional[ExecutionPlan]:
        board, offers, target_items = self._sync_inputs_from_ui()
        if not offers and not self.current_free:
            if not silent_empty:
                self._log("当前商店为空！请先点一次「🔄 点击刷新并同步」（或在「商店」栏手动填入如 G05:W,G07:W,G19:W,G08:W）。")
            return None

        rows, cols = self.gd.board_dims_for_round(self.rnd)
        econ = self._current_economy_mode()
        rec = self.advisor.recommend(
            monster_id=self.monster,
            round_num=self.rnd,
            gold=self.gold,
            board_items=board,
            shop_offers=offers,
            warehouse_items=[ItemSpec(w.item_id, w.quality) for w in self.current_wh],
            free_offers=self.current_free,
            refresh_count=self.refresh_count,
            target_items=target_items,
            allow_sell=True,
            economy_mode=econ,
        )
        self.last_rec = rec
        b = rec.best_option
        self._draw_board(b.solve_result.layout)

        buy_str = ", ".join(f"#{o.slot}{o.item_id}({QUALITY_CN[o.quality]})" for o in b.buy_items) or "不买"
        ref_cn = {
            "FREE_REFRESH": "免费刷",
            "REFRESH": f"建议刷({rec.refresh_advice.refresh_cost}G)",
            "HOLD_GOLD": f"留币({rec.gold_reserve_target}G线)" if rec.gold_reserve_target > 0 else "停刷",
            "NO_GOLD": "余额不足",
        }.get(rec.refresh_advice.action, rec.refresh_advice.action)
        pve_tag = f"PVE稳({rec.pve_min_wr:.2f}x)" if rec.pve_min_wr >= 1.15 else f"PVE险({rec.pve_min_wr:.2f}x)"
        self.lbl_rec_summary.config(
            text=f"{rec.active_strategy_label} | {pve_tag} | 买:{buy_str} | 剩{b.gold_left}G | {ref_cn}"
        )

        self.last_win = find_game_window()
        if self.last_win is None:
            self._log("已算出最优摆法，但未检测到《异环》窗口，无法生成屏幕坐标。")
            self.last_plan = None
            return None

        plan = plan_execution(
            gd=self.gd,
            geom=self.geom,
            win=self.last_win,
            current_board=board,
            current_wh=self.current_wh,
            option=b,
            rows=rows,
            cols=cols,
            auto_refresh=self.var_auto_refresh.get(),
            refresh_action=rec.refresh_advice.action,
        )
        self.last_plan = plan
        self._log(
            f"规划完成 [{rec.active_strategy_label} | {pve_tag}]: {len(plan.steps)}步 | "
            f"盘面分 {rec.baseline_score:.1f}->{b.board_score:.1f} | {rec.refresh_advice.reason}"
        )
        for i, st in enumerate(plan.steps, 1):
            self._log(f"  {i}. {st.desc}")
        for w in plan.warnings:
            self._log(f"  [!] {w}")
        return plan

    def _apply_computed_recommendation(
        self,
        rec: ShopRecommendation,
        plan: Optional[ExecutionPlan],
    ) -> None:
        self.last_rec = rec
        self.last_plan = plan
        b = rec.best_option
        self._draw_board(b.solve_result.layout)

        buy_str = ", ".join(f"#{o.slot}{o.item_id}({QUALITY_CN[o.quality]})" for o in b.buy_items) or "不买"
        ref_cn = {
            "FREE_REFRESH": "免费刷",
            "REFRESH": f"建议刷({rec.refresh_advice.refresh_cost}G)",
            "HOLD_GOLD": f"留币({rec.gold_reserve_target}G线)" if rec.gold_reserve_target > 0 else "停刷",
            "NO_GOLD": "余额不足",
        }.get(rec.refresh_advice.action, rec.refresh_advice.action)
        pve_tag = f"PVE稳({rec.pve_min_wr:.2f}x)" if rec.pve_min_wr >= 1.15 else f"PVE险({rec.pve_min_wr:.2f}x)"
        self.lbl_rec_summary.config(
            text=f"{rec.active_strategy_label} | {pve_tag} | 买:{buy_str} | 剩{b.gold_left}G | {ref_cn}"
        )
        if plan is None:
            self._log("已算出最优摆法，但未检测到《异环》窗口，无法生成屏幕坐标。")
            return
        self._log(
            f"规划完成 [{rec.active_strategy_label} | {pve_tag}]: {len(plan.steps)}步 | "
            f"盘面分 {rec.baseline_score:.1f}->{b.board_score:.1f} | {rec.refresh_advice.reason}"
        )
        for i, st in enumerate(plan.steps, 1):
            self._log(f"  {i}. {st.desc}")
        for w in plan.warnings:
            self._log(f"  [!] {w}")

    def _compute_recommendation_async(self, silent_empty: bool = False) -> None:
        """Non-blocking background recommendation solve so Tkinter UI never freezes."""
        board, offers, target_items = self._sync_inputs_from_ui()
        if not offers and not self.current_free:
            if not silent_empty:
                self._log("当前商店为空！请先点一次「🔄 点击刷新并同步」（或在「商店」栏手动填入如 G05:W,G07:W,G19:W,G08:W）。")
            return
        self._solve_seq += 1
        seq = self._solve_seq
        monster = self.monster
        rnd = self.rnd
        gold = self.gold
        ref_cnt = self.refresh_count
        wh_copy = list(self.current_wh)
        free_copy = list(self.current_free)
        econ = self._current_economy_mode()
        auto_ref = self.var_auto_refresh.get()
        self.lbl_rec_summary.config(text="正在后台高速计算最优买/合/摆方案...")

        def _bg() -> None:
            try:
                rows, cols = self.gd.board_dims_for_round(rnd)
                rec = self.advisor.recommend(
                    monster_id=monster,
                    round_num=rnd,
                    gold=gold,
                    board_items=board,
                    shop_offers=offers,
                    warehouse_items=[ItemSpec(w.item_id, w.quality) for w in wh_copy],
                    free_offers=free_copy,
                    refresh_count=ref_cnt,
                    target_items=target_items,
                    allow_sell=True,
                    economy_mode=econ,
                )
                win = find_game_window()
                plan = (
                    plan_execution(
                        gd=self.gd,
                        geom=self.geom,
                        win=win,
                        current_board=board,
                        current_wh=wh_copy,
                        option=rec.best_option,
                        rows=rows,
                        cols=cols,
                        auto_refresh=auto_ref,
                        refresh_action=rec.refresh_advice.action,
                    )
                    if win is not None
                    else None
                )
                def _finish() -> None:
                    if seq != self._solve_seq:
                        return
                    self.last_win = win
                    self._apply_computed_recommendation(rec, plan)
                self._post_ui(_finish)
            except Exception as exc:
                self._log(f"[计算异常] {exc}")

        threading.Thread(target=_bg, daemon=True).start()

    def _on_compute_clicked(self) -> None:
        self._refresh_status_pills()
        self._compute_recommendation_async(silent_empty=False)

    def _set_busy(self, busy: bool, label: str = "") -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        self.btn_auto.config(state=state, text=(label or "执行中...") if busy else "⚡ 单次代操")
        self.btn_loop.config(state=state, text=(label or "循环中...") if busy else "🤖 自动刷买循环")
        self.btn_calc.config(state=state)

    def _on_auto_loop_clicked(self) -> None:
        """Continuous real-time adaptive roll-buy-place loop (respects smart/spend_all/balanced economy mode)."""
        if self._busy:
            return
        self._refresh_status_pills()
        can_ctrl, has_rot, msg = check_elev_helper_capabilities(timeout=0.35)
        if not can_ctrl:
            self._log(f"[无法启动循环] {msg}")
            messagebox.showwarning(
                "需要管理员权限",
                f"{msg}\n\n请关闭本窗口，双击工作目录里的【启动异象竞逐助手.bat】并在弹出 UAC 框时点「是」。",
            )
            return
        if not has_rot:
            messagebox.showwarning("输入助手版本过旧", "自动刷买循环需要支持右键旋转 (dragrot)，请使用 启动异象竞逐助手.bat。")
            return
        if self.last_win is None:
            messagebox.showwarning("未找到游戏窗口", "未检测到可见的《异环》窗口，请先进入商店界面。")
            return

        board, offers, target_items = self._sync_inputs_from_ui()
        econ = self._current_economy_mode()
        econ_cn = next((t for t, c in ECONOMY_LABELS if c == econ), econ)

        need_initial_refresh = not offers and not self.current_free
        if need_initial_refresh:
            ans = messagebox.askyesno(
                "尚未抓到当前商店",
                f"当前模式：【{econ_cn}】\n\n尚未捕获当前这页商店数据包，是否先自动点击一次游戏内【刷新】获取商店并直接开始自动刷买循环？",
            )
            if not ans:
                return

        self._stop_event.clear()
        self._set_busy(True, "刷买循环中...")
        self._log(f"=== 启动自动刷买循环 | 模式: {econ_cn} | R{self.rnd} | 起始金币: {self.gold}G (按 ESC 随时急停) ===")

        def _sleep_abortable(sec: float) -> bool:
            end_t = time.time() + sec
            while time.time() < end_t:
                if self._stop_event.is_set():
                    return False
                time.sleep(min(0.05, max(0.0, end_t - time.time())))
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

                def _push_ui_state(rec_obj=None, layout_obj=None) -> None:
                    def _do():
                        self.current_board = list(cur_board)
                        self.current_wh = list(cur_wh)
                        self.current_shop = list(cur_shop)
                        self.current_free = list(cur_free)
                        self.gold = cur_gold
                        self.refresh_count = cur_ref
                        self.var_gold.set(cur_gold)
                        self.var_refresh_cnt.set(cur_ref)
                        self.var_board.set(_format_board_items(cur_board))
                        if cur_shop:
                            self._update_shop_cards(cur_shop)
                        if layout_obj is not None:
                            self._draw_board(layout_obj)
                        else:
                            self._draw_board(build_board_layout(self.gd, cur_board, rows, cols, self.geom))
                        if rec_obj is not None:
                            b0 = rec_obj.best_option
                            buy_s = ", ".join(f"#{o.slot}{o.item_id}({QUALITY_CN[o.quality]})" for o in b0.buy_items) or "不买"
                            pve_s = f"PVE稳({rec_obj.pve_min_wr:.2f}x)" if rec_obj.pve_min_wr >= 1.15 else f"PVE险({rec_obj.pve_min_wr:.2f}x)"
                            self.lbl_rec_summary.config(
                                text=f"[循环] {rec_obj.active_strategy_label} | {pve_s} | 买:{buy_s} | 剩{cur_gold}G"
                            )
                    self._post_ui(_do)

                def _click_refresh_and_wait() -> bool:
                    nonlocal cur_shop, cur_free, cur_gold, cur_ref
                    win_now = find_game_window() or self.last_win
                    if win_now is None:
                        self._log("[循环中止] 未找到《异环》窗口。")
                        return False
                    s_before, _ = self.cap.poll()
                    prev_ev = s_before.shop_events
                    prev_gh = len(s_before.gold_history)
                    ref_cost = self.gd.refresh_cost(cur_ref)
                    rx, ry = win_now.refresh_btn()
                    self._log(f"  -> 点击刷新 (第{cur_ref + 1}次, {ref_cost}G) 并等待新商店数据包...")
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
                            else:
                                cur_gold = max(0, cur_gold - ref_cost)
                            cur_ref += 1
                            break
                        time.sleep(0.025)
                    if not got_new:
                        self._log("[循环停止] 点击刷新后 2.4s 内未收到新商店回包（余额不足或已离开商店）。")
                        return False
                    self._log(
                        f"  <- 同步新商店(#{self._last_shop_events}) 余额={cur_gold}G: "
                        + ", ".join(f"#{o.slot}{o.item_id}[{QUALITY_CN[o.quality]}]" for o in cur_shop if not o.sold)
                    )
                    _push_ui_state()
                    return _sleep_abortable(0.18)

                if need_initial_refresh:
                    if not _click_refresh_and_wait():
                        return

                empty_rolls = 0
                max_cycles = 25
                for cycle in range(1, max_cycles + 1):
                    if self._stop_event.is_set():
                        self._log("[循环中止] 收到停止信号。")
                        break

                    if any(not o.sold for o in cur_free):
                        rec_fp = self.advisor.recommend(
                            monster_id=self.monster,
                            round_num=self.rnd,
                            gold=cur_gold,
                            board_items=cur_board,
                            shop_offers=cur_shop,
                            warehouse_items=[ItemSpec(w.item_id, w.quality) for w in cur_wh],
                            free_offers=cur_free,
                            refresh_count=cur_ref,
                            target_items=target_items,
                            allow_sell=True,
                            economy_mode=econ,
                        )
                        fp = rec_fp.best_option.free_pick
                        fp_str = f"{fp.item_id}[{QUALITY_CN[fp.quality]}]{self.gd.items[fp.item_id].name}" if fp else "任意高价值件"
                        self._log(f"[循环暂停] 检测到免费自选弹窗！推荐选择: {fp_str}，请在游戏内点击后再继续。")
                        break

                    rec = self.advisor.recommend(
                        monster_id=self.monster,
                        round_num=self.rnd,
                        gold=cur_gold,
                        board_items=cur_board,
                        shop_offers=cur_shop,
                        warehouse_items=[ItemSpec(w.item_id, w.quality) for w in cur_wh],
                        free_offers=cur_free,
                        refresh_count=cur_ref,
                        target_items=target_items,
                        allow_sell=True,
                        economy_mode=econ,
                    )
                    b = rec.best_option
                    _push_ui_state(rec_obj=rec, layout_obj=b.solve_result.layout)

                    buy_desc = ", ".join(f"#{o.slot}{o.item_id}({QUALITY_CN[o.quality]})" for o in b.buy_items) or "不买"
                    self._log(
                        f"[第{cycle}轮 | {cur_gold}G | {rec.active_strategy_label} | PVE={rec.pve_min_wr:.2f}x] "
                        f"决策: 买=[{buy_desc}] 合并={len(b.merges)} 分 {rec.baseline_score:.0f}->{b.board_score:.0f}"
                    )

                    win_now = find_game_window() or self.last_win
                    if win_now is None:
                        self._log("[循环中止] 游戏窗口已消失。")
                        break

                    plan = plan_execution(
                        gd=self.gd,
                        geom=self.geom,
                        win=win_now,
                        current_board=cur_board,
                        current_wh=cur_wh,
                        option=b,
                        rows=rows,
                        cols=cols,
                        auto_refresh=False,
                        refresh_action=rec.refresh_advice.action,
                    )

                    if plan.steps:
                        s_pre, _ = self.cap.poll()
                        pre_gh = len(s_pre.gold_history)
                        pre_se = s_pre.shop_events
                        had_buy = any(st.kind in ("buy", "buy_merge") for st in plan.steps)

                        ok_exec = execute_plan(plan, dry_run=False, stop_event=self._stop_event, on_progress=self._log)
                        if not ok_exec:
                            self._log("[循环中止] 拖拽执行被中断。")
                            break

                        # Poll fast (<30ms steps) for immediate server confirmation of gold/sold status
                        s_post, _ = self.cap.poll()
                        if had_buy:
                            confirm_end = time.time() + 1.0
                            while time.time() < confirm_end and not self._stop_event.is_set():
                                s_post, _ = self.cap.poll()
                                if len(s_post.gold_history) > pre_gh or s_post.shop_events > pre_se:
                                    break
                                time.sleep(0.03)
                            if self._stop_event.is_set():
                                break
                        else:
                            if not _sleep_abortable(0.18):
                                break
                            s_post, _ = self.cap.poll()

                        if had_buy and len(s_post.gold_history) == pre_gh and s_post.shop_events == pre_se:
                            self._log(
                                "[安全暂停] 下发购买拖拽后 1.0s 未收到服务器金币/已售回包（可能未精准拖入或窗口被遮挡），"
                                "已暂停自动循环以免状态错位！可点「校准分辨率」检查坐标。"
                            )
                            break

                        cur_board = list(plan.final_board)
                        cur_wh = list(plan.final_warehouse)
                        if s_post.latest_gold is not None and len(s_post.gold_history) > pre_gh:
                            cur_gold = s_post.latest_gold
                        else:
                            cur_gold = plan.gold_left
                        if s_post.shop_events > pre_se:
                            self._last_shop_events = s_post.shop_events
                            cur_shop = list(s_post.latest_shop)
                        empty_rolls = 0
                        _push_ui_state(rec_obj=rec)
                    else:
                        empty_rolls += 1

                    # Re-check refresh decision with latest synced gold
                    ref_act = rec.refresh_advice.action
                    if ref_act not in ("FREE_REFRESH", "REFRESH"):
                        self._log(f"[循环结束] {rec.refresh_advice.reason}")
                        break

                    if econ == "spend_all" and empty_rolls >= 6 and cur_gold < 12:
                        self._log(f"[循环结束] 连续 {empty_rolls} 次刷新均无有效提升且剩 {cur_gold}G，安全停手。")
                        break

                    if not _click_refresh_and_wait():
                        break

                _push_ui_state()
                self._log(f"=== 自动刷买循环结束 | 剩余金币: {cur_gold}G | 本回合已刷: {cur_ref} 次 ===")
            except Exception as exc:
                self._log(f"[自动循环异常] {exc}")
            finally:
                self._post_ui(lambda: self._set_busy(False))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_autoplay_clicked(self) -> None:
        if self._busy:
            return
        self._refresh_status_pills()
        can_ctrl, has_rot, msg = check_elev_helper_capabilities(timeout=0.35)
        if not can_ctrl:
            self._log(f"[无法代操] {msg}")
            messagebox.showwarning(
                "需要管理员权限",
                f"{msg}\n\n解决办法：\n关闭本窗口，双击工作目录里的【启动异象竞逐助手.bat】并在弹出 UAC 框时点「是」。",
            )
            return

        if self.last_win is None:
            messagebox.showwarning("未找到游戏窗口", "未检测到可见的《异环》窗口，请先打开游戏并进入异象竞逐商店界面。")
            return

        # If shop not yet synced, offer one-click refresh-then-autoplay!
        _, offers, _ = self._sync_inputs_from_ui()
        if not offers and not self.current_free:
            ans = messagebox.askyesno(
                "尚未抓到当前商店数据包",
                "因为是中途启动抓包，当前这页商店尚未被捕获。\n\n"
                "是否立即自动点击一次游戏内【刷新】按钮来同步新商店并自动代操？\n"
                "（如果不想刷新，请点「否」，在上方「商店」框手动输入道具如 G05:W,G07:W 再点代操）",
            )
            if ans:
                self._on_refresh_shop_clicked(chain_autoplay=True)
            return

        plan = self._compute_recommendation(silent_empty=False)
        if plan is None:
            return
        if plan.requires_dragrot and not has_rot:
            messagebox.showwarning("输入助手版本过旧", "当前方案需要拖动时右键旋转，请重启提权助手或使用 启动异象竞逐助手.bat。")
            return
        if not plan.steps:
            self._log("当前已是最优摆法且无需购买，无需操作。")
            return

        self._stop_event.clear()
        self._set_busy(True)

        def _worker():
            try:
                ok = execute_plan(plan, dry_run=False, stop_event=self._stop_event, on_progress=self._log)
                if ok:
                    def _apply_after():
                        self.current_board = list(plan.final_board)
                        self.current_wh = list(plan.final_warehouse)
                        self.gold = plan.gold_left
                        self.var_gold.set(self.gold)
                        self.var_board.set(_format_board_items(self.current_board))
                        if any(s.kind == "refresh" for s in plan.steps):
                            self.refresh_count += 1
                            self.var_refresh_cnt.set(self.refresh_count)
                        rows, cols = self.gd.board_dims_for_round(self.rnd)
                        self._draw_board(build_board_layout(self.gd, self.current_board, rows, cols, self.geom))
                        self.last_plan = None
                    self._post_ui(_apply_after)
            except Exception as exc:
                self._log(f"[执行出错] {exc}")
            finally:
                self._post_ui(lambda: self._set_busy(False))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_stop_clicked(self) -> None:
        self._stop_event.set()
        self._log("已发送停止信号（正在中止当前操作）。")

    def _on_refresh_shop_clicked(self, chain_autoplay: bool = False) -> None:
        if self._busy:
            return
        self._refresh_status_pills()
        if self.last_win is None:
            self._log("未检测到《异环》窗口，无法点击刷新。")
            return
        rx, ry = self.last_win.refresh_btn()
        self._stop_event.clear()
        self._set_busy(True)
        prev_ev = self._last_shop_events

        def _worker():
            try:
                self._log(f"点击游戏刷新按钮 ({rx}, {ry}) 并等待新商店包...")
                ok, msg = send_click_or_commands(["focus 异环", "sleep 0.12", f"click {rx} {ry}", "sleep 0.25"], stop_event=self._stop_event)
                if not ok:
                    self._log(f"[刷新失败] {msg}")
                    return
                # Wait up to 1.8s (25ms poll) for immediate-mode shop packet
                deadline = time.time() + 1.8
                synced = False
                while time.time() < deadline and not self._stop_event.is_set():
                    summary, _ = self.cap.poll()
                    if summary.shop_events > prev_ev:
                        synced = True
                        break
                    time.sleep(0.025)

                def _after():
                    self.refresh_count += 1
                    self.var_refresh_cnt.set(self.refresh_count)
                    summary, _ = self.cap.poll()
                    if summary.latest_gold is not None:
                        self.gold = summary.latest_gold
                        self.var_gold.set(self.gold)
                    if summary.shop_events > prev_ev:
                        self._last_shop_events = summary.shop_events
                        self.current_shop = list(summary.latest_shop)
                        self.current_free = list(summary.latest_free_offers)
                        self._update_shop_cards(self.current_shop)
                        self._log(
                            f"已同步刷新后的新商店(#{summary.shop_events}): "
                            + ", ".join(f"#{o.slot}{o.item_id}[{QUALITY_CN[o.quality]}]" for o in self.current_shop if not o.sold)
                        )
                        self._set_busy(False)
                        self._compute_recommendation_async(silent_empty=True)
                        if chain_autoplay:
                            self.root.after(150, self._on_autoplay_clicked)
                        return
                    self._log("已点击刷新，但 1.8s 内未收到商店包（请确认处于商店界面且刷新未被禁用）。")
                    self._set_busy(False)

                self._post_ui(_after)
            except Exception as exc:
                self._log(f"[刷新异常] {exc}")
                self._post_ui(lambda: self._set_busy(False))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_next_round_clicked(self) -> None:
        self._refresh_status_pills()
        ans = messagebox.askyesnocancel(
            "开战 / 切换下一回合",
            "点击「是」：自动点击游戏内【开始战斗】并把助手切到下一回合；\n"
            "点击「否」：仅把助手切到下一回合（不点击游戏）；\n"
            "点击「取消」：返回。",
        )
        if ans is None:
            return
        if ans and self.last_win is not None:
            sx, sy = self.last_win.start_battle_btn()
            ok, msg = send_click_or_commands(["focus 异环", "sleep 0.12", f"click {sx} {sy}"])
            self._log(f"点击开始战斗 ({sx}, {sy}): {msg}" if ok else f"点击失败: {msg}")
        self.rnd = min(12, self.rnd + 1)
        self.refresh_count = 0
        self.gold += self.gd.gold_for_round(self.rnd)
        self.var_round.set(self.rnd)
        self.var_refresh_cnt.set(0)
        self.var_gold.set(self.gold)
        self._on_round_changed()
        self._log(f"已切换至第 {self.rnd} 回合（盘面 {self.gd.board_dims_for_round(self.rnd)}），估算金币={self.gold}（下回合商店发包后自动精确校准）。")

    def _on_calibrate_clicked(self) -> None:
        self._log("正在隐藏浮窗并截取《异环》画面进行多分辨率自动标定...")
        self.root.withdraw()
        self.root.update()
        time.sleep(0.22)
        try:
            win, prof, diag = calibrate_live_window()
            self.last_win = win
            self._log(
                f"视觉标定完成 [{prof.width}×{prof.height}] ({prof.source}): "
                f"背包=({prof.col0_x:.1f},{prof.bag_row0_y:.1f}) 步长={prof.pitch_x:.1f}×{prof.pitch_y:.1f}, "
                f"刷新=({prof.refresh_x:.1f},{prof.refresh_y:.1f}), 检出项={len(diag['detected'])}/6"
            )
            messagebox.showinfo(
                "分辨率标定成功",
                f"分辨率: {prof.width}×{prof.height}\n"
                f"模式: {prof.source}\n"
                f"背包首格: ({prof.col0_x:.1f}, {prof.bag_row0_y:.1f}) 格距 {prof.pitch_x:.1f}×{prof.pitch_y:.1f}\n"
                f"刷新按钮: ({prof.refresh_x:.1f}, {prof.refresh_y:.1f})\n"
                f"已自动保存到 ui_profiles.json！",
            )
        except Exception as exc:
            self._log(f"[标定失败] {exc}")
            messagebox.showerror("标定失败", f"{exc}\n\n请确保《异环》处于异象竞逐商店界面且未被遮挡。")
        finally:
            self.root.deiconify()
            self._refresh_status_pills()

    def _on_show_meta_clicked(self) -> None:
        if self._meta_win is not None and self._meta_win.winfo_exists():
            self._meta_win.deiconify()
            self._meta_win.lift()
            return
        if self._meta_text_cache is None:
            meta_path = resolve_meta_path()
            if not meta_path.exists():
                messagebox.showinfo("最强配装榜", "未找到 meta_builds_r10.json，请先运行 python -m stowage_assistant meta。")
                return
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            rows = data if isinstance(data, list) else data.get("rankings", [])
            chunks: List[str] = []
            for idx, row in enumerate(rows[:12], 1):
                rank = row.get("rank", idx)
                mid = row.get("monster_id", "")
                mname = self.gd.monsters[mid].name if mid in self.gd.monsters else mid
                pls = row.get("placements", [])
                items_s = ", ".join(f"{it['item_id']}({it.get('quality_cn', it['quality'][0])})" for it in pls)
                chunks.append(
                    f"#{rank:2d} [{mname}] {row.get('name', '')}\n"
                    f"    内战PVP: {row.get('meta_wins', 0)}/{row.get('meta_total', 0)} (均胜率比 {row.get('meta_avg_win_ratio', 0):.2f}) | "
                    f"PVE Boss: {row.get('pve_wins', 0)}/{row.get('pve_total', 0)} (均比 {row.get('pve_avg_win_ratio', 0):.2f}) | 预算 {row.get('budget_used', 0)}G\n"
                    f"    完整配装({len(pls)}件): {items_s}\n"
                )
            self._meta_text_cache = "\n".join(chunks)

        top = tk.Toplevel(self.root)
        self._meta_win = top
        top.title("异象竞逐 · R10 最强配装榜 (PVP + PVE)")
        top.configure(bg=BG_MAIN)
        top.attributes("-topmost", True)
        top.geometry("620x480")
        frm = tk.Frame(top, bg=BG_MAIN)
        frm.pack(fill="both", expand=True)
        sb = tk.Scrollbar(frm)
        sb.pack(side="right", fill="y")
        txt = tk.Text(
            frm,
            bg="#0d1117",
            fg=FG_TEXT,
            font=("Microsoft YaHei UI", 9),
            relief="flat",
            wrap="word",
            padx=10,
            pady=10,
            yscrollcommand=sb.set,
        )
        txt.pack(side="left", fill="both", expand=True)
        sb.config(command=txt.yview)
        txt.insert("1.0", self._meta_text_cache)
        txt.config(state="disabled")

        def _close_meta() -> None:
            self._meta_win = None
            top.destroy()

        top.protocol("WM_DELETE_WINDOW", _close_meta)

    def _on_close(self) -> None:
        self._stop_event.set()
        try:
            self.cap.stop()
        except Exception:
            pass
        self.root.destroy()

    def run(self) -> int:
        self.root.mainloop()
        return 0


def launch_gui(data_dir: str | Path = DEFAULT_DATA_DIR, monster: str = "Monster_2", round_num: int = 1) -> int:
    app = StowageAssistantGUI(data_dir=data_dir, initial_monster=monster, initial_round=round_num)
    return app.run()
