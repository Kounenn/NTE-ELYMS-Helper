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
VERSION = "v3.1"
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
  旧梦终端 ·《异环》异象竞逐（StowageTussle）外部配装代操助手 v3.1
================================================================

【v3.1 稳态与算法升级】
- 后期高占格防乱搬兜底：盘面占格 >= 50%/72% 自动开启原地保位与移动次数上限（<= 2~3 件），仅在高增益时局部微调；遇移动遮挡自动降级为「原地仅买合（0 搬家）」防卡死。
- 动态流派防反复横跳：第 5 回合起按已持核心件锁定主方向，不再被商店单件随机卡带偏；抓包高频道具变动自动合并防抖，自动刷买循环加入重排次数与连续空刷硬上限。
- 算法加速 2.5~5.8 倍：位掩码零分配评估 + 连线图记忆化，商店决策全面进入毫秒级。
- 14 套 T0/T1 锦标赛实测流派：三大怪物全覆盖（修正旧版名称误标，R10 6/6 全通）。
- 盘面有效连线网可视化：5×7 预览叠加青色单向 / 幻彩双向连线箭头 + 特性/DPS/有效HP 实时面板。
- 智能锁槽推荐 + 一键锁槽：停刷或余额不足遇核心/合并件时自动高亮「🔒锁」并支持一键锁定。
- 空商店纯摆盘优化：尚未刷新时也支持一键重排当前背包最大化连线收益。
- 混合同步引擎：Npcap 抓包 + 零抢焦点 HUD 识别，自动同步金币/回合/已刷次数与中局断线恢复。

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

    if DIST_ROOT.exists():
        shutil.rmtree(DIST_ROOT)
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
        str(DIST_ROOT),
        "--workpath",
        str(BUILD_ROOT),
        "--specpath",
        str(BUILD_ROOT),
        "--paths",
        str(ROOT),
        # Bundle web_ui, meta builds, default profiles, and exact 9 DataTable JSONs
        "--add-data",
        f"{PKG / 'web_ui'};stowage_assistant/web_ui",
        "--add-data",
        f"{PKG / 'meta_builds_r10.json'};stowage_assistant",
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

    out_dir = DIST_ROOT / APP_NAME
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
    zip_path = DIST_ROOT / f"{APP_NAME}_{VERSION}.zip"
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
