# -*- coding: utf-8 -*-
"""桌面动作最小执行器（D0）：只做「打开浏览器 / 打开网址」这一件事。

响应「打开桌面浏览器半天没反应」：这类本机动作不该交给云端 WorkBuddy CLI
（实测要走 20+ 秒），由 brain_router 的 L0 规则识别后直接在这里执行、即时播报。
安全边界：只允许白名单里的浏览器可执行文件，不接受任意命令/路径/参数。
"""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
import time
import webbrowser
from ctypes import wintypes
from urllib.parse import quote, urlparse

# 窗口置前用（函数名带下划线，D1 与 desktop_exec 共用同一套 Win32 基础）
if sys.platform == "win32":
    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32
    try:
        _user32.SetProcessDPIAware()
    except Exception:  # noqa: BLE001
        pass
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.MoveWindow.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.BOOL]
    _user32.BringWindowToTop.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetFocus.argtypes = [wintypes.HWND]
    _user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    _ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    class _RECT(ctypes.Structure):
        _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG),
                    ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.GetSystemMetrics.restype = ctypes.c_int


def _window_exe(hwnd: int) -> str:
    """顶层窗口所属进程的可执行文件名（小写）；取不到返回空串。"""
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return ""
    handle = _kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value.rsplit("\\", 1)[-1].lower()
        return ""
    finally:
        _kernel32.CloseHandle(handle)


def _browser_windows(exe_name: str) -> list[int]:
    """按 z-order 返回指定浏览器进程的可见顶层窗口。"""
    found: list[int] = []

    def _cb(hwnd, _lparam):
        try:
            if _user32.IsWindowVisible(hwnd):
                cls = ctypes.create_unicode_buffer(64)
                _user32.GetClassNameW(hwnd, cls, 64)
                if cls.value in ("Chrome_WidgetWin_1", "MozillaWindowClass") and _window_exe(hwnd) == exe_name:
                    found.append(int(hwnd))
        except Exception:  # noqa: BLE001
            pass
        return True

    _user32.EnumWindows(_ENUM_PROC(_cb), 0)
    return found


def _force_foreground(hwnd: int) -> None:
    """尽量把窗口切到前台（不同线程输入队列 attach 一下绕过前台锁）。"""
    _user32.ShowWindow(hwnd, 5)  # SW_SHOW
    _user32.BringWindowToTop(hwnd)
    fg = _user32.GetForegroundWindow()
    tid_fg = _user32.GetWindowThreadProcessId(fg, None) if fg else 0
    tid_me = _kernel32.GetCurrentThreadId()
    attached = False
    if tid_fg and tid_fg != tid_me:
        attached = bool(_user32.AttachThreadInput(tid_me, tid_fg, True))
    try:
        _user32.SetForegroundWindow(hwnd)
        _user32.SetFocus(hwnd)
    finally:
        if attached:
            _user32.AttachThreadInput(tid_me, tid_fg, False)


def _present_window(hwnd: int) -> None:
    """窗口若在主屏外/最小化/过小，挪回主屏居中；然后切到前台。

    实测本机 Chrome 会把新窗口恢复到 (-1603, 77)（旧的多显示器坐标），
    结果“打开了浏览器”但屏幕上看不到，必须先挪回来。
    """
    r = _RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(r))
    sw = _user32.GetSystemMetrics(0)
    sh = _user32.GetSystemMetrics(1)
    offscreen = (
        r.right <= 0 or r.bottom <= 0 or r.left >= sw or r.top >= sh
        or (r.right - r.left) < 200 or (r.bottom - r.top) < 150
    )
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    if offscreen:
        w = min(1440, max(640, sw - 60))
        h = min(920, max(480, sh - 80))
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2 - 10)
        _user32.MoveWindow(hwnd, x, y, w, h, True)
        time.sleep(0.2)
    _force_foreground(hwnd)
    time.sleep(0.15)


def _wait_present_window(exe_name: str, before: set[int], timeout: float = 1.2) -> None:
    """等新浏览器窗口出现并置前；没新窗口（在已有窗口开标签页）就置前已有窗口。"""
    deadline = time.time() + timeout
    while True:
        ws = _browser_windows(exe_name)
        new = [h for h in ws if h not in before]
        if new:
            _present_window(new[-1])
            return
        if time.time() >= deadline:
            fg = _user32.GetForegroundWindow() if sys.platform == "win32" else 0
            if fg and fg in ws:
                _present_window(fg)
            elif ws:
                _present_window(ws[0])
            return
        time.sleep(0.15)

