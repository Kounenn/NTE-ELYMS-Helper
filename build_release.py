"""Build standalone Windows `.exe` and shareable ZIP release for Old Dream Terminal (旧梦终端 · 异象竞逐助手)."""

from __future__ import annotations

import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PKG = ROOT / "stowage_assistant"
DT_DIR = (ROOT / "data") if (ROOT / "data" / "DA_StowageTussle.json").exists() else (ROOT / "NTE_Data" / "1.6.9" / "DataTable")
ICON_PATH = PKG / "web_ui" / "assets" / "elyms_icon.ico"

APP_NAME = "旧梦终端_异象竞逐助手"
VERSION = "v3.2"
DIST_ROOT = ROOT / "release"
BUILD_ROOT = ROOT / "build_pyi"

REQUIRED_DATATABLES = [
    "DA_StowageTussle.json",
    "ST_StowageTussle.json",
    "DT_StowageTussleItemShapeConfig.json",
    "DT_StowageTussleItemConfig.json",
    "DT_StowageTussleBuff.json",
    "DT_StowageTussleMonster.json",
    "DT_StowageTussleWarehouseSetting.json",
    "DT_StowageTussleItemRandomPool.json",
    "StowageTussleItemHasteCurve.json",
]

FRIEND_README = """================================================================
  旧梦终端 ·《异环》异象竞逐（StowageTussle）外部配装代操助手 v3.2
================================================================

【v3.2 视觉识图读盘 + 持久会话升级】
- 免抓包全盘视觉识别（👁 识图读盘）：纯本地像素特征匹配 69 件道具图标与品质发光边框，中途打开助手、升级覆盖目录或断线重连后可自动/一键秒读完整 5×7 背包与 3×7 仓库（含精确坐标、旋转方向与品质），不受金色连线遮挡干扰。
- 跨版本持久会话保存：对局进度改存至系统用户目录（%LOCALAPPDATA%\\OldDreamTerminal），更新或重装软件不再清空正在进行的对局盘面，断线/切屏重连后自动恢复。
- 仓库手动拖拽防串位保护：手动将道具拖入下方 3×7 仓库时，通过毫秒级画面位置校验准确区分背包与仓库，不再覆盖同坐标背包格子。
- 后期高占格防乱搬兜底：盘面占格 >= 50%/72% 自动开启原地保位与移动次数上限（<= 2~3 件），遇移动遮挡自动降级为「原地仅买合（0 搬家）」防卡死；第 5 回合起锁定主方向不反复横跳。
- 算法加速 2.5~5.8 倍 + 14 套 T0/T1 实测流派 + 5×7 有效连线网可视化 + 智能锁槽一键锁定。

【重要声明与安全边界】
- 零注入 / 零改内存 / 零伪造封包：仅使用 Npcap 被动读取本地商店数据 +
  标准 Windows 鼠标模拟（SendInput）辅助摆盘，不修改任何游戏文件与存档。
- 仅用于个人体验与本地测试，请勿用于违规用途。

【首次运行前（2 项环境检查）】
1. Windows 10 / 11 64位系统（Win11 自带 Edge WebView2；老 Win10 若提示缺
   WebView2，安装微软官方 Evergreen WebView2 Runtime 即可）。
2. 如需「实时自动同步游戏商店」（强烈推荐）：
   请先安装 Npcap：https://npcap.com/#download
   ★ 安装时请务必勾选「Install Npcap in WinPcap API-compatible Mode」！
   （未安装 Npcap 时软件也能正常打开，仍可手填商店代码做离线计算。）

【极速上手 3 步】
1. 解压整个文件夹到任意目录（不要在压缩包内直接双击，也不要删掉 _internal 文件夹）。
2. 先启动《异环》进入「异象竞逐」界面，再双击【旧梦终端_异象竞逐助手.exe】
   （弹窗请求管理员权限时点「是」，否则 Windows 会拦截对游戏窗口的点击）。
3. 首次换新分辨率时，停在商店界面点一次【⌖ 校准分辨率】即可自动记忆坐标
   （配置会保存在本目录的 ui_profiles.json 中）。

【常用功能速查】
- ↻ 刷新同步：点击一次游戏内刷新并毫秒级抓包同步 4 个商品与金币。
- ⚡ 单次代操：按当前最优算法执行一次无碰撞买/合/摆盘（未抓到商店时也支持仅重排现有背包）。
- ✦ 自动刷买循环：按选定的经济策略（推荐默认「智能留币冲上限」）连续刷买。
- 🔒 一键锁槽：商店区出现黄色「🔒锁」提示时，点击即可自动锁定对应商店槽位留待下回合。
- 急停快捷键：任意时刻按键盘 ESC 或点红色【停止】按钮可立即中断自动操作。
- 右上角曳尔沐头像徽章：随时点击可重播日文打招呼语音；顶栏【🔊 语音】可静音。

【常见问题】
- 抓包一直显示 UDP 0 / 抓不到商店？
  1) 确认已安装 Npcap 并勾选 WinPcap 兼容模式；
  2) 进入游戏商店后再点一次游戏里的【刷新】或助手的【↻ 刷新同步】；
  3) 若开了全局代理/VPN 导致选错虚拟网卡，可暂时切规则模式再开助手。
- 拖拽落点稍微偏了一点？
  停留在游戏商店界面，点击助手的【⌖ 校准分辨率】即可自动重测当前窗口网格。
- 杀软误报提示？
  PyInstaller 打包的本地未签名工具偶有误报，添加信任或放行即可。
"""


