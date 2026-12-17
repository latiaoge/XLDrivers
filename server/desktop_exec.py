# -*- coding: utf-8 -*-
"""D1 桌面输入执行器（Windows）：把快脑给出的步骤真正落到鼠标/键盘上。

坐标：快脑看的是屏幕缩略图（frame_w × frame_h，通常是 1280×720），
这里换算成主屏物理像素（本机 1920×1080）。
安全：只支持白名单动作（click/double_click/right_click/type/key/scroll/wait）
与白名单按键（不含 Alt/Win 组合键，不跑命令）；步骤逐条校验，非法步骤丢弃并记日志。
"""

from __future__ import annotations

import ctypes
import re
import sys
import time
from ctypes import wintypes

IS_WINDOWS = sys.platform == "win32"
if IS_WINDOWS:
    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32
    try:
        _user32.SetProcessDPIAware()
    except Exception:  # noqa: BLE001
        pass

    _user32.OpenClipboard.argtypes = [wintypes.HWND]
    _user32.OpenClipboard.restype = wintypes.BOOL
    _user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    _user32.SetClipboardData.restype = ctypes.c_void_p
    _user32.GetClipboardData.argtypes = [wintypes.UINT]
    _user32.GetClipboardData.restype = ctypes.c_void_p
    _kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _kernel32.GlobalAlloc.restype = ctypes.c_void_p
    _kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalLock.restype = ctypes.c_void_p
    _kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalUnlock.restype = wintypes.BOOL
    _user32.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
    _user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
    _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _user32.GetSystemMetrics.restype = ctypes.c_int

_MAX_STEPS = 8
_MAX_TEXT = 300

_NAMED_KEYS = {
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, "backspace": 0x08, "back": 0x08, "delete": 0x2E, "del": 0x2E,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
}
_EXTENDED = {0x26, 0x28, 0x25, 0x27, 0x24, 0x23, 0x21, 0x22, 0x2E}
_MODIFIERS = {"ctrl": 0x11, "control": 0x11, "shift": 0x10}
_ALLOWED_CTRL = set("acdfhlrtvxz")  # 仅允许这几个 Ctrl 组合（不接 Alt/Win）
_MOUSE_FLAGS = {
    "click": (0x0002, 0x0004),
    "double_click": (0x0002, 0x0004),
    "right_click": (0x0008, 0x0010),
}


def screen_size() -> tuple[int, int]:
    if not IS_WINDOWS:
        return (0, 0)
    return int(_user32.GetSystemMetrics(0)), int(_user32.GetSystemMetrics(1))


def _map_point(x: int, y: int, frame_w: int, frame_h: int) -> tuple[int, int]:
    sw, sh = screen_size()
    if frame_w <= 0 or frame_h <= 0 or sw <= 0 or sh <= 0:
        raise ValueError("屏幕或截图尺寸无效")
    sx = int(round(x * sw / frame_w))
    sy = int(round(y * sh / frame_h))
    return (max(0, min(sw - 1, sx)), max(0, min(sh - 1, sy)))


def map_to_screen(x: int, y: int, frame_w: int, frame_h: int) -> tuple[int, int]:
    """把截图坐标换算成主屏物理像素坐标。"""
    return _map_point(x, y, frame_w, frame_h)


# ======================
# 按键 / 文本 / 鼠标
# ======================
def _parse_key(combo: str) -> tuple[list[int], int]:
    """把 Ctrl+L / Enter 之类解析成 (修饰键 VK 列表, 主键 VK)；非法抛 ValueError。"""
    raw = re.sub(r"\s+", "", str(combo or "")).lower()
    if not raw:
        raise ValueError("key 为空")
    parts = raw.replace("+", " ").split()
    if len(parts) == 1 and "+" in raw:
        parts = raw.split("+")
    main = parts[-1]
    mods: list[int] = []
    for mod in parts[:-1]:
        if mod in ("win", "cmd", "meta", "alt"):
            raise ValueError(f"不允许的修饰键 {mod}")
        if mod not in _MODIFIERS:
            raise ValueError(f"未知修饰键 {mod}")
        if _MODIFIERS[mod] not in mods:
            mods.append(_MODIFIERS[mod])
    if main in _NAMED_KEYS:
        vk = _NAMED_KEYS[main]
        if 0x11 in mods and main not in ("tab",):
            raise ValueError(f"不支持 Ctrl+{main}")
        if 0x10 in mods and main not in _NAMED_KEYS:
            raise ValueError(f"不支持 Shift+{main}")
        return mods, vk
    if len(main) == 1 and main.isalnum():
        vk = ord(main.upper())
        if 0x11 in mods and main not in _ALLOWED_CTRL:
            raise ValueError(f"不允许 Ctrl+{main.upper()}")
        return mods, vk
    raise ValueError(f"不支持的按键 {combo!r}")


