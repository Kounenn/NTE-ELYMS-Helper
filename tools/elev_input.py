# 提权输入助手 v2.1：轮询 tools/elev_cmd.txt 的新行并执行键鼠操作（必须以管理员身份运行）
# 支持: focus / click / rclick / dclick / move / key / sleep / scroll / drag / dragrot / ldown / lup / ping
import ctypes
import os
import sys
import time
from ctypes import wintypes as wt

BASE = os.path.dirname(os.path.abspath(__file__))
CMD = os.path.join(BASE, "elev_cmd.txt")
LOG = os.path.join(BASE, "elev_log.txt")
u = ctypes.windll.user32

# 启用 Per-Monitor V2 DPI 感知，避免高分屏 125%/150%/200% 缩放下坐标偏移
try:
    u.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass


# --- Win32 SendInput structs (more reliable in UE5 Slate than legacy mouse_event) ---
class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("union", _INPUT_UNION)]


INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
VK_ESCAPE = 0x1B


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _send_mouse(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> None:
    inp = INPUT()
    inp.type = INPUT_MOUSE
    inp.union.mi = MOUSEINPUT(dx, dy, data, flags, 0, None)
    u.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def _esc_pressed() -> bool:
    return bool(u.GetAsyncKeyState(VK_ESCAPE) & 0x8000)


def log(s: str) -> None:
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(time.strftime("%H:%M:%S ") + s + "\n")


def focus_game_window(title: str = "异环") -> bool:
    """Bring the game window to foreground so the very first click/drag is not swallowed."""
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _cb(hwnd, _lp):
        if not u.IsWindowVisible(hwnd):
            return True
        n = u.GetWindowTextLengthW(hwnd)
        if n > 0:
            buf = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(hwnd, buf, n + 1)
            if buf.value.strip() == title:
                found.append(hwnd)
                return False
        return True

    u.EnumWindows(_cb, 0)
    if not found:
        return False
    hwnd = found[0]
    if u.IsIconic(hwnd):
        u.ShowWindow(hwnd, 9)  # SW_RESTORE
    fg = u.GetForegroundWindow()
    if fg != hwnd:
        cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        fg_tid = u.GetWindowThreadProcessId(fg, None) if fg else 0
        tgt_tid = u.GetWindowThreadProcessId(hwnd, None)
        if fg_tid and fg_tid != cur_tid:
            u.AttachThreadInput(cur_tid, fg_tid, True)
        if tgt_tid and tgt_tid != cur_tid:
            u.AttachThreadInput(cur_tid, tgt_tid, True)
        u.BringWindowToTop(hwnd)
        u.SetForegroundWindow(hwnd)
        if fg_tid and fg_tid != cur_tid:
            u.AttachThreadInput(cur_tid, fg_tid, False)
        if tgt_tid and tgt_tid != cur_tid:
            u.AttachThreadInput(cur_tid, tgt_tid, False)
        time.sleep(0.12)
    return True


def click(x, y, right: bool = False, double: bool = False) -> None:
    u.SetCursorPos(int(x), int(y))
    time.sleep(0.05)
    dn, up = (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP) if right else (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)
    n = 2 if double else 1
    for _ in range(n):
        _send_mouse(dn)
        time.sleep(0.055)
        _send_mouse(up)
        time.sleep(0.08)


def key(vk) -> None:
    u.keybd_event(int(vk), 0, 0, 0)
    time.sleep(0.03)
    u.keybd_event(int(vk), 0, 2, 0)


def drag(x1, y1, x2, y2, rot=0) -> bool:
    """Smooth drag with optional right-click rotations during hold; returns False if aborted by ESC."""
    x1, y1, x2, y2 = int(x1), int(y1), int(x2), int(y2)
    rot = int(rot) % 4
    u.SetCursorPos(x1, y1)
    time.sleep(0.07)
    _send_mouse(MOUSEEVENTF_LEFTDOWN)
    time.sleep(0.09)
    # Small initial move to reliably fire UE5 FSlateApplication::OnDragDetected
    dx_init = 8 if x2 >= x1 else -8
    dy_init = 4 if y2 >= y1 else -4
    u.SetCursorPos(x1 + dx_init, y1 + dy_init)
    _send_mouse(MOUSEEVENTF_MOVE, dx_init // 4, dy_init // 4)
    time.sleep(0.04)

    steps = 14
    for i in range(1, steps + 1):
        if _esc_pressed():
            _send_mouse(MOUSEEVENTF_LEFTUP)
            return False
        nx = x1 + (x2 - x1) * i // steps
        ny = y1 + (y2 - y1) * i // steps
        u.SetCursorPos(nx, ny)
        time.sleep(0.016)
    time.sleep(0.08)

    # Hold LMB and tap RMB `rot` times (alternate +/-8px to prevent Windows WM_RBUTTONDBLCLK swallowing 2nd click!)
    for r_idx in range(rot):
        if _esc_pressed():
            _send_mouse(MOUSEEVENTF_LEFTUP)
            return False
        ox = 8 if (r_idx % 2 == 0) else -8
        u.SetCursorPos(x2 + ox, y2)
        _send_mouse(MOUSEEVENTF_MOVE, 2 if ox > 0 else -2, 0)
        time.sleep(0.03)
        _send_mouse(MOUSEEVENTF_RIGHTDOWN)
        time.sleep(0.055)
        _send_mouse(MOUSEEVENTF_RIGHTUP)
        time.sleep(0.09)
    if rot:
        u.SetCursorPos(x2, y2)
        _send_mouse(MOUSEEVENTF_MOVE, -2 if (rot % 2 == 1) else 2, 0)
        time.sleep(0.09)
    _send_mouse(MOUSEEVENTF_LEFTUP)
    return True


def main() -> None:
    elev = 1 if is_admin() else 0
    banner = (
        f"helper start v2 elevated={elev} (dpi-aware + SendInput + dragrot)"
        if elev
        else "helper start v2 elevated=0 [WARNING: NOT ADMIN! UIPI blocks mouse input to elevated HTGame!]"
    )
    log(banner)
    print(banner, flush=True)
    if not elev:
        print("请右键 tools/elev_input.bat -> 以管理员身份运行，或直接双击根目录 启动异象竞逐助手.bat！", flush=True)

    if not os.path.exists(CMD):
        open(CMD, "w").close()
    pos = os.path.getsize(CMD)
    while True:
        try:
            size = os.path.getsize(CMD)
            if size < pos:
                pos = 0
            if size > pos:
                with open(CMD, "r", encoding="utf-8") as f:
                    f.seek(pos)
                    chunk = f.read()
                    pos = f.tell()
                for line in chunk.splitlines():
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    try:
                        p = line.split()
                        if p[0] == "focus":
                            focus_game_window(" ".join(p[1:]) if len(p) > 1 else "异环")
                        elif p[0] == "click":
                            click(p[1], p[2])
                        elif p[0] == "rclick":
                            click(p[1], p[2], right=True)
                        elif p[0] == "dclick":
                            click(p[1], p[2], double=True)
                        elif p[0] == "move":
                            u.SetCursorPos(int(p[1]), int(p[2]))
                        elif p[0] == "key":
                            key(int(p[1]))
                        elif p[0] == "sleep":
                            time.sleep(float(p[1]))
                        elif p[0] == "scroll":
                            u.SetCursorPos(int(p[1]), int(p[2]))
                            time.sleep(0.05)
                            _send_mouse(MOUSEEVENTF_WHEEL, data=int(p[3]) * 120)
                        elif p[0] == "drag":
                            ok = drag(p[1], p[2], p[3], p[4], rot=0)
                            if not ok:
                                log("aborted_esc: " + line)
                                break
                        elif p[0] == "dragrot":
                            ok = drag(p[1], p[2], p[3], p[4], rot=p[5])
                            if not ok:
                                log("aborted_esc: " + line)
                                break
                        elif p[0] == "ldown":
                            u.SetCursorPos(int(p[1]), int(p[2]))
                            time.sleep(0.05)
                            _send_mouse(MOUSEEVENTF_LEFTDOWN)
                        elif p[0] == "lup":
                            u.SetCursorPos(int(p[1]), int(p[2]))
                            time.sleep(0.05)
                            _send_mouse(MOUSEEVENTF_LEFTUP)
                        elif p[0] == "ping":
                            tok = " ".join(p[1:]) if len(p) > 1 else ""
                            log(f"pong v2 elevated={elev} {tok}".strip())
                            continue
                        else:
                            log("unknown: " + line)
                            continue
                        log("ok: " + line)
                    except Exception as e:
                        log("err: " + line + " " + repr(e))
            time.sleep(0.04)
        except Exception:
            time.sleep(0.2)


if __name__ == "__main__":
    main()
