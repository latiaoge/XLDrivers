# -*- coding: utf-8 -*-
"""本机软件目录：服务启动时扫描一次，按口语名字直接启动已装软件。

背景：「打开 XX 软件」原来看屏点桌面图标，单击只会选中不会打开、候选/ASR 都不稳。
这里在服务启动时（后台线程）扫描本机可启动应用，用户说「打开钉钉 / 启动 ps」时
直接 ShellExecute 启动对应快捷方式/exe，不再走看屏点击。

来源：
  - 开始菜单快捷方式（当前用户 + 公共）：.lnk
  - 桌面快捷方式（当前用户 + 公共）：.lnk（如 Photoshop / 钉钉只在桌面有快捷方式）
  - 注册表卸载项（HKLM / WOW6432Node / HKCU）里 DisplayIcon 指向真实 exe 的条目
  - Get-StartApps（系统/商店应用，如计算器、设置）
匹配：名字规范化 + 常用别名（ps / 钉钉 / vscode…）+ 包含关系 + 模糊兜底；拿不准返回 None，
交回原有路由流程。非 Windows 自动跳过，不影响其它功能。
"""

from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
import sys
import threading

IS_WINDOWS = sys.platform == "win32"
if IS_WINDOWS:
    import winreg

_LOCK = threading.RLock()
_CATALOG: list[dict] = []
_ALIAS_MAP: dict[str, list[int]] = {}
_LOADED = False

_SOURCE_RANK = {"startmenu": 4, "desktop": 3, "registry": 2, "startapps": 1}

# 扫描根目录：(来源标记, 路径模板)
_SHORTCUT_DIRS = (
    ("startmenu", r"%APPDATA%\Microsoft\Windows\Start Menu\Programs"),
    ("startmenu", r"%ProgramData%\Microsoft\Windows\Start Menu\Programs"),
    ("desktop", r"%USERPROFILE%\Desktop"),
    ("desktop", r"%PUBLIC%\Desktop"),
)

# 不是「可打开的软件」的快捷方式：卸载/帮助/官网/更新之类
_SKIP_NAME_RE = re.compile(
    r"(卸载|uninstall|release\s*notes|faq|homepage|manual|readme|module\s*docs|"
    r"manager|help|帮助|官网|安全模式|检查更新|产品更新|更新程序|产品中心|产品管理|"
    r"readme|whatsnew|command\s*manual|configuration|website|release|修复工具|"
    r"documents?|教程)",
    re.I,
)

# 口语别名：键是判断归属用的关键词（规范化后），值是用户可能说的名字
_ALIAS_GROUPS: dict[str, tuple[str, ...]] = {
    "photoshop": ("ps", "photoshop", "pscc", "ps软件"),
    "visualstudiocode": ("vscode", "vscode", "vs studio", "vs code", "code", "vs"),
    "钉钉": ("钉钉", "dingtalk", "dingding", "丁丁"),
    "微信": ("微信", "wechat", "weixin", "威信"),
    "企业微信": ("企业微信", "wxwork", "wecom"),
    "googlechrome": ("chrome", "googlechrome", "谷歌浏览器", "谷歌"),
    "microsoftedge": ("edge", "msedge", "microsoftedge"),
    "firefox": ("firefox", "火狐", "火狐浏览器"),
    "豆包": ("豆包", "doubao"),
    "比特浏览器": ("比特浏览器", "bitbrowser"),
    "绿联云": ("绿联云", "绿联", "ugreen"),
    "workbuddy": ("workbuddy", "wb"),
    "cherrystudio": ("cherrystudio", "cherry"),
    "v2rayn": ("v2rayn", "v2ray"),
    "mobaxterm": ("mobaxterm", "moba"),
    "360压缩": ("360压缩", "360zip"),
    "libreoffice": ("libreoffice", "libre"),
    "金山pdf": ("金山pdf", "金山"),
    "向日葵": ("向日葵", "sunlogin", "awesun"),
    "rustdesk": ("rustdesk",),
    "qoderwake": ("qoderwake", "qoder"),
    "cpolar": ("cpolar",),
    "xpra": ("xpra",),
    "记事本": ("记事本", "notepad"),
    "计算器": ("计算器", "calculator"),
    "画图": ("画图", "mspaint"),
    "命令提示符": ("命令提示符", "cmd", "命令行"),
    "任务管理器": ("任务管理器", "taskmgr"),
    "文件资源管理器": ("资源管理器", "文件资源管理器", "explorer"),
    "控制面板": ("控制面板", "controlpanel"),
    "设置": ("设置", "settings"),
    "wps": ("wps", "wps文字", "wpsoffice"),
    "网易云音乐": ("网易云音乐", "网易云"),
    "抖音": ("抖音", "douyin"),
    "腾讯会议": ("腾讯会议", "wemeet"),
    "飞书": ("飞书", "feishu", "lark"),
    "剪映": ("剪映", "jianying"),
}