def press_key(combo: str) -> None:
    mods, vk = _parse_key(combo)
    flags = 0x0001 if vk in _EXTENDED else 0
    for mod in mods:
        _user32.keybd_event(mod, 0, 0, 0)
        time.sleep(0.02)
    _user32.keybd_event(vk, 0, flags, 0)
    time.sleep(0.035)
    _user32.keybd_event(vk, 0, flags | 0x0002, 0)
    for mod in reversed(mods):
        _user32.keybd_event(mod, 0, 0x0002, 0)
        time.sleep(0.02)
    time.sleep(0.08)


def _open_clipboard() -> bool:
    for _ in range(12):
        if _user32.OpenClipboard(None):
            return True
        time.sleep(0.03)
    return False


def get_clipboard_text() -> str | None:
    if not IS_WINDOWS or not _open_clipboard():
        return None
    try:
        h = _user32.GetClipboardData(13)  # CF_UNICODETEXT
        if not h:
            return None
        ptr = _kernel32.GlobalLock(h)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            _kernel32.GlobalUnlock(h)
    finally:
        _user32.CloseClipboard()


def set_clipboard_text(text: str) -> bool:
    if not IS_WINDOWS or not _open_clipboard():
        return False
    try:
        _user32.EmptyClipboard()
        buf = ctypes.create_unicode_buffer(text)
        size = ctypes.sizeof(buf)
        handle = _kernel32.GlobalAlloc(0x0002, size)  # GMEM_MOVEABLE
        if not handle:
            return False
        ptr = _kernel32.GlobalLock(handle)
        if not ptr:
            return False
        try:
            ctypes.memmove(ptr, buf, size)
        finally:
            _kernel32.GlobalUnlock(handle)
        _user32.SetClipboardData(13, handle)
        return True
    finally:
        _user32.CloseClipboard()


def type_text(text: str) -> None:
    """用剪贴板粘贴输入任意文字（中文稳定）；结束后尽量还原原剪贴板文本。"""
    prev = get_clipboard_text()
    if not set_clipboard_text(text):
        raise RuntimeError("写剪贴板失败")
    time.sleep(0.06)
    press_key("ctrl+v")
    time.sleep(0.32)
    if prev is not None and prev != text:
        set_clipboard_text(prev)


def click_screen(sx: int, sy: int, button: str = "click") -> None:
    """在物理屏幕坐标 (sx, sy) 真实点击（D2 候选落点/坐标兜底共用）。"""
    _user32.SetCursorPos(int(sx), int(sy))
    time.sleep(0.03)
    down, up = _MOUSE_FLAGS[button]
    times = 2 if button == "double_click" else 1
    for _ in range(times):
        _user32.mouse_event(down, 0, 0, 0, 0)
        time.sleep(0.025)
        _user32.mouse_event(up, 0, 0, 0, 0)
        time.sleep(0.06)
    time.sleep(0.12)


def _click_at(x: int, y: int, frame_w: int, frame_h: int, button: str = "click") -> None:
    sx, sy = _map_point(x, y, frame_w, frame_h)
    click_screen(sx, sy, button)


def _scroll(direction: str, amount: int, x: int | None, y: int | None,
            frame_w: int, frame_h: int) -> None:
    if x is not None and y is not None:
        sx, sy = _map_point(x, y, frame_w, frame_h)
    else:
        sw, sh = screen_size()
        sx, sy = sw // 2, sh // 2
    _user32.SetCursorPos(sx, sy)
    time.sleep(0.03)
    delta = int(amount) * 120 * (-1 if direction == "down" else 1)
    _user32.mouse_event(0x0800, 0, 0, ctypes.c_uint32(delta & 0xFFFFFFFF).value, 0)
    time.sleep(0.15)


