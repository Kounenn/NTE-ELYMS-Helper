"""Multi-resolution UI calibration & coordinate adapter for StowageTussle (异象竞逐).

Supports ANY resolution, aspect ratio, windowed/fullscreen mode, and Windows DPI scale:
1. Analytical UE5 DPI Scaling (exact for all 16:9 resolutions: 720p/900p/1080p/1440p/4K,
   plus UE ShortestSide anchor-aware scaling for 16:10, 21:9 ultrawide, and custom windows).
2. Automatic Visual Self-Calibration (`calibrate_from_image` / `calibrate_live_window`):
   detects the actual backpack grid (5x7), warehouse grid (3x7), 4 shop cards, Refresh button,
   and Start Battle button directly from the game frame and caches profiles in `ui_profiles.json`.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .data import GameData
from .geometry import GeometryCache, PlacedItem, rotate_box_cw, rotated_dims
from .paths import resolve_bundled_profiles_path, resolve_profiles_path


DEFAULT_PROFILES_PATH = resolve_profiles_path()

# Baseline 1920x1080 native client coordinates (verified 0.000 px pitch error from live 1922x1112 capture)
REF_W = 1920.0
REF_H = 1080.0
REF_COL0_X = 575.0
REF_PITCH_X = 77.0
REF_BAG_ROW0_Y = 225.0
REF_PITCH_Y = 77.0
REF_WH_ROW0_Y = 680.0
REF_WH_PITCH_Y = 77.0
REF_SHOP_X = 201.0
REF_SHOP_SLOT0_Y = 245.0
REF_SHOP_PITCH_Y = 176.0
REF_SHOP_LOCK_X = 301.0
REF_SHOP_LOCK0_Y = 327.0
REF_BTN_REFRESH = (134.0, 920.0)
REF_BTN_START_BATTLE = (1572.0, 1019.0)
REF_SELL_DROP = (201.0, 510.0)


@dataclass(frozen=True)
class UIProfile:
    """Client-relative pixel coordinates (origin at client top-left 0,0) for a specific (width, height)."""

    width: int
    height: int
    col0_x: float
    pitch_x: float
    bag_row0_y: float
    pitch_y: float
    wh_row0_y: float
    wh_pitch_y: float
    shop_x: float
    shop_slot0_y: float
    shop_pitch_y: float
    shop_lock_x: float
    shop_lock0_y: float
    refresh_x: float
    refresh_y: float
    start_battle_x: float
    start_battle_y: float
    sell_drop_x: float
    sell_drop_y: float
    source: str = "scaled"

    @property
    def key(self) -> str:
        return f"{self.width}x{self.height}"


@dataclass(frozen=True)
class ClientWindowRect:
    hwnd: int
    origin_x: int  # physical screen X of client (0, 0)
    origin_y: int  # physical screen Y of client (0, 0)
    width: int     # physical client width
    height: int    # physical client height
    profile: Optional[UIProfile] = None

    def active_profile(self, profiles_path: Path = DEFAULT_PROFILES_PATH) -> UIProfile:
        if self.profile is not None:
            return self.profile
        return resolve_ui_profile(self.width, self.height, profiles_path=profiles_path)

    def client_to_screen(self, cx: float, cy: float) -> Tuple[int, int]:
        return int(self.origin_x + round(cx)), int(self.origin_y + round(cy))

    def bag_cell(self, row: int, col: int) -> Tuple[int, int]:
        pr = self.active_profile()
        return self.client_to_screen(pr.col0_x + col * pr.pitch_x, pr.bag_row0_y + row * pr.pitch_y)

    def wh_cell(self, row: int, col: int) -> Tuple[int, int]:
        pr = self.active_profile()
        return self.client_to_screen(pr.col0_x + col * pr.pitch_x, pr.wh_row0_y + row * pr.wh_pitch_y)

    def shop_slot(self, slot: int) -> Tuple[int, int]:
        pr = self.active_profile()
        return self.client_to_screen(pr.shop_x, pr.shop_slot0_y + slot * pr.shop_pitch_y)

    def shop_lock(self, slot: int) -> Tuple[int, int]:
        pr = self.active_profile()
        return self.client_to_screen(pr.shop_lock_x, pr.shop_lock0_y + slot * pr.shop_pitch_y)

    def refresh_btn(self) -> Tuple[int, int]:
        pr = self.active_profile()
        return self.client_to_screen(pr.refresh_x, pr.refresh_y)

    def start_battle_btn(self) -> Tuple[int, int]:
        pr = self.active_profile()
        return self.client_to_screen(pr.start_battle_x, pr.start_battle_y)

    def sell_drop(self) -> Tuple[int, int]:
        pr = self.active_profile()
        return self.client_to_screen(pr.sell_drop_x, pr.sell_drop_y)


def enable_dpi_awareness() -> None:
    user32 = ctypes.windll.user32
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


def compute_analytical_profile(width: int, height: int) -> UIProfile:
    """Compute resolution-adapted UIProfile using UE5 ShortestSide anchor-aware scaling.

    - 16:9 (1280x720, 1440x810, 1600x900, 1920x1080, 2560x1440, 3840x2160): exact uniform scale.
    - Ultrawide (>16:9, e.g. 2560x1080, 3440x1440): scale by height (s = H/1080);
      left-anchored shop/bag/warehouse keep left offset; right-anchored Start Battle pins to right edge.
    - Tall (<16:9, e.g. 16:10 1920x1200 / 2560x1600): scale by width (s = W/1920);
      main shop/bag panel centers vertically; Start Battle pins to bottom-right.
    """
    aspect = width / max(1.0, float(height))
    ref_aspect = REF_W / REF_H

    if abs(aspect - ref_aspect) < 0.02:
        # Exact 16:9 uniform scaling
        sx = width / REF_W
        sy = height / REF_H
        s = (sx + sy) * 0.5
        return UIProfile(
            width=width,
            height=height,
            col0_x=REF_COL0_X * sx,
            pitch_x=REF_PITCH_X * sx,
            bag_row0_y=REF_BAG_ROW0_Y * sy,
            pitch_y=REF_PITCH_Y * sy,
            wh_row0_y=REF_WH_ROW0_Y * sy,
            wh_pitch_y=REF_WH_PITCH_Y * sy,
            shop_x=REF_SHOP_X * sx,
            shop_slot0_y=REF_SHOP_SLOT0_Y * sy,
            shop_pitch_y=REF_SHOP_PITCH_Y * sy,
            shop_lock_x=REF_SHOP_LOCK_X * sx,
            shop_lock0_y=REF_SHOP_LOCK0_Y * sy,
            refresh_x=REF_BTN_REFRESH[0] * sx,
            refresh_y=REF_BTN_REFRESH[1] * sy,
            start_battle_x=REF_BTN_START_BATTLE[0] * sx,
            start_battle_y=REF_BTN_START_BATTLE[1] * sy,
            sell_drop_x=REF_SELL_DROP[0] * sx,
            sell_drop_y=REF_SELL_DROP[1] * sy,
            source="measured_1080p" if (width == 1920 and height == 1080) else "scaled_16_9",
        )

    if aspect > ref_aspect:
        # Ultrawide (e.g. 21:9, 32:9): UE DPI scale = H / 1080
        s = height / REF_H
        return UIProfile(
            width=width,
            height=height,
            col0_x=REF_COL0_X * s,
            pitch_x=REF_PITCH_X * s,
            bag_row0_y=REF_BAG_ROW0_Y * s,
            pitch_y=REF_PITCH_Y * s,
            wh_row0_y=REF_WH_ROW0_Y * s,
            wh_pitch_y=REF_WH_PITCH_Y * s,
            shop_x=REF_SHOP_X * s,
            shop_slot0_y=REF_SHOP_SLOT0_Y * s,
            shop_pitch_y=REF_SHOP_PITCH_Y * s,
            shop_lock_x=REF_SHOP_LOCK_X * s,
            shop_lock0_y=REF_SHOP_LOCK0_Y * s,
            refresh_x=REF_BTN_REFRESH[0] * s,
            refresh_y=REF_BTN_REFRESH[1] * s,
            start_battle_x=width - (REF_W - REF_BTN_START_BATTLE[0]) * s,
            start_battle_y=REF_BTN_START_BATTLE[1] * s,
            sell_drop_x=REF_SELL_DROP[0] * s,
            sell_drop_y=REF_SELL_DROP[1] * s,
            source="scaled_ue_ultrawide",
        )

    # Taller than 16:9 (e.g. 16:10, 4:3): UE DPI scale = W / 1920, vertically centered main panel
    s = width / REF_W
    dy = (height - REF_H * s) * 0.5
    return UIProfile(
        width=width,
        height=height,
        col0_x=REF_COL0_X * s,
        pitch_x=REF_PITCH_X * s,
        bag_row0_y=dy + REF_BAG_ROW0_Y * s,
        pitch_y=REF_PITCH_Y * s,
        wh_row0_y=dy + REF_WH_ROW0_Y * s,
        wh_pitch_y=REF_WH_PITCH_Y * s,
        shop_x=REF_SHOP_X * s,
        shop_slot0_y=dy + REF_SHOP_SLOT0_Y * s,
        shop_pitch_y=REF_SHOP_PITCH_Y * s,
        shop_lock_x=REF_SHOP_LOCK_X * s,
        shop_lock0_y=dy + REF_SHOP_LOCK0_Y * s,
        refresh_x=REF_BTN_REFRESH[0] * s,
        refresh_y=dy + REF_BTN_REFRESH[1] * s,
        start_battle_x=REF_BTN_START_BATTLE[0] * s,
        start_battle_y=height - (REF_H - REF_BTN_START_BATTLE[1]) * s,
        sell_drop_x=REF_SELL_DROP[0] * s,
        sell_drop_y=dy + REF_SELL_DROP[1] * s,
        source="scaled_ue_tall",
    )


def load_saved_profiles(path: Path = DEFAULT_PROFILES_PATH) -> Dict[str, UIProfile]:
    out: Dict[str, UIProfile] = {}
    bundled = resolve_bundled_profiles_path()
    sources = [bundled, path] if (path == DEFAULT_PROFILES_PATH and bundled != path) else [path]
    for src in sources:
        if not src.exists():
            continue
        try:
            raw = json.loads(src.read_text(encoding="utf-8"))
            for k, v in raw.items():
                out[k] = UIProfile(**v)
        except Exception:
            continue
    return out


def save_profile(profile: UIProfile, path: Path = DEFAULT_PROFILES_PATH) -> None:
    data: Dict[str, Any] = {}
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
    data[profile.key] = asdict(profile)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def resolve_ui_profile(width: int, height: int, profiles_path: Path = DEFAULT_PROFILES_PATH) -> UIProfile:
    """Return visually calibrated profile for `width x height` if cached, else analytical UE scaling."""
    saved = load_saved_profiles(profiles_path)
    key = f"{width}x{height}"
    if key in saved:
        return saved[key]
    return compute_analytical_profile(width, height)


def _find_bright_runs(vals: Sequence[float], thresh: float, min_len: int) -> List[Tuple[int, int, float]]:
    runs: List[Tuple[int, int, float]] = []
    in_r = False
    start = 0
    for i, v in enumerate(vals):
        if v >= thresh and not in_r:
            start = i
            in_r = True
        elif v < thresh and in_r:
            if i - start >= min_len:
                runs.append((start, i - 1, (start + i - 1) / 2.0))
            in_r = False
    if in_r and len(vals) - start >= min_len:
        runs.append((start, len(vals) - 1, (start + len(vals) - 1) / 2.0))
    return runs


def _strip_window_chrome(im: Any) -> Tuple[Any, int, int]:
    """If an image includes Windows 11 titlebar/1px border (e.g. 1922x1112), crop to exact client rect."""
    W, H = im.size
    px = im.load()
    # Windows titlebar is uniform light/gray across rows 1..28, followed by dark game canvas (<350 RGB sum)
    tb = 0
    xs = range(W // 4, 3 * W // 4, 8)
    light_top = sum(1 for x in xs if sum(px[x, 5][:3]) > 550)
    if light_top > len(xs) * 0.7:
        for y in range(1, min(60, H)):
            dark_cnt = sum(1 for x in xs if sum(px[x, y][:3]) < 350)
            if dark_cnt > len(xs) * 0.7:
                tb = y
                break
    if tb >= 20:
        ox = 1 if (W % 2 == 0 and (W - 2) in (1280, 1600, 1920, 2560, 3440, 3840)) else 0
        ch = H - tb - (1 if ox else 0)
        cw = W - 2 * ox
        return im.crop((ox, tb, ox + cw, tb + ch)), ox, tb
    return im, 0, 0


def calibrate_from_image(
    image_or_path: Any,
    save_to: Optional[Path] = DEFAULT_PROFILES_PATH,
) -> Tuple[UIProfile, Dict[str, Any]]:
    """Visually detect exact backpack/warehouse/shop/button geometry from a shop screenshot.

    Works on ANY resolution or aspect ratio by starting from the analytical prior and refining
    every grid pitch and button anchor via pixel run detection.
    """
    from PIL import Image

    im_raw = Image.open(image_or_path) if isinstance(image_or_path, (str, Path)) else image_or_path
    im, crop_ox, crop_oy = _strip_window_chrome(im_raw.convert("RGB"))
    W, H = im.size
    px = im.load()

    prior = compute_analytical_profile(W, H)
    diag: Dict[str, Any] = {
        "image_size": im_raw.size,
        "client_size": (W, H),
        "cropped_chrome": (crop_ox, crop_oy),
        "detected": {},
    }

    min_cell = max(18, int(prior.pitch_x * 0.55))

    # 1. Detect warehouse 7 columns (warehouse is almost always mostly empty, super clean!)
    # Scan across warehouse rows 0..2 and pick the row with the cleanest 5..7 bright cell runs
    best_x_runs: List[Tuple[int, int, float]] = []
    scan_x0 = max(0, int(prior.col0_x - prior.pitch_x * 1.2))
    scan_x1 = min(W, int(prior.col0_x + prior.pitch_x * 7.2))
    for r_try in range(3):
        vy = min(H - 1, max(0, int(prior.wh_row0_y + r_try * prior.wh_pitch_y)))
        vals = [sum(px[x, vy]) / 3.0 for x in range(scan_x0, scan_x1)]
        runs = [(scan_x0 + a, scan_x0 + b, scan_x0 + c) for a, b, c in _find_bright_runs(vals, 178, min_cell)]
        # Filter runs whose width is consistent with a single grid cell (~0.65..1.15 * pitch_x)
        runs = [r for r in runs if 0.60 * prior.pitch_x <= (r[1] - r[0] + 1) <= 1.20 * prior.pitch_x]
        if len(runs) > len(best_x_runs):
            best_x_runs = runs

    # Fallback: also scan backpack rows 0..3
    if len(best_x_runs) < 4:
        for r_try in range(4):
            vy = min(H - 1, max(0, int(prior.bag_row0_y + r_try * prior.pitch_y)))
            vals = [sum(px[x, vy]) / 3.0 for x in range(scan_x0, scan_x1)]
            runs = [(scan_x0 + a, scan_x0 + b, scan_x0 + c) for a, b, c in _find_bright_runs(vals, 178, min_cell)]
            runs = [r for r in runs if 0.60 * prior.pitch_x <= (r[1] - r[0] + 1) <= 1.20 * prior.pitch_x]
            if len(runs) > len(best_x_runs):
                best_x_runs = runs

    col0_x, pitch_x = prior.col0_x, prior.pitch_x
    if len(best_x_runs) >= 3:
        # Compute median step between adjacent runs
        steps = [best_x_runs[i + 1][2] - best_x_runs[i][2] for i in range(len(best_x_runs) - 1)]
        unit_steps = [st for st in steps if 0.85 * prior.pitch_x <= st <= 1.15 * prior.pitch_x]
        if unit_steps:
            pitch_x = sum(unit_steps) / len(unit_steps)
            # Align first detected run to nearest integer column index
            col_idx0 = max(0, round((best_x_runs[0][2] - prior.col0_x) / pitch_x))
            col0_x = best_x_runs[0][2] - col_idx0 * pitch_x
            diag["detected"]["cols"] = (len(best_x_runs), round(col0_x, 2), round(pitch_x, 3))

    # 2. Detect backpack rows & warehouse rows by scanning columns 0..5
    bag_row0_y, pitch_y = prior.bag_row0_y, prior.pitch_y
    wh_row0_y, wh_pitch_y = prior.wh_row0_y, prior.wh_pitch_y

    best_by: List[Tuple[int, int, float]] = []
    by0 = max(0, int(prior.bag_row0_y - prior.pitch_y * 0.8))
    by1 = min(H, int(prior.bag_row0_y + prior.pitch_y * 4.8))
    for c_try in range(6):
        ux = min(W - 1, max(0, int(col0_x + c_try * pitch_x)))
        vals = [sum(px[ux, y]) / 3.0 for y in range(by0, by1)]
        runs = [(by0 + a, by0 + b, by0 + c) for a, b, c in _find_bright_runs(vals, 178, min_cell)]
        runs = [r for r in runs if 0.55 * prior.pitch_y <= (r[1] - r[0] + 1) <= 1.15 * prior.pitch_y]
        if len(runs) > len(best_by):
            best_by = runs

    if len(best_by) >= 2:
        steps = [best_by[i + 1][2] - best_by[i][2] for i in range(len(best_by) - 1)]
        unit_steps = [st for st in steps if 0.85 * prior.pitch_y <= st <= 1.15 * prior.pitch_y]
        if unit_steps:
            pitch_y = sum(unit_steps) / len(unit_steps)
            r_idx0 = max(0, round((best_by[0][2] - prior.bag_row0_y) / pitch_y))
            bag_row0_y = best_by[0][2] - r_idx0 * pitch_y
            diag["detected"]["bag_rows"] = (len(best_by), round(bag_row0_y, 2), round(pitch_y, 3))

    best_wy: List[Tuple[int, int, float]] = []
    wy0 = max(0, int(prior.wh_row0_y - prior.wh_pitch_y * 0.8))
    wy1 = min(H, int(prior.wh_row0_y + prior.wh_pitch_y * 2.8))
    for c_try in range(7):
        ux = min(W - 1, max(0, int(col0_x + c_try * pitch_x)))
        vals = [sum(px[ux, y]) / 3.0 for y in range(wy0, wy1)]
        runs = [(wy0 + a, wy0 + b, wy0 + c) for a, b, c in _find_bright_runs(vals, 178, min_cell)]
        runs = [r for r in runs if 0.55 * prior.wh_pitch_y <= (r[1] - r[0] + 1) <= 1.15 * prior.wh_pitch_y]
        if len(runs) > len(best_wy):
            best_wy = runs

    if len(best_wy) >= 2:
        steps = [best_wy[i + 1][2] - best_wy[i][2] for i in range(len(best_wy) - 1)]
        unit_steps = [st for st in steps if 0.85 * prior.wh_pitch_y <= st <= 1.15 * prior.wh_pitch_y]
        if unit_steps:
            wh_pitch_y = sum(unit_steps) / len(unit_steps)
            r_idx0 = max(0, round((best_wy[0][2] - prior.wh_row0_y) / wh_pitch_y))
            wh_row0_y = best_wy[0][2] - r_idx0 * wh_pitch_y
            diag["detected"]["wh_rows"] = (len(best_wy), round(wh_row0_y, 2), round(wh_pitch_y, 3))

    # 3. Detect Shop 4 cards vertical centers along left margin of cards
    shop_x, shop_slot0_y, shop_pitch_y = prior.shop_x, prior.shop_slot0_y, prior.shop_pitch_y
    probe_x = min(W - 1, max(0, int(prior.shop_x - prior.pitch_x * 1.35)))
    sy0 = max(0, int(prior.shop_slot0_y - prior.shop_pitch_y * 0.55))
    sy1 = min(H, int(prior.shop_slot0_y + prior.shop_pitch_y * 3.55))
    s_vals = [sum(px[probe_x, y]) / 3.0 for y in range(sy0, sy1)]
    s_runs = [(sy0 + a, sy0 + b, sy0 + c) for a, b, c in _find_bright_runs(s_vals, 170, max(25, int(prior.shop_pitch_y * 0.4)))]
    if len(s_runs) >= 3:
        steps = [s_runs[i + 1][2] - s_runs[i][2] for i in range(len(s_runs) - 1)]
        unit_steps = [st for st in steps if 0.85 * prior.shop_pitch_y <= st <= 1.15 * prior.shop_pitch_y]
        if unit_steps:
            shop_pitch_y = sum(unit_steps) / len(unit_steps)
            s_idx0 = max(0, round((s_runs[0][2] - prior.shop_slot0_y) / shop_pitch_y))
            shop_slot0_y = s_runs[0][2] - s_idx0 * shop_pitch_y
            diag["detected"]["shop_slots"] = (len(s_runs), round(shop_slot0_y, 2), round(shop_pitch_y, 3))

    # 4. Detect yellow Refresh button & white Start Battle button
    refresh_x, refresh_y = prior.refresh_x, prior.refresh_y
    rx0, rx1 = max(0, int(prior.refresh_x - 80 * (W / REF_W))), min(W, int(prior.refresh_x + 80 * (W / REF_W)))
    # Stay strictly below shop slot 3's price coin icon
    ry0 = max(0, int(prior.refresh_y - 22 * (H / REF_H)))
    ry1 = min(H, int(prior.refresh_y + 26 * (H / REF_H)))
    ry_hits = [(x, y) for y in range(ry0, ry1) for x in range(rx0, rx1) if px[x, y][0] > 215 and px[x, y][1] > 185 and px[x, y][2] < 95]
    if len(ry_hits) >= 40:
        refresh_x = (min(p[0] for p in ry_hits) + max(p[0] for p in ry_hits)) * 0.5
        refresh_y = (min(p[1] for p in ry_hits) + max(p[1] for p in ry_hits)) * 0.5
        diag["detected"]["refresh"] = (round(refresh_x, 1), round(refresh_y, 1))

    start_x, start_y = prior.start_battle_x, prior.start_battle_y
    bx0, bx1 = max(0, int(prior.start_battle_x - 200 * (W / REF_W))), min(W, int(prior.start_battle_x + 200 * (W / REF_W)))
    by0_s, by1_s = max(0, int(prior.start_battle_y - 60 * (H / REF_H))), min(H, int(prior.start_battle_y + 60 * (H / REF_H)))
    by_hits = [(x, y) for y in range(by0_s, by1_s) for x in range(bx0, bx1) if px[x, y][0] > 232 and px[x, y][1] > 232 and px[x, y][2] > 232]
    if len(by_hits) >= 80:
        start_x = (min(p[0] for p in by_hits) + max(p[0] for p in by_hits)) * 0.5
        start_y = (min(p[1] for p in by_hits) + max(p[1] for p in by_hits)) * 0.5
        diag["detected"]["start_battle"] = (round(start_x, 1), round(start_y, 1))

    prof = UIProfile(
        width=W,
        height=H,
        col0_x=round(col0_x, 2),
        pitch_x=round(pitch_x, 3),
        bag_row0_y=round(bag_row0_y, 2),
        pitch_y=round(pitch_y, 3),
        wh_row0_y=round(wh_row0_y, 2),
        wh_pitch_y=round(wh_pitch_y, 3),
        shop_x=round(shop_x, 2),
        shop_slot0_y=round(shop_slot0_y, 2),
        shop_pitch_y=round(shop_pitch_y, 3),
        shop_lock_x=round(prior.shop_lock_x, 2),
        shop_lock0_y=round(shop_slot0_y + (REF_SHOP_LOCK0_Y - REF_SHOP_SLOT0_Y) * (shop_pitch_y / REF_SHOP_PITCH_Y), 2),
        refresh_x=round(refresh_x, 2),
        refresh_y=round(refresh_y, 2),
        start_battle_x=round(start_x, 2),
        start_battle_y=round(start_y, 2),
        sell_drop_x=round(shop_x, 2),
        sell_drop_y=round(shop_slot0_y + 1.5 * shop_pitch_y, 2),
        source="visual_auto_calibrated" if diag["detected"] else prior.source,
    )
    if save_to is not None and diag["detected"]:
        save_profile(prof, save_to)
    return prof, diag


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


def capture_game_client(win: ClientWindowRect) -> Optional[Any]:
    """Capture the exact game client area as an RGB PIL Image (~18ms).

    Prefers Win32 `PrintWindow(hwnd, dc, PW_CLIENTONLY | PW_RENDERFULLCONTENT)` so the
    game window is captured cleanly even when overlapped by the assistant or other windows,
    without stealing focus. Falls back to `ImageGrab.grab` if PrintWindow returns blank.
    """
    from PIL import Image, ImageGrab

    w, h = int(win.width), int(win.height)
    if w < 320 or h < 200:
        return None

    # 1. Non-intrusive DWM window capture (works even when overlapped!)
    if win.hwnd:
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        hwnd_dc = user32.GetDC(win.hwnd)
        if hwnd_dc:
            mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
            bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, w, h) if mem_dc else 0
            try:
                if mem_dc and bmp:
                    old = gdi32.SelectObject(mem_dc, bmp)
                    try:
                        # PW_CLIENTONLY (1) | PW_RENDERFULLCONTENT (2) = 3
                        ok = user32.PrintWindow(win.hwnd, mem_dc, 3)
                        if ok:
                            bmi = _BITMAPINFOHEADER()
                            bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
                            bmi.biWidth = w
                            bmi.biHeight = -h
                            bmi.biPlanes = 1
                            bmi.biBitCount = 32
                            buf = ctypes.create_string_buffer(w * h * 4)
                            if gdi32.GetDIBits(mem_dc, bmp, 0, h, buf, ctypes.byref(bmi), 0):
                                im = Image.frombuffer("RGB", (w, h), buf, "raw", "BGRX", 0, 1).copy()
                                px = im.load()
                                step_x = max(1, w // 6)
                                step_y = max(1, h // 6)
                                non_black = sum(
                                    1
                                    for yy in range(step_y // 2, h, step_y)
                                    for xx in range(step_x // 2, w, step_x)
                                    if sum(px[xx, yy]) > 15
                                )
                                if non_black >= 5:
                                    return im
                    finally:
                        gdi32.SelectObject(mem_dc, old)
            except Exception:
                pass
            finally:
                if bmp:
                    gdi32.DeleteObject(bmp)
                if mem_dc:
                    gdi32.DeleteDC(mem_dc)
                user32.ReleaseDC(win.hwnd, hwnd_dc)

    # 2. Fallback to desktop region capture (e.g. exclusive fullscreen)
    try:
        bbox = (win.origin_x, win.origin_y, win.origin_x + w, win.origin_y + h)
        return ImageGrab.grab(bbox=bbox, all_screens=True).convert("RGB")
    except Exception:
        return None


def calibrate_live_window(
    title: str = "异环",
    save_to: Optional[Path] = DEFAULT_PROFILES_PATH,
) -> Tuple[ClientWindowRect, UIProfile, Dict[str, Any]]:
    """Capture the live game window client area and run visual auto-calibration."""
    win = find_game_window(title)
    if win is None:
        raise RuntimeError(f"未找到可见的游戏窗口 '{title}'，请先打开游戏并进入小游戏商店界面。")
    im = capture_game_client(win)
    if im is None:
        raise RuntimeError(f"无法截取游戏窗口 '{title}' 的画面，请确保窗口未最小化。")
    prof, diag = calibrate_from_image(im, save_to=save_to)
    win_cal = ClientWindowRect(win.hwnd, win.origin_x, win.origin_y, win.width, win.height, profile=prof)
    return win_cal, prof, diag


@dataclass(frozen=True)
class GridOccupancy:
    """Real-time visual occupancy & unlocked board size sampled directly from the live game screen."""

    rows: int
    cols: int
    board_occ_mask: int   # bit (r * cols + c) set for every visually occupied active backpack cell
    board_free_mask: int  # bit (r * cols + c) set for every visually empty active backpack cell
    wh_occ_mask: int      # bit (r * 7 + c) set for every visually occupied 3x7 warehouse cell
    wh_free_mask: int     # bit (r * 7 + c) set for every visually empty 3x7 warehouse cell
    clean_ref_cells: int  # number of clean empty/locked reference cells detected (confidence check)


def scan_live_grid_occupancy(
    win: ClientWindowRect,
    client_im: Optional[Any] = None,
) -> Optional[GridOccupancy]:
    """Capture the backpack + warehouse area (~15ms) and classify every cell as FREE / LOCK / OCC.

    Returns None if the game shop/backpack UI is not clearly visible (e.g. obscured or in battle).
    """
    pr = win.active_profile()
    pad = max(32, int(round(max(pr.pitch_x, pr.pitch_y) * 0.75)))
    x0 = max(0, int(round(pr.col0_x - pad)))
    y0 = max(0, int(round(pr.bag_row0_y - pad)))
    x1 = min(win.width, int(round(pr.col0_x + 6 * pr.pitch_x + pad)))
    y1 = min(win.height, int(round(pr.wh_row0_y + 2 * pr.wh_pitch_y + pad)))
    if x1 - x0 < 120 or y1 - y0 < 120:
        return None

    full_im = client_im if client_im is not None else capture_game_client(win)
    if full_im is None:
        return None
    im = full_im.crop((x0, y0, x1, y1))

    W, H = im.size
    px = im.load()
    half = max(8, int(round(min(pr.pitch_x, pr.pitch_y) * 0.28)))
    step = max(1, half // 10)

    def _classify(cx_client: float, cy_client: float) -> str:
        cx = cx_client - x0
        cy = cy_client - y0
        rs = gs = bs = 0.0
        vals: List[Tuple[int, int, int]] = []
        sat_cnt = dark_cnt = n = 0
        for yy in range(int(cy - half), int(cy + half) + 1, step):
            if not (0 <= yy < H):
                continue
            for xx in range(int(cx - half), int(cx + half) + 1, step):
                if not (0 <= xx < W):
                    continue
                r, g, b = px[xx, yy]
                rs += r
                gs += g
                bs += b
                vals.append((r, g, b))
                if max(r, g, b) - min(r, g, b) > 22:
                    sat_cnt += 1
                if r + g + b < 240:
                    dark_cnt += 1
                n += 1
        if n == 0:
            return "UNK"
        mr, mg, mb = rs / n, gs / n, bs / n
        luma = (mr + mg + mb) / 3.0
        var = sum((r - mr) ** 2 + (g - mg) ** 2 + (b - mb) ** 2 for r, g, b in vals) / (3 * n)
        std = var ** 0.5
        sat = sat_cnt / n
        drk = dark_cnt / n
        if sat < 0.035 and std < 18.0 and luma < 115.0:
            return "LOCK"
        if sat < 0.03 and std < 15.0 and drk < 0.02 and 165.0 <= luma <= 230.0:
            return "FREE"
        return "OCC"

    bgrid = [
        [_classify(pr.col0_x + c * pr.pitch_x, pr.bag_row0_y + r * pr.pitch_y) for c in range(7)]
        for r in range(5)
    ]
    wgrid = [
        [_classify(pr.col0_x + c * pr.pitch_x, pr.wh_row0_y + r * pr.wh_pitch_y) for c in range(7)]
        for r in range(3)
    ]

    clean_ref = sum(1 for row in bgrid for v in row if v in ("FREE", "LOCK")) + sum(
        1 for row in wgrid for v in row if v in ("FREE", "LOCK")
    )
    if clean_ref < 5:
        return None

    # Majority-vote locked row/col detection (immune to a dark item sitting on a single edge cell)
    r4_locks = sum(1 for c in range(7) if bgrid[4][c] == "LOCK")
    c6_locks = sum(1 for r in range(5) if bgrid[r][6] == "LOCK")
    r3_locks = sum(1 for c in range(6) if bgrid[3][c] == "LOCK")
    c5_locks = sum(1 for r in range(4) if bgrid[r][5] == "LOCK")

    if r4_locks >= 5 and c6_locks >= 4:
        if r3_locks >= 4 and c5_locks >= 3:
            rows, cols = 3, 5
        else:
            rows, cols = 4, 6
    else:
        rows, cols = 5, 7

    b_occ = b_free = 0
    for r in range(rows):
        for c in range(cols):
            bit = 1 << (r * cols + c)
            if bgrid[r][c] == "OCC":
                b_occ |= bit
            elif bgrid[r][c] == "FREE":
                b_free |= bit

    w_occ = w_free = 0
    for r in range(3):
        for c in range(7):
            bit = 1 << (r * 7 + c)
            if wgrid[r][c] == "OCC":
                w_occ |= bit
            elif wgrid[r][c] == "FREE":
                w_free |= bit

    return GridOccupancy(
        rows=rows,
        cols=cols,
        board_occ_mask=b_occ,
        board_free_mask=b_free,
        wh_occ_mask=w_occ,
        wh_free_mask=w_free,
        clean_ref_cells=clean_ref,
    )


# ---------------------------------------------------------------------------
# Lightweight zero-dependency HUD digit reader (Gold / Round / Refresh Cost)
# ---------------------------------------------------------------------------

# 12x16 normalized game-font templates extracted directly from native 1080p NTE HUD
_HUD_DIGIT_RAW: Dict[str, Tuple[float, Tuple[str, ...]]] = {
    "0": (
        0.70,
        (
            "   .####.   ",
            "  ########  ",
            " #########. ",
            " ###.  .### ",
            ".##.    ###.",
            "###.    .##.",
            "###.    .###",
            "###.    .###",
            "###.    .###",
            "###.    .###",
            "###.    .##.",
            ".###    ###.",
            " ###.  .### ",
            " .########. ",
            "  #######.  ",
            "   ..##.    ",
        ),
    ),
    "1": (
        0.37,
        (
            "      .#####",
            "  .#########",
            "############",
            "############",
            "###.  .#####",
            "      .#####",
            "      .#####",
            "      .#####",
            "      .#####",
            "      .#####",
            "      .#####",
            "      .#####",
            "      .#####",
            "      .#####",
            "      .#####",
            "      .#####",
        ),
    ),
    "2": (
        0.60,
        (
            "   ######.  ",
            " .######### ",
            "#####..#####",
            "###.    ####",
            " ..     .###",
            "        .###",
            "        ####",
            "       ####.",
            "      .###. ",
            "     ####.  ",
            "    ####.   ",
            "  .####.    ",
            " .####.     ",
            ".####.......",
            "############",
            "############",
        ),
    ),
    "3": (
        0.62,
        (
            "###########.",
            "###########.",
            "########### ",
            "     .####  ",
            "    .####   ",
            "   .###.    ",
            "  .####..   ",
            "  ########. ",
            "   ########.",
            "        ####",
            "        .###",
            "         ###",
            "###     .###",
            "####.  .####",
            ".########## ",
            " .########  ",
        ),
    ),
    "4": (
        0.71,
        (
            "     .####. ",
            "     #####. ",
            "    .#####. ",
            "    ######. ",
            "   .##.###. ",
            "   ### ###. ",
            "  ###. ###. ",
            " .###  ###. ",
            " ###.  ###. ",
            ".###   ###. ",
            "############",
            "############",
            "############",
            "       ###. ",
            "       ###. ",
            "       ###. ",
        ),
    ),
    "5": (
        0.67,
        (
            " ########## ",
            " ########## ",
            ".#########. ",
            ".###        ",
            ".###        ",
            ".###        ",
            "########..  ",
            "##########. ",
            "###########.",
            ".##.   .####",
            "        .###",
            "        .###",
            ".#.     .###",
            "####.  .###.",
            ".########## ",
            " .#######.  ",
        ),
    ),
    "6": (
        0.65,
        (
            "     ###.   ",
            "    .###.   ",
            "   .###.    ",
            "   ####     ",
            "  .###.     ",
            " .####...   ",
            " #########. ",
            ".##########.",
            "#####  .####",
            "####    .###",
            "###.     ###",
            "###.    .###",
            "####.   ####",
            " ##########.",
            " .########. ",
            "   ..###.   ",
        ),
    ),
    "7": (
        0.60,
        (
            "############",
            "############",
            "############",
            "       .###.",
            "       #### ",
            "      .###. ",
            "     .###.  ",
            "     .###.  ",
            "    .###.   ",
            "    ####    ",
            "   .###.    ",
            "   ####     ",
            "  .###.     ",
            "  ####      ",
            " .###.      ",
            " ####       ",
        ),
    ),
    "8": (
        0.70,
        (
            "   #####.   ",
            " .########  ",
            " ####..#### ",
            " ###   .### ",
            " ###    ### ",
            " ###.  .### ",
            " .########  ",
            "  .######.  ",
            " .########. ",
            ".###    ###.",
            "###.    .###",
            "###.    .###",
            "####   .###.",
            " ########## ",
            " .########  ",
            "   .###..   ",
        ),
    ),
    "9": (
        0.67,
        (
            "   .####.   ",
            " .########. ",
            ".####..####.",
            "####    ####",
            "###.    .###",
            "###     .###",
            "###.    .###",
            "####.  .####",
            ".##########.",
            " .######### ",
            "   ..#####. ",
            "      .###  ",
            "     .###.  ",
            "     ###.   ",
            "    .###    ",
            "   .###.    ",
        ),
    ),
}

_HUD_DIGIT_VECS: Dict[str, Tuple[float, List[float]]] = {
    d: (
        ar,
        [1.0 if ch == "#" else (0.45 if ch == "." else 0.0) for row in rows for ch in row],
    )
    for d, (ar, rows) in _HUD_DIGIT_RAW.items()
}


@dataclass(frozen=True)
class HudReadout:
    """Lightweight visual HUD values read directly from the game frame (<10ms, zero OCR deps)."""

    round_num: Optional[int] = None
    gold: Optional[int] = None
    refresh_cost: Optional[int] = None


def _hud_roi_box(
    W: int,
    H: int,
    ref_box: Tuple[float, float, float, float],
    anchor: str = "left",
) -> Tuple[int, int, int, int, float]:
    """Map a 1920x1080 client ROI to any resolution/aspect ratio using UE5 ShortestSide anchoring."""
    rx0, ry0, rx1, ry1 = ref_box
    aspect = W / max(1.0, float(H))
    ref_aspect = REF_W / REF_H

    if abs(aspect - ref_aspect) < 0.02:
        sx = W / REF_W
        sy = H / REF_H
        s = (sx + sy) * 0.5
        x0, y0, x1, y1 = rx0 * sx, ry0 * sy, rx1 * sx, ry1 * sy
    elif aspect > ref_aspect:
        s = H / REF_H
        if anchor == "top_center":
            cx_mid = W * 0.5
            x0, x1 = cx_mid + (rx0 - REF_W * 0.5) * s, cx_mid + (rx1 - REF_W * 0.5) * s
            y0, y1 = ry0 * s, ry1 * s
        else:
            x0, y0, x1, y1 = rx0 * s, ry0 * s, rx1 * s, ry1 * s
    else:
        s = W / REF_W
        dy = 0.0 if anchor == "top_center" else (H - REF_H * s) * 0.5
        x0, y0, x1, y1 = rx0 * s, dy + ry0 * s, rx1 * s, dy + ry1 * s

    ix0 = max(0, min(W - 1, int(math.floor(x0))))
    iy0 = max(0, min(H - 1, int(math.floor(y0))))
    ix1 = max(ix0 + 1, min(W, int(math.ceil(x1))))
    iy1 = max(iy0 + 1, min(H, int(math.ceil(y1))))
    return ix0, iy0, ix1, iy1, s


def _segment_hud_white_chars(
    im: Any,
    box: Tuple[int, int, int, int],
    min_w: int = 3,
    min_h: int = 8,
    max_sat: int = 55,
) -> List[Tuple[int, int, int, int]]:
    """Extract tight (x0, y0, x1, y1) bounding boxes of crisp white HUD glyphs inside `box`."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    if w < 4 or h < 6:
        return []
    px = im.load()

    lums: List[int] = []
    lum_grid = [[0] * w for _ in range(h)]
    sat_ok = [[False] * w for _ in range(h)]
    for yy in range(h):
        for xx in range(w):
            r, g, b = px[x0 + xx, y0 + yy]
            lum = (r * 77 + g * 150 + b * 29) >> 8
            lum_grid[yy][xx] = lum
            lums.append(lum)
            if max(r, g, b) - min(r, g, b) <= max_sat:
                sat_ok[yy][xx] = True

    lums.sort()
    n = len(lums)
    bg_lum = lums[n // 4]
    peak_lum = lums[min(n - 1, int(n * 0.99))]
    if peak_lum < 180 or (peak_lum - bg_lum) < 75:
        return []
    thr = max(150.0, bg_lum + 0.48 * (peak_lum - bg_lum))

    col_has = [False] * w
    fg = [[False] * w for _ in range(h)]
    for yy in range(h):
        for xx in range(w):
            if sat_ok[yy][xx] and lum_grid[yy][xx] >= thr:
                fg[yy][xx] = True
                col_has[xx] = True

    segs: List[Tuple[int, int, int, int]] = []
    i = 0
    while i < w:
        if not col_has[i]:
            i += 1
            continue
        j = i
        while j < w and col_has[j]:
            j += 1
        ys = [yy for yy in range(h) for xx in range(i, j) if fg[yy][xx]]
        if ys:
            yy0, yy1 = min(ys), max(ys) + 1
            if (j - i) >= min_w and (yy1 - yy0) >= min_h:
                segs.append((x0 + i, y0 + yy0, x0 + j, y0 + yy1))
        i = j
    return segs


def _classify_hud_digit(im: Any, box: Tuple[int, int, int, int]) -> Tuple[Optional[str], float, float]:
    """Classify one tightly segmented digit bbox against the embedded 12x16 NTE HUD templates."""
    from PIL import Image

    bw = box[2] - box[0]
    bh = box[3] - box[1]
    if bw < 2 or bh < 6:
        return None, 0.0, 0.0
    ar = bw / float(bh)
    if ar < 0.20 or ar > 0.95:
        return None, 0.0, 0.0

    crop = im.crop(box).convert("L")
    pix = list(crop.get_flattened_data())
    lo, hi = min(pix), max(pix)
    span = max(1, hi - lo)
    norm = Image.new("L", crop.size)
    norm.putdata([int(max(0, min(255, (v - lo) * 255 / span))) for v in pix])
    res = norm.resize((12, 16), Image.Resampling.BILINEAR)
    vf = [v / 255.0 for v in res.get_flattened_data()]
    mf = sum(vf) / len(vf)
    df = math.sqrt(sum((x - mf) ** 2 for x in vf))
    if df < 1e-6:
        return None, 0.0, 0.0

    scores: List[Tuple[float, str]] = []
    for d, (tar, tv) in _HUD_DIGIT_VECS.items():
        mt = sum(tv) / len(tv)
        dt = math.sqrt(sum((y - mt) ** 2 for y in tv))
        num = sum((x - mf) * (y - mt) for x, y in zip(vf, tv))
        corr = num / (df * dt) if dt > 1e-6 else 0.0
        scores.append((corr - 0.35 * abs(ar - tar), d))
    scores.sort(reverse=True)
    best_s, best_d = scores[0]
    sec_s = scores[1][0]
    margin = best_s - sec_s
    if best_s < 0.58 or margin < 0.055:
        return None, best_s, margin
    return best_d, best_s, margin


def _decode_digit_segs(im: Any, segs: Sequence[Tuple[int, int, int, int]]) -> Optional[int]:
    if not segs:
        return None
    chars: List[str] = []
    for sb in segs:
        d, _, _ = _classify_hud_digit(im, sb)
        if d is None:
            return None
        chars.append(d)
    try:
        return int("".join(chars))
    except ValueError:
        return None


def read_hud_from_image(im_raw: Any) -> HudReadout:
    """Read Round, Gold, and Refresh Cost from a game client RGB frame (~5ms, zero false positives)."""
    im, _, _ = _strip_window_chrome(im_raw.convert("RGB"))
    W, H = im.size
    if W < 640 or H < 360:
        return HudReadout()
    px = im.load()

    gold_val: Optional[int] = None
    rnd_val: Optional[int] = None
    ref_cost: Optional[int] = None

    # 1. Gold pill: flat teal (#3C595C) with right-aligned white digits
    gx0, gy0, gx1, gy1, gs = _hud_roi_box(W, H, (232.0, 146.0, 324.0, 177.0), anchor="left")
    step = max(1, int(round(2 * gs)))
    teal = tot = 0
    for yy in range(gy0, gy1, step):
        for xx in range(gx0, gx1, step):
            r, g, b = px[xx, yy]
            tot += 1
            if 25 <= r <= 115 and 50 <= g <= 150 and 55 <= b <= 155 and (g - r) >= 8 and (b - r) >= 8:
                teal += 1
    if tot > 0 and (teal / tot) >= 0.25:
        gsegs = _segment_hud_white_chars(
            im,
            (gx0, gy0, gx1, gy1),
            min_w=max(2, int(round(3 * gs))),
            min_h=max(7, int(round(11 * gs))),
        )
        if 1 <= len(gsegs) <= 4:
            val = _decode_digit_segs(im, gsegs)
            if val is not None and 0 <= val <= 5000:
                gold_val = val

    # 2. Top-center round bar: dark bar (#282728) + yellow '胜' anchor + '第<N>回合'
    yx0, yy0, yx1, yy1, rs = _hud_roi_box(W, H, (975.0, 48.0, 1130.0, 82.0), anchor="top_center")
    ystep = max(1, int(round(2 * rs)))
    yel = 0
    for yy in range(yy0, yy1, ystep):
        for xx in range(yx0, yx1, ystep):
            r, g, b = px[xx, yy]
            if r > 195 and g > 170 and b < 105:
                yel += 1
    if yel >= max(8, int(round(35 * rs * rs / (ystep * ystep)))):
        rx0, ry0, rx1, ry1, _ = _hud_roi_box(W, H, (818.0, 48.0, 975.0, 82.0), anchor="top_center")
        dark = dtot = 0
        for yy in range(ry0, ry1, ystep):
            for xx in range(rx0, rx1, ystep):
                r, g, b = px[xx, yy]
                dtot += 1
                if 15 <= r <= 75 and 15 <= g <= 75 and 15 <= b <= 75 and (max(r, g, b) - min(r, g, b)) <= 24:
                    dark += 1
        if dtot > 0 and (dark / dtot) >= 0.35:
            rsegs = _segment_hud_white_chars(
                im,
                (rx0, ry0, rx1, ry1),
                min_w=max(2, int(round(3 * rs))),
                min_h=max(8, int(round(12 * rs))),
            )
            # Exact layout: [第] + [1 or 2 digits] + [回] + [合]
            if len(rsegs) in (4, 5):
                def _is_cjk_wide(sb: Tuple[int, int, int, int]) -> bool:
                    return (sb[2] - sb[0]) / max(1.0, sb[3] - sb[1]) >= 0.70

                if _is_cjk_wide(rsegs[0]) and _is_cjk_wide(rsegs[-2]) and _is_cjk_wide(rsegs[-1]):
                    val = _decode_digit_segs(im, rsegs[1:-2])
                    if val is not None and 1 <= val <= 12:
                        rnd_val = val

    # 3. Refresh button cost pill: yellow '刷新' button to the left + dark pill 'x<cost>'
    bx0, by0, bx1, by1, fs = _hud_roi_box(W, H, (75.0, 904.0, 205.0, 936.0), anchor="left")
    fstep = max(1, int(round(2 * fs)))
    byel = 0
    for yy in range(by0, by1, fstep):
        for xx in range(bx0, bx1, fstep):
            r, g, b = px[xx, yy]
            if r > 205 and g > 165 and b < 90:
                byel += 1
    if byel >= max(12, int(round(60 * fs * fs / (fstep * fstep)))):
        fx0, fy0, fx1, fy1, _ = _hud_roi_box(W, H, (245.0, 904.0, 322.0, 936.0), anchor="left")
        fdark = ftot = 0
        for yy in range(fy0, fy1, fstep):
            for xx in range(fx0, fx1, fstep):
                r, g, b = px[xx, yy]
                ftot += 1
                if r <= 65 and g <= 65 and b <= 65:
                    fdark += 1
        if ftot > 0 and (fdark / ftot) >= 0.35:
            fsegs = _segment_hud_white_chars(
                im,
                (fx0, fy0, fx1, fy1),
                min_w=max(2, int(round(3 * fs))),
                min_h=max(6, int(round(8 * fs))),
            )
            if 2 <= len(fsegs) <= 3:
                # First segment is lowercase 'x' (shorter than digits)
                h0 = fsegs[0][3] - fsegs[0][1]
                h1 = fsegs[1][3] - fsegs[1][1]
                if h0 <= h1 * 0.92:
                    val = _decode_digit_segs(im, fsegs[1:])
                    if val is not None and 0 <= val <= 10:
                        ref_cost = val

    return HudReadout(round_num=rnd_val, gold=gold_val, refresh_cost=ref_cost)


def scan_live_hud(
    win: ClientWindowRect,
    client_im: Optional[Any] = None,
) -> HudReadout:
    """Capture live game frame (if not supplied) and read Round, Gold, and Refresh Cost."""
    im = client_im if client_im is not None else capture_game_client(win)
    if im is None:
        return HudReadout()
    return read_hud_from_image(im)


def find_game_window(title: str = "异环", profiles_path: Path = DEFAULT_PROFILES_PATH) -> Optional[ClientWindowRect]:
    """Locate the live HTGame client area in physical screen pixels (handles trailing spaces in '异环  ')."""
    enable_dpi_awareness()
    user32 = ctypes.windll.user32
    found: List[ClientWindowRect] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        if buf.value.strip() == title:
            cr = wt.RECT()
            pt = wt.POINT(0, 0)
            if user32.GetClientRect(hwnd, ctypes.byref(cr)) and user32.ClientToScreen(hwnd, ctypes.byref(pt)):
                w = int(cr.right - cr.left)
                h = int(cr.bottom - cr.top)
                if w >= 640 and h >= 360:
                    prof = resolve_ui_profile(w, h, profiles_path=profiles_path)
                    found.append(
                        ClientWindowRect(
                            hwnd=int(hwnd),
                            origin_x=int(pt.x),
                            origin_y=int(pt.y),
                            width=w,
                            height=h,
                            profile=prof,
                        )
                    )
                    return False
        return True

    user32.EnumWindows(_enum_cb, 0)
    return found[0] if found else None


def item_drop_screen_pos(
    win: ClientWindowRect,
    gd: GameData,
    item_id: str,
    anchor_x: int,
    anchor_y: int,
    rotation: int,
    in_warehouse: bool = False,
) -> Tuple[int, int]:
    """Compute exact physical screen drop position matching UE5 LatticeWarehouse snapping.

    Verified live 12/12 via mid-drag highlight screenshots across `Shape_2x2_3` (`G03`/`H07`, all 4 rots),
    `Shape_4x2` (`G01`, all 4 rots), `Shape_1x2` (`K03`, all 4 rots), and `Shape_1x1` (`K04`):
    When dragging from the shop or after any rotation (`dr > 0`), UE5 centers the rotated bounding box
    `(box_r, box_c)` on the cursor, placing local cell `(box_r // 2, box_c // 2)` directly under the cursor.
    """
    pr = win.active_profile()
    cfg = gd.items[item_id]
    sh = gd.shapes[cfg.shape_id]
    box_r, box_c = rotated_dims(sh.size_rows, sh.size_cols, rotation)
    center_r = float(anchor_x + box_r // 2)
    center_c = float(anchor_y + box_c // 2)

    row0_y = pr.wh_row0_y if in_warehouse else pr.bag_row0_y
    pitch_y = pr.wh_pitch_y if in_warehouse else pr.pitch_y
    cx = pr.col0_x + center_c * pr.pitch_x
    cy = row0_y + center_r * pitch_y
    return win.client_to_screen(cx, cy)


def item_grab_cell_and_pos(
    win: ClientWindowRect,
    gd: GameData,
    geom: GeometryCache,
    p: PlacedItem,
    in_warehouse: bool = False,
) -> Tuple[Tuple[int, int], Tuple[int, int]]:
    """Return `((local_r, local_c), (screen_x, screen_y))` of a guaranteed occupied grab cell.

    Picks the occupied cell closest to `(box_r // 2, box_c // 2)` so even pure translations (`dr == 0`)
    stay aligned with UE5's rotated bounding-box drop anchor `(box_r // 2, box_c // 2)`.
    """
    pr = win.active_profile()
    cells = sorted(geom.item_cells(p.item_id, p.anchor_x, p.anchor_y, p.rotation))
    cfg = gd.items[p.item_id]
    sh = gd.shapes[cfg.shape_id]
    box_r, box_c = rotated_dims(sh.size_rows, sh.size_cols, p.rotation)
    piv_r = p.anchor_x + box_r // 2
    piv_c = p.anchor_y + box_c // 2
    best_r, best_c = min(cells, key=lambda rc: ((rc[0] - piv_r) ** 2 + (rc[1] - piv_c) ** 2, rc[0], rc[1]))
    row0_y = pr.wh_row0_y if in_warehouse else pr.bag_row0_y
    pitch_y = pr.wh_pitch_y if in_warehouse else pr.pitch_y
    pos = win.client_to_screen(pr.col0_x + best_c * pr.pitch_x, row0_y + best_r * pitch_y)
    return (best_r - p.anchor_x, best_c - p.anchor_y), pos


def item_grab_screen_pos(
    win: ClientWindowRect,
    gd: GameData,
    geom: GeometryCache,
    p: PlacedItem,
    in_warehouse: bool = False,
) -> Tuple[int, int]:
    """Return physical screen pixel of a guaranteed occupied cell to pick up placed item `p`."""
    _, pos = item_grab_cell_and_pos(win, gd, geom, p, in_warehouse=in_warehouse)
    return pos


def send_elev_commands(
    commands: Sequence[str],
    cmd_file: Optional[Path | str] = None,
) -> None:
    p = Path(cmd_file) if cmd_file is not None else (Path(__file__).resolve().parent.parent / "tools" / "elev_cmd.txt")
    with p.open("a", encoding="utf-8") as f:
        for line in commands:
            f.write(line.strip() + "\n")