def _norm(text: str) -> str:
    """规范化：转小写并去掉空格/标点/括号等，便于口语匹配。"""
    s = (text or "").lower()
    return re.sub(r"[\s\u3000_\-·.,，。/\\()（）\[\]【】\"'“”‘’:：]+", "", s)


def _scan_shortcuts() -> list[dict]:
    out: list[dict] = []
    for source, raw in _SHORTCUT_DIRS:
        base = os.path.expandvars(raw)
        if not os.path.isdir(base):
            continue
        for root, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d.lower() != "startup"]
            for fn in files:
                if not fn.lower().endswith(".lnk"):
                    continue
                name = re.sub(r"\s*[-_]\s*快捷方式$", "", os.path.splitext(fn)[0]).strip()
                if not name or _SKIP_NAME_RE.search(name):
                    continue
                out.append({
                    "name": name,
                    "kind": "shortcut",
                    "target": os.path.join(root, fn),
                    "source": source,
                })
    return out


def _clean_icon_path(value: str) -> str:
    s = (value or "").strip()
    m = re.match(r'^"([^"]+)"', s)
    if m:
        return m.group(1)
    return re.sub(r",\s*-?\d+$", "", s).strip().strip('"')


def _scan_registry() -> list[dict]:
    if not IS_WINDOWS:
        return []
    out: list[dict] = []
    views = (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    for hive, path in views:
        try:
            key = winreg.OpenKey(hive, path)
        except OSError:
            continue
        try:
            index = 0
            while True:
                try:
                    sub = winreg.EnumKey(key, index)
                except OSError:
                    break
                index += 1
                try:
                    sk = winreg.OpenKey(key, sub)
                except OSError:
                    continue
                try:
                    name = str(winreg.QueryValueEx(sk, "DisplayName")[0]).strip()
                    try:
                        if winreg.QueryValueEx(sk, "SystemComponent")[0]:
                            continue
                    except OSError:
                        pass
                    try:
                        icon = str(winreg.QueryValueEx(sk, "DisplayIcon")[0])
                    except OSError:
                        icon = ""
                except OSError:
                    continue
                finally:
                    winreg.CloseKey(sk)
                if not name or _SKIP_NAME_RE.search(name):
                    continue
                exe = _clean_icon_path(icon)
                if not exe.lower().endswith(".exe") or not os.path.isfile(exe):
                    continue
                base = os.path.basename(exe).lower()
                if any(k in base for k in ("uninst", "setup", "update", "repair", "msiexec")):
                    continue
                out.append({"name": name, "kind": "exe", "target": exe, "source": "registry"})
        finally:
            winreg.CloseKey(key)
    return out


def _scan_start_apps() -> list[dict]:
    """Get-StartApps：覆盖系统/商店应用（计算器、设置、任务管理器等）。"""
    if not IS_WINDOWS:
        return []
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "$OutputEncoding = [Console]::OutputEncoding = [Text.Encoding]::UTF8; "
             "Get-StartApps | ConvertTo-Json -Compress"],
            capture_output=True, timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[apps] Get-StartApps 跳过：{exc}", flush=True)
        return []
    raw_out = proc.stdout or b""
    stdout = ""
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            stdout = raw_out.decode(enc)
            break
        except Exception:  # noqa: BLE001
            continue
    if proc.returncode != 0 or not stdout.strip():
        print(f"[apps] Get-StartApps 无结果 rc={proc.returncode}", flush=True)
        return []
    try:
        data = json.loads(stdout.lstrip("\ufeff"))
    except Exception:  # noqa: BLE001
        return []
    if isinstance(data, dict):
        data = [data]
    out: list[dict] = []
    for item in data or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or "").strip()
        app_id = str(item.get("AppID") or "").strip()
        if not name or not app_id or _SKIP_NAME_RE.search(name):
            continue
        if os.path.isfile(app_id):
            if app_id.lower().endswith((".exe", ".lnk")):
                out.append({"name": name, "kind": "exe", "target": app_id, "source": "startapps"})
            continue
        out.append({"name": name, "kind": "aumid", "target": app_id, "source": "startapps"})
    return out