def main() -> int:
    if not ICON_PATH.exists():
        raise FileNotFoundError(f"Missing icon: {ICON_PATH}")

    for fn in REQUIRED_DATATABLES:
        p = DT_DIR / fn
        if not p.exists():
            raise FileNotFoundError(f"Missing DataTable JSON: {p}")

    dist_base = DIST_ROOT
    target_dir = DIST_ROOT / APP_NAME
    if target_dir.exists():
        try:
            shutil.rmtree(target_dir)
        except PermissionError:
            # Active running instance holds a file lock on release/APP_NAME — build cleanly into release/<VERSION>/
            dist_base = DIST_ROOT / VERSION
            if dist_base.exists():
                shutil.rmtree(dist_base)
            print(f"[INFO] 检测到旧版程序正在运行，自动改为输出到独立目录: {dist_base}")
    if BUILD_ROOT.exists():
        shutil.rmtree(BUILD_ROOT)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--noconsole",
        "--uac-admin",
        "--name",
        APP_NAME,
        "--icon",
        str(ICON_PATH),
        "--distpath",
        str(dist_base),
        "--workpath",
        str(BUILD_ROOT),
        "--specpath",
        str(BUILD_ROOT),
        "--paths",
        str(ROOT),
        # Bundle web_ui, meta builds, item vision signatures, default profiles, and exact 9 DataTable JSONs
        "--add-data",
        f"{PKG / 'web_ui'};stowage_assistant/web_ui",
        "--add-data",
        f"{PKG / 'meta_builds_r10.json'};stowage_assistant",
        "--add-data",
        f"{PKG / 'item_signatures.json'};stowage_assistant",
        "--add-data",
        f"{PKG / 'ui_profiles.json'};stowage_assistant",
    ]
    for fn in REQUIRED_DATATABLES:
        cmd.extend(["--add-data", f"{DT_DIR / fn};stowage_assistant/data"])

    # Collect pywebview / pythonnet / clr_loader native DLLs & hidden imports
    for pkg_name in ("webview", "pythonnet", "clr_loader"):
        cmd.extend(["--collect-all", pkg_name])

    for hidden in (
        "webview.platforms.winforms",
        "webview.platforms.edgechromium",
        "clr",
        "PIL.Image",
        "PIL.ImageGrab",
        "stowage_assistant.web_gui",
        "stowage_assistant.gui",
    ):
        cmd.extend(["--hidden-import", hidden])

    # Strip unrelated bulky packages to keep release zip compact and launch instant
    for excl in (
        "numpy",
        "scipy",
        "matplotlib",
        "pandas",
        "torch",
        "torchvision",
        "torchaudio",
        "cv2",
        "PyQt5",
        "PyQt6",
        "PySide6",
        "PySide2",
        "wx",
        "scapy",
        "pytest",
        "IPython",
        "jupyter",
        "notebook",
        "sphinx",
        "playwright",
        "selenium",
        "cryptography",
        "lxml",
    ):
        cmd.extend(["--exclude-module", excl])

    cmd.append(str(PKG / "entry_gui.py"))

    print("Running PyInstaller build...")
    rc = subprocess.call(cmd, cwd=str(ROOT))
    if rc != 0:
        print(f"PyInstaller failed with exit code {rc}")
        return rc

    out_dir = dist_base / APP_NAME
    # Only remove Android JAR (keep all Windows x64/x86/arm64 WebView2 runtime dirs intact since edgechromium.py checks them!)
    android_jar = out_dir / "_internal" / "webview" / "lib" / "pywebview-android.jar"
    if android_jar.is_file():
        try:
            android_jar.unlink()
        except OSError:
            pass

    # Place writable ui_profiles.json & friend README right beside the EXE
    shutil.copy2(PKG / "ui_profiles.json", out_dir / "ui_profiles.json")
    (out_dir / "使用说明.txt").write_text(FRIEND_README.strip() + "\n", encoding="utf-8-sig")

    # Package cleanly into shareable ZIP (preserves top-level folder so friend extracts neatly)
    zip_path = dist_base / f"{APP_NAME}_{VERSION}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(out_dir.rglob("*")):
            if file_path.is_file():
                arcname = Path(APP_NAME) / file_path.relative_to(out_dir)
                zf.write(file_path, arcname=str(arcname))

    # Print build summary
    exe_path = out_dir / f"{APP_NAME}.exe"
    dir_bytes = sum(f.stat().st_size for f in out_dir.rglob("*") if f.is_file())
    zip_bytes = zip_path.stat().st_size
    print(f"\n[OK] EXE built:  {exe_path} ({exe_path.stat().st_size / 1024 / 1024:.2f} MB)")
    print(f"[OK] Folder sz:  {dir_bytes / 1024 / 1024:.2f} MB ({out_dir})")
    print(f"[OK] Release ZIP:{zip_path} ({zip_bytes / 1024 / 1024:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
