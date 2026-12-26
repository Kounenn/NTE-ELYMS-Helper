"""Standalone Windows `.exe` entry point for Old Dream Terminal (旧梦终端 · 异象竞逐助手)."""

from __future__ import annotations

import ctypes
import multiprocessing
import sys
import traceback
from pathlib import Path


def _show_error_box(title: str, text: str) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)  # MB_ICONERROR
    except Exception:
        pass


def main() -> int:
    multiprocessing.freeze_support()
    try:
        from stowage_assistant.paths import app_dir
        from stowage_assistant.web_gui import launch_web_gui

        return int(launch_web_gui())
    except Exception as exc:
        tb = traceback.format_exc()
        log_path = (
            Path(sys.executable).resolve().parent
            if getattr(sys, "frozen", False)
            else Path(__file__).resolve().parents[1]
        ) / "crash.log"
        try:
            log_path.write_text(tb, encoding="utf-8")
        except Exception:
            pass
        _show_error_box(
            "旧梦终端启动失败",
            f"启动过程中发生异常：{exc}\n\n"
            f"如提示缺少 WebView2，请确认系统已安装 Microsoft Edge WebView2 Runtime。\n"
            f"详细错误已写入：{log_path}",
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