def _aliases_for(name: str) -> set[str]:
    base = _norm(name)
    variants = {base}
    no_paren = re.sub(r"[（(][^（）()]*[）)]", "", name).strip()
    if no_paren:
        variants.add(_norm(no_paren))
    trimmed = re.sub(r"\s*\d+(?:\.\d+)*\s*$", "", no_paren or name).strip()
    if trimmed:
        variants.add(_norm(trimmed))
    first = re.split(r"[\s\-_]+", no_paren or name)[0].strip()
    if first and (_norm(first).isascii() is False or len(_norm(first)) >= 4):
        variants.add(_norm(first))
    aliases = {v for v in variants if v}
    for key, group in _ALIAS_GROUPS.items():
        k = _norm(key)
        if any(k == v or (len(k) >= 2 and k in v) for v in variants if v):
            for a in group:
                na = _norm(a)
                if na:
                    aliases.add(na)
    return aliases


def _build() -> None:
    global _LOADED
    with _LOCK:
        if _LOADED:
            return
        entries = _scan_shortcuts() + _scan_registry() + _scan_start_apps()
        merged: dict[str, dict] = {}
        for e in entries:
            k = _norm(e["name"])
            if not k:
                continue
            prev = merged.get(k)
            if prev is None or _SOURCE_RANK.get(e["source"], 0) > _SOURCE_RANK.get(prev["source"], 0):
                merged[k] = e
        catalog = list(merged.values())
        alias_map: dict[str, list[int]] = {}
        counts: dict[str, int] = {}
        for idx, e in enumerate(catalog):
            counts[e["source"]] = counts.get(e["source"], 0) + 1
            for a in _aliases_for(e["name"]):
                alias_map.setdefault(a, []).append(idx)
        _CATALOG[:] = catalog
        _ALIAS_MAP.clear()
        _ALIAS_MAP.update(alias_map)
        _LOADED = True
        detail = " / ".join(f"{k}={counts.get(k, 0)}" for k in ("startmenu", "desktop", "registry", "startapps"))
        print(f"[apps] 已扫描本机软件 {len(catalog)} 个（{detail}）", flush=True)


def warmup() -> None:
    """服务启动时后台调用：扫描本机软件目录。"""
    try:
        _build()
    except Exception as exc:  # noqa: BLE001
        print(f"[apps] 扫描失败（不影响其它功能）：{exc}", flush=True)


def ensure_loaded() -> None:
    global _LOADED
    if _LOADED:
        return
    try:
        _build()
    except Exception as exc:  # noqa: BLE001
        # 扫描失败不拖垮对话：记一笔，本次进程按「目录为空」处理（打开软件回落原流程）
        _LOADED = True
        print(f"[apps] 扫描失败（不影响其它功能）：{exc}", flush=True)


