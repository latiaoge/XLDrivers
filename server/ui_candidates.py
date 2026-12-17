# -*- coding: utf-8 -*-
"""D2 屏幕接地模块（Windows）：抓屏 + UIA 可交互候选编号 + 标注图 + 局部像素差分。

给快脑（qwen3.5:9b）看的不再是「裸截图 + 自由输出坐标」（受控实验 0/15 命中），
而是「候选编号列表 + 红框/黄底编号标注截图」，让模型只从候选里选编号，坐标由代码
按候选 bbox 采样。UIA 用 ctypes 直调 COM（IUIAutomation），不加第三方依赖。

- 候选坐标：主屏物理像素（本机 1920x1080）；标注图缩到 <=1280x720 给快脑看
- 候选元素带 COM 引用，用完必须 release_candidates(cands)
- 节点数 / 超时 / 候选数都有上限，避免大页面卡顿
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
import time
import uuid
import zlib
from ctypes import wintypes

IS_WINDOWS = sys.platform == "win32"

MAX_CANDS = 80
_MAX_NAME = 60
_TAG_H = 18  # 黄底编号标签高度（5x7 点阵 ×2 + 上下各 2px）
_MAX_NODES_DEFAULT = 3000
_TIMEOUT_DEFAULT = 1.5

# ControlTypeId -> (英文标识, 中文提示)
_TYPES = {
    50000: ("button", "按钮"),
    50002: ("checkbox", "复选框"),
    50003: ("combobox", "下拉框"),
    50004: ("edit", "输入框"),
    50005: ("link", "链接"),
    50007: ("listitem", "列表项"),
    50011: ("menuitem", "菜单项"),
    50013: ("radio", "单选框"),
    50015: ("slider", "滑块"),
    50019: ("tab", "标签页"),
    50024: ("treeitem", "树节点"),
    50029: ("dataitem", "数据项"),
    50031: ("splitbutton", "拆分按钮"),
}
_INTERACTIVE = set(_TYPES)

# 属性 ID（UIAutomationClient.h）
_P_BOUNDING_RECT = 30001
_P_CONTROL_TYPE = 30003
_P_NAME = 30005
_P_IS_ENABLED = 30010
_P_AID = 30011
_P_HELP = 30013
_P_IS_OFFSCREEN = 30022

_DIGITS = {
    "0": ("01110", "10001", "10011", "10101", "11001", "10001", "01110"),
    "1": ("00100", "01100", "00100", "00100", "00100", "00100", "01110"),
    "2": ("01110", "10001", "00001", "00010", "00100", "01000", "11111"),
    "3": ("11110", "00001", "00001", "01110", "00001", "00001", "11110"),
    "4": ("00010", "00110", "01010", "10010", "11111", "00010", "00010"),
    "5": ("11111", "10000", "11110", "00001", "00001", "10001", "01110"),
    "6": ("00110", "01000", "10000", "11110", "10001", "10001", "01110"),
    "7": ("11111", "00001", "00010", "00100", "01000", "01000", "01000"),
    "8": ("01110", "10001", "10001", "01110", "10001", "10001", "01110"),
    "9": ("01110", "10001", "10001", "01111", "00001", "00010", "01100"),
}

if IS_WINDOWS:
    _user32 = ctypes.windll.user32
    _gdi32 = ctypes.windll.gdi32
    _kernel32 = ctypes.windll.kernel32
    _ole32 = ctypes.WinDLL("ole32")
    _oleaut32 = ctypes.WinDLL("oleaut32")

    try:
        _user32.SetProcessDPIAware()
    except Exception:  # noqa: BLE001
        pass

    _HWND = wintypes.HWND
    _user32.GetForegroundWindow.restype = _HWND
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.GetSystemMetrics.restype = ctypes.c_int
    _user32.IsWindowVisible.argtypes = [_HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [_HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetWindowTextW.argtypes = [_HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetClassNameW.argtypes = [_HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.GetWindowLongW.argtypes = [_HWND, ctypes.c_int]
    _user32.GetWindowLongW.restype = ctypes.c_long
    _user32.GetDC.argtypes = [_HWND]
    _user32.GetDC.restype = ctypes.c_void_p
    _user32.ReleaseDC.argtypes = [_HWND, ctypes.c_void_p]
    _user32.ReleaseDC.restype = ctypes.c_int

    class _WINRECT(ctypes.Structure):
        _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                    ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

    # 单独开一个 user32 实例只给 GetWindowRect 用：desktop_actions 也给共享的
    # windll.user32.GetWindowRect 设了自己的 argtypes（POINTER(_RECT)），两边会互相覆盖
    _u32_rect = ctypes.WinDLL("user32")
    _u32_rect.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WINRECT)]
    _u32_rect.GetWindowRect.restype = wintypes.BOOL
    _ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, _HWND, wintypes.LPARAM)
    _user32.EnumWindows.argtypes = [_ENUM_PROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL

    _gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    _gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
    _gdi32.CreateDIBSection.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, wintypes.DWORD,
    ]
    _gdi32.CreateDIBSection.restype = ctypes.c_void_p
    _gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _gdi32.SelectObject.restype = ctypes.c_void_p
    _gdi32.BitBlt.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int, wintypes.DWORD,
    ]
    _gdi32.BitBlt.restype = wintypes.BOOL
    _gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    _gdi32.DeleteObject.restype = wintypes.BOOL
    _gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
    _gdi32.DeleteDC.restype = wintypes.BOOL

    _ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    _ole32.CoInitializeEx.restype = ctypes.c_long
    # 任务操作期间把数字人悬浮层降到普通窗口下面（独立 DLL 实例，argtypes 不互串）
    _u32_win = ctypes.WinDLL("user32")
    _u32_win.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    _u32_win.SetWindowPos.restype = wintypes.BOOL
    _u32_win.IsWindow.argtypes = [wintypes.HWND]
    _u32_win.IsWindow.restype = wintypes.BOOL
    _u32_win.IsWindowVisible.argtypes = [wintypes.HWND]
    _u32_win.IsWindowVisible.restype = wintypes.BOOL
    _u32_win.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _u32_win.ShowWindow.restype = wintypes.BOOL
    _u32_win.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _u32_win.GetWindowThreadProcessId.restype = wintypes.DWORD
    _k32_win = ctypes.WinDLL("kernel32")
    _k32_win.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32_win.OpenProcess.restype = wintypes.HANDLE
    _k32_win.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    _k32_win.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _k32_win.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32_win.CloseHandle.restype = wintypes.BOOL
    _ole32.CoCreateInstance.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]
    _ole32.CoCreateInstance.restype = ctypes.c_long
    _ole32.IIDFromString.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p]
    _ole32.IIDFromString.restype = ctypes.c_long
    _oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
    _oleaut32.SysFreeString.restype = None

try:
    import numpy as np
except Exception:  # noqa: BLE001
    np = None  # type: ignore[assignment]


# ======================
# Win32 基础
# ======================
def screen_size() -> tuple[int, int]:
    if not IS_WINDOWS:
        return (0, 0)
    return int(_user32.GetSystemMetrics(0)), int(_user32.GetSystemMetrics(1))


def foreground_window() -> int:
    if not IS_WINDOWS:
        return 0
    return int(_user32.GetForegroundWindow() or 0)


def window_title(hwnd: int) -> str:
    if not IS_WINDOWS or not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    _user32.GetWindowTextW(hwnd, buf, 256)
    return buf.value


def _window_class(hwnd: int) -> str:
    if not IS_WINDOWS or not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(128)
    _user32.GetClassNameW(hwnd, buf, 128)
    return buf.value


# 数字人自己的 Electron 悬浮窗（标题见 desktop/renderer/index.html、desktop/bar/index.html）
_AVATAR_TITLES = {"小粒", "xldrivers", "小粒 · 麦克风"}
_BAR_TITLE = "小粒 · 麦克风"
_BAR_PILL_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "desktop", "bar_pill.json"
)
_bar_pill_cache: list = [None, None]  # [mtime, bar_pill.json 字典]


def _window_exe_name(hwnd: int) -> str:
    pid = wintypes.DWORD()
    _u32_win.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return ""
    handle = _k32_win.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if _k32_win.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value.rsplit("\\", 1)[-1].lower()
        return ""
    finally:
        _k32_win.CloseHandle(handle)


def is_avatar_window(hwnd: int) -> bool:
    """数字人 Electron 悬浮窗（按标题 + electron.exe 双重识别，别把同名的浏览器窗口当成悬浮层）。"""
    return (
        window_title(hwnd).strip().lower() in _AVATAR_TITLES
        and _window_exe_name(hwnd) == "electron.exe"
    )


# ---- 操作期间数字人悬浮层避让：降到普通窗口下面（桌面目标则暂时隐藏） ----
_SWP_NOMOVE = 0x0002
_SWP_NOSIZE = 0x0001
_SWP_NOACTIVATE = 0x0010
_SWP_NOOWNERZORDER = 0x0200
_OVERLAY_MOVE_FLAGS = _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE | _SWP_NOOWNERZORDER
_DESKTOP_CLASSES = {"Progman", "WorkerW"}
_overlays = {"active": False, "depth": 0, "hwnds": [], "hidden": set()}


def _visible_avatar_hwnds() -> list[int]:
    out: list[int] = []

    def _cb(h, _):
        h = int(h)
        if not _user32.IsWindowVisible(h) or _user32.IsIconic(h) or not is_avatar_window(h):
            return True
        out.append(h)
        return True

    _user32.EnumWindows(_ENUM_PROC(_cb), 0)
    return out


def _overlay_to_bottom(hwnd: int) -> None:
    # 先取消置顶（HWND_NOTOPMOST=-2），再压到 z-order 最底（HWND_BOTTOM=1）
    _u32_win.SetWindowPos(hwnd, ctypes.c_void_p(-2), 0, 0, 0, 0, _OVERLAY_MOVE_FLAGS)
    _u32_win.SetWindowPos(hwnd, ctypes.c_void_p(1), 0, 0, 0, 0, _OVERLAY_MOVE_FLAGS)


def _adapt_overlays_for_target(hwnd: int) -> None:
    """当前要操作的是桌面（桌面上没法把窗口放到它下面）→ 暂时隐藏数字人，其余保持降到底层。"""
    st = _overlays
    if not IS_WINDOWS or not st["active"] or not hwnd:
        return
    desktop = _window_class(hwnd) in _DESKTOP_CLASSES
    if desktop:
        for h in st["hwnds"]:
            if h in st["hidden"] or not _u32_win.IsWindow(h):
                continue
            if _u32_win.IsWindowVisible(h):
                _u32_win.ShowWindow(h, 0)  # SW_HIDE
            st["hidden"].add(h)
    else:
        for h in list(st["hidden"]):
            if _u32_win.IsWindow(h):
                _u32_win.ShowWindow(h, 4)  # SW_SHOWNOACTIVATE
                _overlay_to_bottom(h)
            st["hidden"].discard(h)


def suspend_avatar_overlays() -> None:
    """任务操作开始：把数字人人物窗 + 麦克风条从置顶降到底层，目标窗口内容不再被遮挡。"""
    if not IS_WINDOWS:
        return
    if _overlays["depth"] > 0:
        _overlays["depth"] += 1
        return
    hwnds = _visible_avatar_hwnds()
    _overlays.update(active=True, depth=1, hwnds=hwnds, hidden=set())
    for h in hwnds:
        _overlay_to_bottom(h)
    if hwnds:
        print(f"[ui_candidates] 操作期间数字人降到窗口底层：{[hex(h) for h in hwnds]}", flush=True)


def restore_avatar_overlays() -> None:
    """任务操作结束（或异常退出）：把数字人恢复置顶显示。"""
    if not IS_WINDOWS or not _overlays["active"]:
        return
    _overlays["depth"] -= 1
    if _overlays["depth"] > 0:
        return
    hidden = _overlays["hidden"]
    try:
        for h in _overlays["hwnds"]:
            if not _u32_win.IsWindow(h):
                continue
            if h in hidden:
                _u32_win.ShowWindow(h, 4)  # SW_SHOWNOACTIVATE
            _u32_win.SetWindowPos(h, ctypes.c_void_p(-1), 0, 0, 0, 0, _OVERLAY_MOVE_FLAGS)  # HWND_TOPMOST
    finally:
        _overlays.update(active=False, depth=0, hwnds=[], hidden=set())


def overlays_suspended() -> bool:
    return bool(_overlays["active"])


def _bar_pill_data() -> dict | None:
    """读 desktop/bar_pill.json（主进程按屏幕物理像素写盘）：{x,y,w,h,cover?}。"""
    try:
        mtime = os.stat(_BAR_PILL_FILE).st_mtime
        if _bar_pill_cache[0] == mtime and _bar_pill_cache[1]:
            return _bar_pill_cache[1]
        with open(_BAR_PILL_FILE, "r", encoding="utf-8") as fp:
            d = json.load(fp)
        if int(d.get("w", 0)) <= 0 or int(d.get("h", 0)) <= 0:
            return None
        _bar_pill_cache[0] = mtime
        _bar_pill_cache[1] = d
        return d
    except Exception:
        return None


def _bar_pill_rect() -> tuple[int, int, int, int] | None:
    """顶部麦克风条只有胶囊按钮接管鼠标（其余穿透），返回胶囊屏幕矩形。"""
    d = _bar_pill_data()
    if not d:
        return None
    try:
        return int(d["x"]), int(d["y"]), int(d["w"]), int(d["h"])
    except Exception:
        return None


def _bar_cover_rect() -> tuple[int, int, int, int] | None:
    """麦克风条在截图上要盖掉的矩形：胶囊 + 当前可见字幕的并集（cover）。"""
    d = _bar_pill_data()
    if d:
        c = d.get("cover")
        if isinstance(c, dict):
            try:
                l, t, w, h = int(c["x"]), int(c["y"]), int(c["w"]), int(c["h"])
                if w > 0 and h > 0:
                    return l, t, w, h
            except Exception:
                pass
    return _bar_pill_rect()


def _rect_minus(r: tuple[int, int, int, int],
                hole: tuple[int, int, int, int] | None) -> list[tuple[int, int, int, int]]:
    """从矩形 r 里挖掉与 hole 相交的部分（最多 4 块剩余矩形）。"""
    if not hole:
        return [r]
    l, t, w, h = r
    hl, ht, hw, hh = hole
    x0, y0 = max(l, hl), max(t, ht)
    x1, y1 = min(l + w, hl + hw), min(t + h, ht + hh)
    if x1 <= x0 or y1 <= y0:
        return [r]
    out: list[tuple[int, int, int, int]] = []
    if l < x0:
        out.append((l, t, x0 - l, h))
    if x1 < l + w:
        out.append((x1, t, l + w - x1, h))
    if t < y0:
        out.append((x0, t, x1 - x0, y0 - t))
    if y1 < t + h:
        out.append((x0, y1, x1 - x0, t + h - y1))
    return [rr for rr in out if rr[2] > 0 and rr[3] > 0]


def avatar_overlay_rects(target_hwnd: int | None = None) -> list[tuple[int, int, int, int]]:
    """屏幕上可见的数字人悬浮层矩形（物理像素）：人物窗整窗 + 顶部麦克风条胶囊/字幕区。

    任务截图前把这些区域盖掉：模型看的是「任务目标窗口」，不该把数字人自己当成目标。
    操作期间悬浮层已降到目标窗口下面时，挖掉目标窗口矩形——只遮露在窗口外的部分，
    绝不把任务窗口自己的内容盖成底色。
    """
    if not IS_WINDOWS:
        return []
    sw, sh = screen_size()
    target_hole = None
    if _overlays["active"] and target_hwnd:
        target_hole = _win_rect(int(target_hwnd))
    rects: list[tuple[int, int, int, int]] = []

    def _cb(h, _):
        h = int(h)
        if not _user32.IsWindowVisible(h) or _user32.IsIconic(h):
            return True
        title = window_title(h).strip().lower()
        if not is_avatar_window(h):
            return True
        if title == _BAR_TITLE:
            r = _bar_cover_rect() or _win_rect(h)
        else:
            r = _win_rect(h)
        if r:
            l, t, w, hh = r
            x0, y0 = max(0, l), max(0, t)
            x1, y1 = min(sw, l + w), min(sh, t + hh)
            if x1 > x0 and y1 > y0:
                for part in _rect_minus((x0, y0, x1 - x0, y1 - y0), target_hole):
                    rects.append(part)
        return True

    _user32.EnumWindows(_ENUM_PROC(_cb), 0)
    return rects


# 截图遮罩用的中性底色（不抢眼、不会被模型当成按钮/文字）
_AVATAR_MASK_RGB = (44, 48, 60)


def mask_avatar_overlays(rgb, rects: list[tuple[int, int, int, int]] | None = None,
                         target_hwnd: int | None = None):
    """把 RGB 截图里数字人悬浮窗区域涂成中性底色，返回实际遮罩的矩形列表。"""
    if rgb is None:
        return []
    if rects is None:
        rects = avatar_overlay_rects(target_hwnd)
    if not rects:
        return []
    sh, sw = rgb.shape[:2]
    masked: list[tuple[int, int, int, int]] = []
    for (l, t, w, h) in rects:
        x0, y0 = max(0, int(l)), max(0, int(t))
        x1, y1 = min(sw, int(l + w)), min(sh, int(t + h))
        if x1 <= x0 or y1 <= y0:
            continue
        rgb[y0:y1, x0:x1] = _AVATAR_MASK_RGB
        masked.append((x0, y0, x1 - x0, y1 - y0))
    return masked


def _win_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    r = _WINRECT()
    if not _u32_rect.GetWindowRect(ctypes.c_void_p(int(hwnd)), ctypes.byref(r)):
        return None
    return int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top)


def avatar_covers(sx: int, sy: int) -> bool:
    """目标点是否被数字人悬浮窗盖住。"""
    if not IS_WINDOWS:
        return False
    if _overlays["active"]:
        # 操作期间悬浮层已在目标窗口下方（桌面目标则已隐藏），不会再拦鼠标
        return False
    hit = [False]

    def _cb(h, _):
        if not hit[0] and _user32.IsWindowVisible(h) and is_avatar_window(int(h)):
            r = _win_rect(int(h))
            if r:
                # 顶部麦克风条只有胶囊接管鼠标，其余区域整窗穿透；按胶囊矩形判
                if window_title(int(h)).strip().lower() == _BAR_TITLE:
                    pill = _bar_pill_rect()
                    if pill:
                        r = pill
                if r[0] <= sx < r[0] + r[2] and r[1] <= sy < r[1] + r[3]:
                    hit[0] = True
        return True

    _user32.EnumWindows(_ENUM_PROC(_cb), 0)
    return hit[0]


def target_window(hwnd: int | None = None) -> tuple[int, str]:
    """当前要操作的窗口。

    通常就是前台窗口；但用户点数字人面板的麦克风说话时，前台会变成数字人自己的悬浮窗
    （标题「小粒」），这时取 z-order 里它下面第一个可见的普通窗口（也就是说话前在用的窗口）。
    返回 (hwnd, 说明)；说明为空表示直接用前台窗口。
    """
    if not IS_WINDOWS:
        return 0, ""
    fg = int(hwnd or foreground_window() or 0)
    if fg and not is_avatar_window(fg):
        return fg, ""
    sw, sh = screen_size()
    found: list[tuple[int, bool]] = []
    if fg:
        # 先找非置顶窗口（数字人自己在置顶带里，紧挨它下面的普通窗口就是之前的前台）
        def _cb(h, _):
            h = int(h)
            if h == fg or not _user32.IsWindowVisible(h) or _user32.IsIconic(h):
                return True
            if is_avatar_window(h):
                return True
            title = window_title(h).strip()
            if not title:
                return True
            r = _win_rect(h)
            if not r:
                return True
            l, t, w, hh = r
            if w < 360 or hh < 240:
                return True
            if not (l < sw and t < sh and l + w > 0 and t + hh > 0):
                return True
            ex = _user32.GetWindowLongW(h, -20) & 0xFFFFFFFF
            topmost = bool(ex & 0x00000008)
            found.append((h, not topmost))
            return True

        _user32.EnumWindows(_ENUM_PROC(_cb), 0)
        for h, not_topmost in found:
            if not_topmost:
                return h, "below_avatar"
        if found:
            return found[0][0], "below_avatar"
    return fg, ""


# ======================
# 抓屏与 PNG
# ======================
class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD),
    ]


def grab_rgb():
    """BitBlt 抓主屏，返回 (H, W, 3) uint8 RGB 数组（物理像素）。"""
    if not IS_WINDOWS or np is None:
        raise RuntimeError("仅支持 Windows + numpy")
    sw, sh = screen_size()
    if sw <= 0 or sh <= 0:
        raise RuntimeError("屏幕尺寸无效")
    hdc = _user32.GetDC(None)
    if not hdc:
        raise RuntimeError("GetDC 失败")
    memdc = bmp = old = None
    bits = ctypes.c_void_p()
    try:
        memdc = _gdi32.CreateCompatibleDC(hdc)
        bmi = _BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.biWidth = sw
        bmi.biHeight = -sh  # 负值：自上而下
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB
        bmp = _gdi32.CreateDIBSection(hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        if not bmp or not bits.value:
            raise RuntimeError("CreateDIBSection 失败")
        old = _gdi32.SelectObject(memdc, bmp)
        ok = _gdi32.BitBlt(memdc, 0, 0, sw, sh, hdc, 0, 0, 0x00CC0020 | 0x40000000)
        if not ok:
            raise RuntimeError("BitBlt 失败")
        arr = np.ctypeslib.as_array(
            ctypes.cast(bits, ctypes.POINTER(ctypes.c_ubyte)), shape=(sh * sw * 4,)
        ).reshape(sh, sw, 4)
        return arr[:, :, 2::-1].copy()  # BGRA -> RGB
    finally:
        if memdc and old:
            _gdi32.SelectObject(memdc, old)
        if bmp:
            _gdi32.DeleteObject(bmp)
        if memdc:
            _gdi32.DeleteDC(memdc)
        _user32.ReleaseDC(None, hdc)


def grab_patch(l: int, t: int, w: int, h: int):
    """抓主屏指定物理矩形 [l,t,w,h]（自动裁剪到屏内）的像素补丁。"""
    full = grab_rgb()
    sh, sw = full.shape[:2]
    x0 = max(0, min(sw, int(l)))
    y0 = max(0, min(sh, int(t)))
    x1 = max(0, min(sw, int(l + w)))
    y1 = max(0, min(sh, int(t + h)))
    if x1 <= x0 or y1 <= y0:
        return None
    return full[y0:y1, x0:x1].copy()


def region_changed_fraction(a, b) -> float:
    """两块同尺寸 RGB 补丁中「明显变化像素」的占比（0~1）。"""
    if a is None or b is None or a.shape != b.shape:
        return 1.0
    if a.size == 0:
        return 0.0
    diff = np.abs(a.astype(np.int16) - b.astype(np.int16)).max(axis=2)
    return float((diff > 30).mean())


def to_frame(rgb, max_w: int = 1280, max_h: int = 720):
    """把整屏 RGB 缩到 <= max_w × max_h（保持宽高比，取 1280x720 供快脑看）。"""
    h, w = rgb.shape[:2]
    scale = min(max_w / float(w), max_h / float(h), 1.0)
    fw, fh = max(1, int(round(w * scale))), max(1, int(round(h * scale)))
    if (fw, fh) == (w, h):
        return rgb
    xs = np.minimum((np.arange(fw) / scale).astype(np.int32), w - 1)
    ys = np.minimum((np.arange(fh) / scale).astype(np.int32), h - 1)
    return rgb[ys][:, xs]


def encode_png(rgb, level: int = 3) -> bytes:
    """把 RGB uint8 数组编成 PNG（无第三方依赖）。"""
    import struct

    h, w = rgb.shape[:2]
    raw = np.empty((h, 1 + w * 3), dtype=np.uint8)
    raw[:, 0] = 0
    raw[:, 1:] = rgb.reshape(h, w * 3)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw.tobytes(), level))
        + _chunk(b"IEND", b"")
    )


# ======================
# UIA COM（ctypes）
# ======================
class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8),
    ]


class _VARIANT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [
            ("llVal", ctypes.c_longlong), ("dblVal", ctypes.c_double),
            ("bstrVal", ctypes.c_void_p), ("parray", ctypes.c_void_p),
            ("intVal", ctypes.c_int), ("boolVal", ctypes.c_short),
            ("pad", ctypes.c_byte * 16),
        ]

    _fields_ = [
        ("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort),
        ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort), ("u", _U),
    ]


class _SAFEARRAYBOUND(ctypes.Structure):
    _fields_ = [("cElements", ctypes.c_ulong), ("lLbound", ctypes.c_long)]


class _SAFEARRAY(ctypes.Structure):
    _fields_ = [
        ("cDims", ctypes.c_ushort), ("fFeatures", ctypes.c_ushort),
        ("cbElements", ctypes.c_ulong), ("cLocks", ctypes.c_ulong),
        ("pvData", ctypes.c_void_p), ("rgsabound", _SAFEARRAYBOUND * 1),
    ]


_PROTO_CACHE: dict = {}
_CLSID_UIA = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
_IID_UIA = "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}"
_TLS = threading.local()


def _guid(text: str) -> _GUID:
    g = _GUID()
    if _ole32.IIDFromString(text, ctypes.byref(g)) != 0:
        raise RuntimeError(f"GUID 解析失败 {text}")
    return g


def _call(iface: int, index: int, restype, argtypes, *args):
    key = (index, restype, argtypes)
    proto = _PROTO_CACHE.get(key)
    if proto is None:
        proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
        _PROTO_CACHE[key] = proto
    vt = ctypes.cast(iface, ctypes.POINTER(ctypes.c_void_p))[0]
    fn = ctypes.cast(vt, ctypes.POINTER(ctypes.c_void_p))[index]
    return proto(fn)(iface, *args)


def _release(iface: int | None) -> None:
    if iface:
        try:
            _call(int(iface), 2, ctypes.c_ulong, ())
        except Exception:  # noqa: BLE001
            pass


def _ensure_com() -> None:
    if getattr(_TLS, "com", False):
        return
    hr = _ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
    # S_OK / S_FALSE / RPC_E_CHANGED_MODE(0x80010106) 都视为可用；其它也继续尝试
    if hr not in (0, 1) and (hr & 0xFFFFFFFF) != 0x80010106:
        pass
    _TLS.com = True


def _get_uia() -> int:
    _ensure_com()
    uia = getattr(_TLS, "uia", None)
    if uia:
        return int(uia)
    clsid = ctypes.byref(_guid(_CLSID_UIA))
    iid = ctypes.byref(_guid(_IID_UIA))
    ptr = ctypes.c_void_p()
    hr = _ole32.CoCreateInstance(clsid, None, 1, iid, ctypes.byref(ptr))  # CLSCTX_INPROC_SERVER
    if hr != 0 or not ptr.value:
        raise RuntimeError(f"UIA 创建失败 hr=0x{hr & 0xFFFFFFFF:08X}")
    _TLS.uia = int(ptr.value)
    return _TLS.uia


def _prop(el: int, pid: int):
    v = _VARIANT()
    hr = _call(el, 10, ctypes.c_long,
               (ctypes.c_int, ctypes.POINTER(_VARIANT)), pid, ctypes.byref(v))
    if hr != 0:
        return None
    vt = v.vt
    if vt == 8:  # VT_BSTR
        s = ctypes.wstring_at(v.u.bstrVal) if v.u.bstrVal else ""
        if v.u.bstrVal:
            _oleaut32.SysFreeString(ctypes.c_void_p(v.u.bstrVal))
        return s
    if vt == 11:  # VT_BOOL
        return bool(v.u.boolVal)
    if vt in (2, 3, 22):  # I2/I4/INT
        return int(v.u.intVal)
    if vt in (19, 21):  # UI4/UI8
        return int(v.u.llVal & 0xFFFFFFFF)
    if vt == 20:  # I8
        return int(v.u.llVal)
    if vt == 5:  # R8
        return float(v.u.dblVal)
    if vt & 0x2000:  # VT_ARRAY
        if not v.u.parray:
            return None
        sa = ctypes.cast(v.u.parray, ctypes.POINTER(_SAFEARRAY)).contents
        if sa.cDims != 1 or not sa.pvData:
            return []
        count = int(sa.rgsabound[0].cElements)
        if (vt & 0x0FFF) == 5:  # R8[]
            arr = ctypes.cast(sa.pvData, ctypes.POINTER(ctypes.c_double))
            return [float(arr[i]) for i in range(min(count, 8))]
        return []
    return None


def _rect(el: int) -> tuple[float, float, float, float] | None:
    vals = _prop(el, _P_BOUNDING_RECT)
    if isinstance(vals, list) and len(vals) >= 4:
        l, t, w, h = vals[:4]
        if w > 0 and h > 0:
            return (float(l), float(t), float(w), float(h))
    return None


def _clean_name(raw: str) -> str:
    s = " ".join(str(raw or "").split())
    return s[:_MAX_NAME]


def _walk_children(walker: int, el: int, limit: int) -> list[int]:
    out: list[int] = []
    ch = ctypes.c_void_p()
    hr = _call(walker, 4, ctypes.c_long, (ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)),
               ctypes.c_void_p(el), ctypes.byref(ch))
    while hr == 0 and ch.value and len(out) < limit:
        out.append(int(ch.value))
        nxt = ctypes.c_void_p()
        hr = _call(walker, 6, ctypes.c_long, (ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)),
                   ctypes.c_void_p(out[-1]), ctypes.byref(nxt))
        ch = nxt
    if ch.value and len(out) >= limit:
        _release(int(ch.value))
    return out


def collect(hwnd: int | None = None, max_nodes: int = _MAX_NODES_DEFAULT,
            timeout: float = _TIMEOUT_DEFAULT) -> tuple[list[dict], dict]:
    """枚举 hwnd 窗口内可见可交互控件（ControlView，带节点/超时/候选上限）。

    返回 (candidates, meta)。candidate: id/type/type_zh/name/aid/rect=[l,t,w,h](物理像素)/element(COM 指针)。
    调用方用完必须 release_candidates(candidates)。
    """
    if not IS_WINDOWS:
        return [], {"hwnd": 0, "nodes": 0, "truncated": False, "cost": 0.0, "error": "仅支持 Windows"}
    hwnd = int(hwnd or foreground_window() or 0)
    if not hwnd:
        return [], {"hwnd": 0, "nodes": 0, "truncated": False, "cost": 0.0, "error": "没有前台窗口"}
    t0 = time.monotonic()
    deadline = t0 + max(0.2, timeout)
    sw, sh = screen_size()
    cands: list[dict] = []
    raw_count = 0
    nodes = 0
    truncated = False
    stack: list[int] = []
    walker = 0
    try:
        uia = _get_uia()
        walker_ptr = ctypes.c_void_p()
        hr = _call(uia, 14, ctypes.c_long, (ctypes.POINTER(ctypes.c_void_p),), ctypes.byref(walker_ptr))
        if hr != 0 or not walker_ptr.value:
            raise RuntimeError(f"取 ControlViewWalker 失败 hr=0x{hr & 0xFFFFFFFF:08X}")
        walker = int(walker_ptr.value)
        root = ctypes.c_void_p()
        hr = _call(uia, 6, ctypes.c_long, (ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)),
                   ctypes.c_void_p(hwnd), ctypes.byref(root))
        if hr != 0 or not root.value:
            raise RuntimeError(f"ElementFromHandle 失败 hr=0x{hr & 0xFFFFFFFF:08X}")
        stack = [int(root.value)]

        while stack:
            if nodes >= max_nodes or time.monotonic() > deadline:
                truncated = True
                break
            el = stack.pop()
            nodes += 1
            keep = False
            try:
                ct = _prop(el, _P_CONTROL_TYPE)
                if isinstance(ct, int) and ct in _INTERACTIVE:
                    off = _prop(el, _P_IS_OFFSCREEN)
                    en = _prop(el, _P_IS_ENABLED)
                    if off is not True and en is not False:
                        rect = _rect(el)
                        if rect:
                            l, t, w, h = rect
                            if (w >= 4 and h >= 4 and l + w > 0 and t + h > 0
                                    and l < sw and t < sh):
                                name = _clean_name(_prop(el, _P_NAME) or "")
                                aid = _clean_name(_prop(el, _P_AID) or "")
                                help_text = _clean_name(_prop(el, _P_HELP) or "")
                                label = name or aid or help_text
                                if label:
                                    raw_count += 1
                                    en_name, zh = _TYPES[ct]
                                    cands.append({
                                        "id": 0,
                                        "type": en_name,
                                        "type_zh": zh,
                                        "name": label,
                                        "aid": aid,
                                        "rect": [int(round(l)), int(round(t)),
                                                 int(round(w)), int(round(h))],
                                        "element": el,
                                    })
                                    keep = True
                kids = _walk_children(walker, el, 256)
                stack.extend(reversed(kids))
            finally:
                if not keep:
                    _release(el)
                # keep=True 时该引用随候选一起保留，由 release_candidates 释放
    except Exception as exc:  # noqa: BLE001
        print(f"[ui_candidates] 枚举失败 hwnd={hex(hwnd)} err={exc}", flush=True)
        _release_elems(cands)
        for el in stack:
            _release(el)
        if walker:
            _release(walker)
        return [], {"hwnd": hwnd, "nodes": nodes, "truncated": truncated,
                    "cost": round(time.monotonic() - t0, 2), "error": str(exc)}
    if walker:
        _release(walker)

    # 按阅读顺序（上→下、左→右）排序 + 去重（同区域重复暴露的父/子控件）
    cands.sort(key=lambda c: (c["rect"][1], c["rect"][0]))
    kept: list[dict] = []
    dropped_elems: list[int] = []
    for c in cands:
        dup = False
        l, t, w, h = c["rect"]
        for k in kept:
            kl, kt, kw, kh = k["rect"]
            ix = max(0, min(l + w, kl + kw) - max(l, kl))
            iy = max(0, min(t + h, kt + kh) - max(t, kt))
            inter = ix * iy
            if inter <= 0:
                continue
            union = w * h + kw * kh - inter
            same_name = c["name"] == k["name"] or c["aid"] == k["aid"]
            if (union > 0 and inter / union >= 0.7 and same_name) or (inter / max(1, w * h) >= 0.85):
                dup = True
                break
        if dup:
            dropped_elems.append(c["element"])
            c["element"] = 0
        else:
            kept.append(c)
    for el in dropped_elems:
        _release(el)
    if len(kept) > MAX_CANDS:
        for c in kept[MAX_CANDS:]:
            _release(c["element"])
            c["element"] = 0
        kept = kept[:MAX_CANDS]
        truncated = True
    for idx, c in enumerate(kept, 1):
        c["id"] = idx
    meta = {
        "hwnd": hwnd,
        "title": window_title(hwnd),
        "nodes": nodes,
        "raw": raw_count,
        "truncated": truncated,
        "cost": round(time.monotonic() - t0, 2),
        "error": "",
    }
    return kept, meta


def _release_elems(cands: list[dict]) -> None:
    for c in cands:
        el = int(c.get("element") or 0)
        if el:
            _release(el)
            c["element"] = 0


def release_candidates(cands: list[dict] | None) -> None:
    """释放候选持有的 COM 元素引用（每轮用完必须调用）。"""
    if cands:
        _release_elems(cands)


def current_rect(cand: dict) -> list[int] | None:
    """候选控件当前 UIA 包围盒（物理像素）；控件已消失返回 None。"""
    el = int(cand.get("element") or 0)
    if not el:
        return None
    try:
        rect = _rect(el)
    except Exception:  # noqa: BLE001
        return None
    if not rect:
        return None
    l, t, w, h = rect
    return [int(round(l)), int(round(t)), int(round(w)), int(round(h))]


def rect_unchanged(cand: dict, tol: int = 3) -> bool:
    cur = current_rect(cand)
    if not cur:
        return False
    old = cand.get("rect") or [0, 0, 0, 0]
    return all(abs(int(a) - int(b)) <= tol for a, b in zip(cur, old[:4]))


def focused_on(cand: dict) -> bool:
    """点击后 UIA 焦点是否落在该候选上（输入框聚焦这类不改变像素的点击用它确认）。"""
    el = int(cand.get("element") or 0)
    if not el:
        return False
    try:
        if _prop(el, 30009) is True:  # HasKeyboardFocus：GetFocusedElement 不可靠时的兜底
            return True
        uia = _get_uia()
        focused = ctypes.c_void_p()
        hr = _call(uia, 8, ctypes.c_long, (ctypes.POINTER(ctypes.c_void_p),), ctypes.byref(focused))
        if hr != 0 or not focused.value:
            return False
        try:
            same = wintypes.BOOL(0)
            hr2 = _call(uia, 3, ctypes.c_long,
                        (ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL)),
                        ctypes.c_void_p(el), focused, ctypes.byref(same))
            if hr2 == 0 and same.value:
                return True
            fr = _rect(int(focused.value))
            if fr:
                fl, ft, fw, fh = fr
                l, t, w, h = (int(v) for v in cand["rect"])
                if fl >= l - 2 and ft >= t - 2 and fl + fw <= l + w + 2 and ft + fh <= t + h + 2:
                    return True
            return False
        finally:
            _release(int(focused.value))
    except Exception:  # noqa: BLE001
        return False


# ======================
# 标注图（红框 + 黄底黑字编号）
# ======================
def _overlaps_other(tx: int, ty: int, tw: int, th: int, own: int,
                    boxes: list[tuple[int, int, int, int]]) -> bool:
    for i, (x0, y0, x1, y1) in enumerate(boxes):
        if i == own:
            continue
        if tx < x1 + 1 and tx + tw > x0 - 1 and ty < y1 + 1 and ty + th > y0 - 1:
            return True
    return False


def annotate(small_rgb, cands: list[dict], phys_w: int, phys_h: int):
    """在 1280x720 截图上给每个候选画红框 + 黄底编号标签，返回新 RGB 数组。

    标签避让：优先放框上方空白；会压到其他候选框就放框内左上；再不行放下方/框内。
    """
    img = small_rgb.copy()
    fh, fw = img.shape[:2]
    if not cands or phys_w <= 0 or phys_h <= 0:
        return img
    sx, sy = fw / float(phys_w), fh / float(phys_h)
    boxes: list[tuple[int, int, int, int]] = []
    for c in cands:
        l, t, w, h = c["rect"]
        x0 = max(0, min(fw - 2, int(round(l * sx))))
        y0 = max(0, min(fh - 2, int(round(t * sy))))
        x1 = max(x0 + 1, min(fw - 1, int(round((l + w) * sx)) - 1))
        y1 = max(y0 + 1, min(fh - 1, int(round((t + h) * sy)) - 1))
        boxes.append((x0, y0, x1, y1))

    # 先画所有红框，再画标签（标签压在所有框之上）
    red = np.array([255, 0, 0], dtype=np.uint8)
    for (x0, y0, x1, y1) in boxes:
        img[y0:y1 + 1, x0] = red
        img[y0:y1 + 1, x1] = red
        img[y0, x0:x1 + 1] = red
        img[y1, x0:x1 + 1] = red

    yellow = np.array([255, 235, 0], dtype=np.uint8)
    black = np.array([0, 0, 0], dtype=np.uint8)
    for own, (c, (x0, y0, x1, y1)) in enumerate(zip(cands, boxes)):
        text = str(c["id"])
        sc = 2
        dw, dh = 5 * sc + 1, 7 * sc
        tw = len(text) * dw - 1 + 4
        th = _TAG_H
        spots = [
            (x0, y0 - th),       # 框上方
            (x0 + 1, y0 + 1),    # 框内左上
            (x0, y1 + 1),        # 框下方
            ((x0 + x1 - tw) // 2, (y0 + y1 - th) // 2),  # 框内垂直居中
        ]
        tx, ty = x0, y0
        for px, py in spots:
            px = max(0, min(fw - tw, px))
            py = max(0, min(fh - th, py))
            if not _overlaps_other(px, py, tw, th, own, boxes):
                tx, ty = px, py
                break
        img[ty:ty + th, tx:tx + tw] = yellow
        cx = tx + 2
        for ch in text:
            glyph = _DIGITS.get(ch)
            if glyph:
                for r, row in enumerate(glyph):
                    for cc, v in enumerate(row):
                        if v == "1":
                            yy, xx = ty + 2 + r * sc, cx + cc * sc
                            img[yy:yy + sc, xx:xx + sc] = black
            cx += dw
    return img


# ======================
# 候选文本与分组
# ======================
def format_candidates(cands: list[dict]) -> str:
    """给快脑的候选清单（不含坐标）：`17. [链接] 新闻`。"""
    return "\n".join(
        f"{c['id']}. [{c['type_zh']}] {c['name']}" for c in cands
    )


def _where(cx: float, phys_w: int) -> str:
    if cx < phys_w * 0.42:
        return "左侧"
    if cx > phys_w * 0.58:
        return "右侧"
    return "中间"


def vertical_lists(cands: list[dict], phys_w: int, phys_h: int,
                   min_items: int = 3) -> list[dict]:
    """找出屏幕上的「竖列列表」：左边线对齐（±16px）、高度相近（±8px）且 >=3 项。

    返回按从左到右排序的列表：[{"left": x, "where": "左侧|中间|右侧", "items": [cand...]}]，
    items 按从上到下排序。供序数/空间指代：代码数第 N 个，模型只判断属于哪一列。
    """
    groups: list[dict] = []
    for c in cands:
        l, t, w, h = c["rect"]
        hit = None
        for g in groups:
            if abs(l - g["left"]) <= 16 and abs(h - g["h"]) <= 8:
                hit = g
                break
        if hit is not None:
            hit["items"].append(c)
        else:
            groups.append({"left": l, "h": h, "items": [c]})
    lists: list[dict] = []
    for g in groups:
        if len(g["items"]) < min_items:
            continue
        items = sorted(g["items"], key=lambda c: (c["rect"][1], c["rect"][0]))
        width = max(c["rect"][2] for c in items)
        lists.append({
            "left": g["left"],
            "where": _where(g["left"] + width / 2.0, phys_w),
            "items": items,
        })
    lists.sort(key=lambda g: g["left"])
    return lists


def format_lists(cands: list[dict], phys_w: int, phys_h: int) -> tuple[str, list[dict]]:
    """给序数选择器的分组摘要（只列每组名字，不列编号，编号由代码按第 N 个取）。"""
    lists = vertical_lists(cands, phys_w, phys_h)
    lines = []
    for i, g in enumerate(lists, 1):
        names = "；".join(c["name"][:16] for c in g["items"])
        lines.append(f"组{i}（屏幕{g['where']}竖列，{len(g['items'])}项）：{names}")
    return "\n".join(lines), lists


def sample_point(rect: list[int]) -> tuple[int, int]:
    """在候选框内部取一个落点（物理像素）：框内 20%~80% 居中区域，避免贴边。"""
    l, t, w, h = (int(v) for v in rect[:4])
    if w <= 6:
        x = l + w // 2
    else:
        x = l + int(w * 0.5)
    if h <= 6:
        y = t + h // 2
    else:
        y = t + int(h * 0.5)
    return x, y


def capture_grounded(hwnd: int | None = None, max_nodes: int = _MAX_NODES_DEFAULT,
                     timeout: float = _TIMEOUT_DEFAULT) -> dict:
    """一轮桌面操作的前置采集：候选 + 标注截图（base64 PNG）+ 元信息。

    返回 {"hwnd","title","candidates":[...],"image_b64","width","height","meta":{...}}；
    调用方用完候选要 release_candidates(result["candidates"])。
    """
    import base64

    hwnd = int(hwnd or target_window()[0] or 0)
    if IS_WINDOWS:
        _adapt_overlays_for_target(hwnd)
    cands, meta = collect(hwnd, max_nodes=max_nodes, timeout=timeout)
    # Chrome/Edge 首次被 UIA 查询时网页无障碍树还没挂上（只返回工具栏），稍等再取一次
    if (IS_WINDOWS and _window_class(hwnd) == "Chrome_WidgetWin_1"
            and all(c["rect"][1] < 160 for c in cands)):
        time.sleep(0.28)
        release_candidates(cands)
        cands, meta = collect(hwnd, max_nodes=max_nodes, timeout=timeout)
        meta["warm_retry"] = 1
    t0 = time.monotonic()
    rgb = grab_rgb()
    phys_h, phys_w = rgb.shape[:2]
    # 自动排除数字人悬浮窗（人物窗 + 顶部麦克风条胶囊/字幕）：盖成中性底色再给模型看
    masked = mask_avatar_overlays(rgb, target_hwnd=hwnd)
    if masked:
        meta["avatar_masked"] = [list(r) for r in masked]
    small = to_frame(rgb, 1280, 720)
    ann = annotate(small, cands, phys_w, phys_h)
    png = encode_png(ann, level=3)
    t_img = time.monotonic() - t0
    fh, fw = ann.shape[:2]
    meta["img_cost"] = round(t_img, 2)
    meta["png_kb"] = round(len(png) / 1024.0)
    meta["phys"] = [phys_w, phys_h]
    return {
        "hwnd": hwnd,
        "title": window_title(hwnd),
        "candidates": cands,
        "image_b64": base64.b64encode(png).decode("ascii"),
        "width": fw,
        "height": fh,
        "meta": meta,
    }
