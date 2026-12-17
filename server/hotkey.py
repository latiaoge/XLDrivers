# -*- coding: utf-8 -*-
"""全局 Ctrl 热键：在任意窗口（包括浏览器）单独按一下 Ctrl 切换数字人麦克风。

- 低级键盘钩子（WH_KEYBOARD_LL）只旁观、不拦截按键：Ctrl 按下后若又按了别的键
  （Ctrl+C、Ctrl+Shift、输入法切换…）、按住超过 HOLD_MAX、松开时鼠标键或 Shift/Alt/Win
  还按着（Ctrl+点击等），本次都不触发；短按单独松开才计数 +1。
- 触发只做计数：Electron 主进程定时 GET /api/hotkey 对比计数变化后给宿主发 toggle-mic。
- 非 Windows 或钩子安装失败时静默禁用，不影响其它功能。
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time

HOLD_MAX = 1.2
_CTRL_VKS = {0x11, 0xA2, 0xA3}  # VK_CONTROL / VK_LCONTROL / VK_RCONTROL
_WM_KEYDOWN = 0x100
_WM_KEYUP = 0x101
_WM_SYSKEYDOWN = 0x104
_WM_SYSKEYUP = 0x105
_WH_KEYBOARD_LL = 13

_lock = threading.Lock()
_count = 0
_started = False
_armed_at: float | None = None
_keep: list = []  # 保住 ctypes 回调对象，防止被 GC 掉导致钩子失效


def count() -> int:
    with _lock:
        return _count


def _bump() -> None:
    global _count
    with _lock:
        _count += 1


def _disarm() -> None:
    global _armed_at
    _armed_at = None


def handle_key(vk: int, down: bool, now: float | None = None) -> bool:
    """喂一个键盘事件，返回是否触发一次切换（纯状态机，便于单测）。"""
    global _armed_at
    now = time.monotonic() if now is None else now
    if down:
        if vk in _CTRL_VKS:
            if _armed_at is None:
                _armed_at = now
        else:
            # 单独按 Ctrl 的过程中按了别的键 → 这是一次组合键，作废
            _armed_at = None
        return False
    if vk not in _CTRL_VKS or _armed_at is None:
        return False
    fired = (now - _armed_at) <= HOLD_MAX
    _armed_at = None
    if fired:
        _bump()
    return fired


def start() -> None:
    global _started
    if sys.platform != "win32" or _started:
        return
    _started = True
    threading.Thread(target=_loop, name="hotkey", daemon=True).start()


def _loop() -> None:
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [
                ("vkCode", wintypes.DWORD),
                ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        LRESULT = ctypes.c_ssize_t
        HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user32.CallNextHookEx.restype = LRESULT
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.GetAsyncKeyState.restype = ctypes.c_short

        def held(vk: int) -> bool:
            return bool(user32.GetAsyncKeyState(vk) & 0x8000)

        def proc(n_code, w_param, l_param):
            if n_code == 0:  # HC_ACTION
                kb = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                vk = int(kb.vkCode)
                if w_param in (_WM_KEYDOWN, _WM_SYSKEYDOWN):
                    if vk in _CTRL_VKS:
                        # 别的修饰键已按着（Shift+Ctrl 等）不当作单独按 Ctrl
                        if _armed_at is None and not (held(0x10) or held(0x12) or held(0x5B) or held(0x5C)):
                            handle_key(vk, True)
                    else:
                        handle_key(vk, True)
                elif w_param in (_WM_KEYUP, _WM_SYSKEYUP) and vk in _CTRL_VKS:
                    if _armed_at is not None:
                        # 松开 Ctrl 时鼠标还按着（Ctrl+点击）不算单独按键
                        if held(0x01) or held(0x02) or held(0x04):
                            _disarm()
                        else:
                            handle_key(vk, False)
            return user32.CallNextHookEx(None, n_code, w_param, l_param)

        cb = HOOKPROC(proc)
        _keep.append(cb)
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = ctypes.c_void_p
        kernel32.GetLastError.restype = wintypes.DWORD
        hmod = kernel32.GetModuleHandleW(None)
        hook = user32.SetWindowsHookExW(_WH_KEYBOARD_LL, cb, hmod, 0)
        if not hook:
            err = kernel32.GetLastError()
            # 低级键盘钩子不注入其它进程，hmod 传 NULL 也可以，再试一次
            hook = user32.SetWindowsHookExW(_WH_KEYBOARD_LL, cb, None, 0)
            if not hook:
                print(
                    f"[hotkey] 钩子安装失败（err={err}/{kernel32.GetLastError()}），全局 Ctrl 不可用",
                    flush=True,
                )
                return
        print("[hotkey] 全局 Ctrl 已启用（单独轻按 Ctrl 开关麦克风）", flush=True)
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    except Exception as exc:  # noqa: BLE001
        print(f"[hotkey] 监听异常，已停用：{exc}", flush=True)