def names() -> list[str]:
    """已扫描到的软件显示名（调试/核对用）。"""
    ensure_loaded()
    with _LOCK:
        return [e["name"] for e in _CATALOG]


def _pick(catalog: list[dict], ids: list[int]) -> dict:
    # 同分优先「来源更正式、名字更短」（LibreOffice 优先于 LibreOffice Calc）
    return max((catalog[i] for i in ids), key=lambda e: (_SOURCE_RANK.get(e["source"], 0), -len(e["name"])))


# 泛指词：不是具体软件名，交回原流程（看屏操作/闲聊）
_GENERIC_QUERIES = {
    "浏览器", "网页", "网站", "软件", "程序", "应用", "工具", "助手", "播放器", "编辑器",
    "文件夹", "文件", "电脑", "桌面", "这个", "那个", "它", "窗口", "页面", "按钮",
}


def find_app(query: str) -> dict | None:
    """按口语名字在软件目录里匹配；拿不准/找不到返回 None。"""
    raw = (query or "").strip()
    if not raw:
        return None
    ensure_loaded()
    q = _norm(raw)
    q = re.sub(r"(软件|程序|应用|快捷方式|图标|app)$", "", q)
    q = re.sub(r"^(软件|程序|应用)", "", q)
    if not q or len(q) > 40 or q in _GENERIC_QUERIES:
        return None
    with _LOCK:
        catalog = list(_CATALOG)
        alias_map = dict(_ALIAS_MAP)
    if not catalog:
        return None
    if q in alias_map:
        return _pick(catalog, alias_map[q])

    raw_lower = raw.lower()
    best: dict | None = None
    best_score = 0.0
    for alias, ids in alias_map.items():
        if not alias:
            continue
        score = 0.0
        if alias in q:
            tiny_latin = alias.isascii() and len(alias) <= 3
            if not tiny_latin or re.search(
                r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9])", raw_lower
            ):
                score = len(alias) / max(len(q), 1)
        elif alias.startswith(q) or q in alias:
            # 反向包含（ASR 截断/说半截，如「photosho」「钉钉软」）：汉语 ≥2 字、英文 ≥4 字母才收
            enough = (len(q) >= 2 if not q.isascii() else len(q) >= 4)
            if enough and q in alias:
                score = (0.95 if alias.startswith(q) else 0.8) * len(q) / len(alias)
        if score > best_score:
            best_score = score
            best = _pick(catalog, ids)
    if best is not None and best_score >= 0.34:
        return best

    close = difflib.get_close_matches(q, list(alias_map.keys()), n=1, cutoff=0.82)
    if close:
        return _pick(catalog, alias_map[close[0]])
    return None


def launch(entry: dict) -> tuple[bool, str]:
    """启动目录里的软件；返回 (是否成功, 给数字人播报的一句话)。"""
    name = entry.get("name") or ""
    short = re.sub(r"\s*[（(][^（）()]*[）)]\s*$", "", name).strip() or name
    short = re.sub(r"[_\s-]+v?\d+(?:\.\d+)*$", "", short).strip() or short
    short = re.sub(r"_+", " ", short).strip()
    kind = entry.get("kind")
    target = entry.get("target") or ""
    try:
        if not IS_WINDOWS:
            return False, "仅支持 Windows 桌面。"
        if kind in ("shortcut", "exe"):
            os.startfile(target)  # type: ignore[attr-defined]
        elif kind == "aumid":
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            subprocess.Popen(
                ["explorer.exe", f"shell:AppsFolder\\{target}"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                close_fds=True, creationflags=flags,
            )
        else:
            return False, f"不知道怎么启动{short}。"
    except Exception as exc:  # noqa: BLE001
        print(f"[apps] 启动失败 {name!r} kind={kind} target={target[:100]!r}: {exc}", flush=True)
        return False, f"没能打开{short}。"
    print(f"[apps] 已启动 {name!r} kind={kind} target={target[:100]!r}", flush=True)
    return True, f"好的，已为您打开{short}。"