# kind -> (播报用名称, 可执行文件候选路径)
_BROWSERS = {
    "chrome": (
        "Chrome",
        (
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ),
    ),
    "edge": (
        "Edge",
        (
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ),
    ),
    "firefox": (
        "Firefox",
        (
            r"C:\Program Files\Mozilla Firefox\firefox.exe",
            r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
        ),
    ),
}
_BROWSER_ORDER = ("chrome", "edge", "firefox")
_EXE_BY_KIND = {"chrome": "chrome.exe", "edge": "msedge.exe", "firefox": "firefox.exe"}
_SEARCH_URL = "https://www.baidu.com/s?wd="


def find_browser(kind: str) -> str:
    """返回白名单浏览器的可执行文件路径；找不到返回空串。"""
    for path in _BROWSERS.get(kind, ("", ()))[1]:
        if os.path.isfile(path):
            return path
    return ""


def default_browser() -> str:
    """默认浏览器：按 chrome → edge → firefox 顺序取第一个已安装的。"""
    for kind in _BROWSER_ORDER:
        if find_browser(kind):
            return kind
    return ""


def _host(url: str) -> str:
    host = urlparse(url).netloc or url
    return host[4:] if host.startswith("www.") else host


def _launch(exe: str, args: list[str]) -> None:
    """脱离父进程启动图形界面程序，不等待、不占管道。"""
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(
        [exe, *args],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags if sys.platform == "win32" else 0,
    )


def open_browser(kind: str = "default", url: str = "") -> tuple[bool, str]:
    """打开指定浏览器（default=自动挑一个）到 url（可空）。

    返回 (是否成功, 给数字人播报的一句话)；失败不抛异常。
    """
    if kind not in _BROWSERS:
        kind = "default"
    if kind == "default":
        kind = default_browser()

    if not kind:
        # 白名单里一个浏览器都没装：有网址时退回系统默认打开方式
        if not url:
            return False, "电脑上没有找到可用的浏览器。"
        try:
            webbrowser.open(url)
        except Exception as exc:  # noqa: BLE001
            return False, f"没能打开网页：{exc}"
        return True, f"好的，已为您打开 {_host(url)}。"

    exe = find_browser(kind)
    if not exe:
        return False, f"电脑上没有找到 {_BROWSERS[kind][0]} 浏览器。"
    name = _BROWSERS[kind][0]
    exe_name = os.path.basename(exe).lower()
    before = set(_browser_windows(exe_name)) if sys.platform == "win32" else set()
    try:
        _launch(exe, [url] if url else [])
    except Exception as exc:  # noqa: BLE001
        return False, f"打开 {name} 失败：{exc}"
    if sys.platform == "win32":
        # 窗口可能被 Chrome 恢复到离屏坐标 / 最小化，或刚开的新标签页在后面，统一挪回并置前
        _wait_present_window(exe_name, before)
    if url:
        return True, f"好的，已用 {name} 打开 {_host(url)}。"
    return True, f"好的，已为您打开 {name} 浏览器。"


def search_web(query: str) -> tuple[bool, str]:
    """用浏览器地址栏搜索 query：聚焦窗口 → Ctrl+L → 粘贴百度搜索结果 URL → 回车。

    真实键盘操作地址栏（不依赖模型坐标）；用百度搜索 URL 是为了不依赖 Chrome 默认搜索引擎。
    """
    import desktop_exec

    q = re.sub(r"\s+", " ", str(query or "")).strip()
    if not q:
        return False, "没听清要搜什么。"
    ws: list[int] = []
    kind = ""
    for kind in _BROWSER_ORDER:
        ws = _browser_windows(_EXE_BY_KIND[kind]) if sys.platform == "win32" else []
        if ws:
            break
    if not ws:
        ok, msg = open_browser("default")
        if not ok:
            return False, msg
        for kind in _BROWSER_ORDER:
            ws = _browser_windows(_EXE_BY_KIND[kind]) if sys.platform == "win32" else []
            if ws:
                break
        if not ws:
            return False, "没找到浏览器窗口。"
    fg = _user32.GetForegroundWindow() if sys.platform == "win32" else 0
    target = fg if fg in ws else ws[0]
    _present_window(target)
    time.sleep(0.25)
    url = _SEARCH_URL + quote(q)
    try:
        desktop_exec.press_key("ctrl+l")
        time.sleep(0.2)
        desktop_exec.type_text(url)
        time.sleep(0.15)
        desktop_exec.press_key("enter")
    except Exception as exc:  # noqa: BLE001
        return False, f"搜索失败：{exc}"
    return True, f"好的，已为您搜索「{q}」。"