# ======================
# 步骤校验与执行
# ======================
def normalize_steps(raw, frame_w: int, frame_h: int, max_steps: int = _MAX_STEPS) -> tuple[list[dict], str]:
    """校验并规范 steps；非法步骤丢弃，返回 (可用步骤, 被丢弃原因串)。"""
    if not isinstance(raw, list):
        return [], "steps 不是列表"
    steps: list[dict] = []
    dropped: list[str] = []
    for idx, item in enumerate(raw[:max_steps], 1):
        if not isinstance(item, dict):
            dropped.append(f"第{idx}步不是对象")
            continue
        action = str(item.get("action") or "").strip().lower()
        arg = item.get("arg")
        if arg is None:
            # 兼容结构化字段写法
            if action in ("click", "double_click", "right_click"):
                arg = f"{item.get('x', '')},{item.get('y', '')}"
            elif action == "type":
                arg = item.get("text")
            elif action == "key":
                arg = item.get("key")
            elif action == "scroll":
                arg = f"{item.get('direction') or 'down'} {item.get('amount') or 3}"
            elif action == "wait":
                arg = item.get("ms")
            else:
                arg = ""
        arg = "" if arg is None else str(arg).strip()

        try:
            if action in ("click", "double_click", "right_click"):
                nums = [int(v) for v in re.split(r"[,\s]+", arg) if v != ""]
                if len(nums) < 2:
                    raise ValueError("需要「x,y」坐标")
                x, y = nums[0], nums[1]
                if not (0 <= x < frame_w and 0 <= y < frame_h):
                    raise ValueError(f"坐标({x},{y})超出截图 {frame_w}x{frame_h}")
                steps.append({"action": action, "x": x, "y": y})
            elif action == "type":
                text = arg.replace("\r", "")
                if not text:
                    raise ValueError("text 为空")
                if len(text) > _MAX_TEXT:
                    raise ValueError("text 超过 300 字")
                steps.append({"action": "type", "text": text})
            elif action == "key":
                _parse_key(arg)  # 校验
                steps.append({"action": "key", "key": arg})
            elif action == "scroll":
                parts = [p for p in re.split(r"[,\s]+", arg) if p != ""]
                direction = "down"
                amount = 3
                if parts and parts[0].lower() in ("up", "down"):
                    direction = parts[0].lower()
                    parts = parts[1:]
                if parts:
                    amount = int(parts[0])
                amount = max(1, min(10, amount))
                steps.append({"action": "scroll", "direction": direction, "amount": amount})
            elif action == "wait":
                m = re.search(r"\d+", arg)
                ms = max(50, min(3000, int(m.group(0)) if m else 300))
                steps.append({"action": "wait", "ms": ms})
            else:
                raise ValueError(f"不支持的动作 {action!r}")
        except Exception as exc:  # noqa: BLE001
            dropped.append(f"第{idx}步({action})：{exc}")
    return steps, "；".join(dropped)


def run_steps(steps: list[dict], frame_w: int, frame_h: int) -> tuple[bool, str]:
    """执行已规范的步骤；返回 (是否全部成功, 失败原因)。"""
    if not IS_WINDOWS:
        return False, "仅支持 Windows 桌面"
    if not steps:
        return False, "没有可执行的步骤"
    for idx, step in enumerate(steps, 1):
        action = step.get("action")
        try:
            if action in ("click", "double_click", "right_click"):
                _click_at(step["x"], step["y"], frame_w, frame_h, action)
            elif action == "type":
                type_text(step["text"])
            elif action == "key":
                press_key(step["key"])
            elif action == "scroll":
                _scroll(step["direction"], step["amount"], step.get("x"), step.get("y"), frame_w, frame_h)
            elif action == "wait":
                time.sleep(step["ms"] / 1000.0)
            else:
                return False, f"第{idx}步动作不支持：{action}"
        except Exception as exc:  # noqa: BLE001
            return False, f"第{idx}步 {action} 失败：{exc}"
    return True, ""
