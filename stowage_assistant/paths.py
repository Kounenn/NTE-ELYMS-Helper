"""Runtime path resolution supporting both source workspace and PyInstaller frozen builds."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def app_dir() -> Path:
    """Writable directory beside the `.exe` (frozen) or project root (source)."""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[1]


def bundle_pkg_dir() -> Path:
    """Directory holding bundled `stowage_assistant` assets (`web_ui`, `data`, `meta_builds_r10.json`)."""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            cand = Path(meipass) / "stowage_assistant"
            if cand.exists():
                return cand
            return Path(meipass)
        return Path(sys.executable).resolve().parent / "_internal" / "stowage_assistant"
    return Path(__file__).resolve().parent


def resolve_data_dir() -> Path:
    """Locate StowageTussle 1.6.9 DataTable JSON folder (user override -> bundled -> workspace)."""
    candidates = [
        app_dir() / "data",
        bundle_pkg_dir() / "data",
        app_dir() / "NTE_Data" / "1.6.9" / "DataTable",
        Path(__file__).resolve().parents[1] / "NTE_Data" / "1.6.9" / "DataTable",
    ]
    for cand in candidates:
        if (cand / "DA_StowageTussle.json").exists():
            return cand
    return candidates[-1]


def resolve_web_ui_dir() -> Path:
    return bundle_pkg_dir() / "web_ui"


def resolve_profiles_path() -> Path:
    """Writable `ui_profiles.json` beside `.exe` when frozen, or inside package in dev mode."""
    if is_frozen():
        return app_dir() / "ui_profiles.json"
    return Path(__file__).resolve().parent / "ui_profiles.json"


def resolve_bundled_profiles_path() -> Path:
    return bundle_pkg_dir() / "ui_profiles.json"


def resolve_meta_path() -> Path:
    override = app_dir() / "meta_builds_r10.json"
    if override.exists():
        return override
    return bundle_pkg_dir() / "meta_builds_r10.json"


def resolve_signatures_path() -> Path:
    """Locate bundled compact visual item signatures (`item_signatures.json`)."""
    override = app_dir() / "item_signatures.json"
    if override.exists():
        return override
    return bundle_pkg_dir() / "item_signatures.json"


def user_state_dir() -> Path:
    """Persistent per-user runtime directory (survives EXE upgrades and release rebuilds)."""
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if base:
        d = Path(base) / "OldDreamTerminal"
    else:
        d = Path.home() / ".old_dream_terminal"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        return resolve_profiles_path().parent
    return d


def resolve_session_path() -> Path:
    """Persistent mid-match session state path under `%LOCALAPPDATA%\\OldDreamTerminal`."""
    return user_state_dir() / "session_state.json"


def legacy_session_path() -> Path:
    """Legacy pre-v3.2 session path beside `ui_profiles.json` (read-only fallback)."""
    return resolve_profiles_path().parent / "session_state.json"
