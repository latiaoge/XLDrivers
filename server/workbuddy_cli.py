# -*- coding: utf-8 -*-
"""直连本机 WorkBuddy CLI 的对话大脑。

调用方式参照 workbuddy_api_skill.py：用 WorkBuddy 官方 CLI（codebuddy -p）的
stream-json 输出，把 WorkBuddy 当成数字人的对话/任务大脑，不再经过任何主控或桥接服务。
  - 用户原话作为 -p 的任务描述直接交给 CLI（带 -y 允许工具，可读写文件/跑命令）
  - 中间说明（工具调用前的"我先看看……"）产出 progress 事件，只打日志不念
  - 最终交付文本产出一次 text 事件（最后一次工具调用后的全部文本），由 chat.py 摘要后念
  - tool_use / tool_result 只作为过程日志（打印到控制台），不念、不上字幕
  - result 为终态：错误则抛出；没有最终文本时用 result 文本兜底

配置：config/config.json -> "workbuddy_api"
  api_key（必填）、cli_path、node_path、model、internet_env、workdir、timeout、session_id
API Key 只在子进程环境变量里临时注入，不写全局环境变量、不落日志。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT / "config" / "config.json"

_DEFAULT_MODEL = "auto"
_DEFAULT_INTERNET_ENV = "internal"
_DEFAULT_TIMEOUT = 600

_CFG: dict | None = None


def resolve_config() -> dict:
    """读取 config/config.json 的 workbuddy_api 段并合并内置默认值（带全局缓存）。"""
    global _CFG
    if _CFG is not None:
        return _CFG

    cfg = {}
    try:
        if CONFIG_PATH.is_file():
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = (json.load(f) or {}).get("workbuddy_api") or {}
    except Exception as exc:  # noqa: BLE001
        print(f"[workbuddy] 读取 {CONFIG_PATH} 失败，走内置默认值：{exc}", flush=True)

    _CFG = {
        "api_key": str(cfg.get("api_key") or "").strip(),
        "cli_path": str(cfg.get("cli_path") or "").strip(),
        "node_path": str(cfg.get("node_path") or "").strip(),
        "model": str(cfg.get("model") or _DEFAULT_MODEL).strip(),
        "internet_env": str(cfg.get("internet_env") or _DEFAULT_INTERNET_ENV).strip(),
        "workdir": str(cfg.get("workdir") or "").strip(),
        "timeout": int(cfg.get("timeout") or _DEFAULT_TIMEOUT),
        "session_id": str(cfg.get("session_id") or "").strip(),
    }
    return _CFG


def backend_name() -> str:
    """当前对话后端，供 /api/health 展示；start-desktop.bat 靠其中的 workbuddy 字样认出新服务。"""
    cfg = resolve_config()
    return "workbuddy-cli:" + (_normalize_model(cfg["model"]) or _DEFAULT_MODEL)


# ======================
# 路径探测：CLI 与 node
# ======================
def _autodetect_cli() -> str:
    """扫描 %LOCALAPPDATA%/Programs/WorkBuddy/versions/* 取版本号最高的 CLI。"""
    local = os.environ.get("LOCALAPPDATA") or os.path.expanduser(r"~\AppData\Local")
    base = os.path.join(local, "Programs", "WorkBuddy", "versions")
    best = None
    try:
        names = os.listdir(base)
    except Exception:  # noqa: BLE001
        return ""
    for name in names:
        p = os.path.join(base, name, "resources", "app.asar.unpacked", "cli", "bin", "codebuddy")
        if os.path.isfile(p):
            key = tuple(int(x) for x in re.findall(r"\d+", name)) or (0,)
            if best is None or key > best[0]:
                best = (key, p)
    return best[1] if best else ""


def _autodetect_node() -> str:
    """扫描 WorkBuddy 自带 node（服务进程 PATH 里通常没有 node）。"""
    home = os.path.expanduser("~")
    base = os.path.join(home, ".workbuddy", "binaries", "node", "versions")
    best = None
    try:
        names = os.listdir(base)
    except Exception:  # noqa: BLE001
        return ""
    for name in names:
        p = os.path.join(base, name, "node.exe")
        if os.path.isfile(p):
            key = tuple(int(x) for x in re.findall(r"\d+", name)) or (0,)
            if best is None or key > best[0]:
                best = (key, p)
    return best[1] if best else ""


def _resolve_node(cfg_node: str) -> str:
    if cfg_node and os.path.isfile(cfg_node):
        return cfg_node
    import shutil

    found = shutil.which("node")
    if found:
        return found
    for cand in (r"C:\Program Files\nodejs\node.exe", r"C:\Program Files (x86)\nodejs\node.exe"):
        if os.path.isfile(cand):
            return cand
    return _autodetect_node()


def _normalize_model(name: str) -> str:
    """模型 id 归一化：去空格转小写（CLI 带空格/大写会 400）。"""
    return re.sub(r"\s+", "", str(name or "")).strip().lower()


def _one_line(text, limit: int = 120) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    return s if len(s) <= limit else s[:limit] + "…"


def _brief_tool_input(data) -> str:
    if isinstance(data, dict):
        for k in ("file_path", "path", "command", "cmd", "pattern", "query",
                  "url", "prompt", "description"):
            v = data.get(k)
            if isinstance(v, str) and v.strip():
                return _one_line(v, 100)
        return _one_line(json.dumps(data, ensure_ascii=False), 100)
    return _one_line(data, 100)


def _tool_result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict):
                if c.get("type") == "text":
                    parts.append(str(c.get("text") or ""))
                elif c.get("type") == "tool_result":
                    parts.append(_tool_result_text(c.get("content")))
        return "\n".join(p for p in parts if p)
    if isinstance(content, dict):
        return str(content.get("text") or content.get("content") or "")
    return str(content or "")


async def run(prompt: str, session_id: str = "", model: str | None = None):
    """执行一次 WorkBuddy CLI 任务，异步产出事件：

      {"type": "session", "session_id": "..."}   CLI 分配的会话号（续接对话用）
      {"type": "log", "text": "..."}             工具调用/结果等过程日志
      {"type": "progress", "text": "..."}        工具调用之间的中间说明（不念）
      {"type": "text", "text": "..."}            最终交付文本（一次，由 chat.py 摘要后念）
    """
    cfg = resolve_config()
    if not cfg["api_key"]:
        raise RuntimeError(
            "还没配置 WorkBuddy API Key：请在 config/config.json 的 workbuddy_api.api_key 填写后重启服务。"
        )
    cli = cfg["cli_path"] if cfg["cli_path"] and os.path.isfile(cfg["cli_path"]) else _autodetect_cli()
    if not cli:
        raise RuntimeError(
            "找不到 WorkBuddy CLI（codebuddy），请在 config/config.json 的 workbuddy_api.cli_path 配置。"
        )
    node = _resolve_node(cfg["node_path"])
    if not node:
        raise RuntimeError(
            "找不到 node 可执行文件，请在 config/config.json 的 workbuddy_api.node_path 配置。"
        )

    workdir = cfg["workdir"] or os.path.join(tempfile.gettempdir(), "xldrivers_workbuddy")
    os.makedirs(workdir, exist_ok=True)

    use_model = _normalize_model(model) or _normalize_model(cfg["model"]) or _DEFAULT_MODEL
    args = [
        node, cli, "-p", str(prompt),
        "--output-format", "stream-json", "--model", use_model,
        "-y", "--add-dir", workdir,
    ]
    sid = str(session_id or cfg["session_id"] or "").strip()
    if sid:
        args += ["--session-id", sid]

    env = os.environ.copy()
    # 父进程若来自 WorkBuddy 运行时会带这两个开关，让 CLI 忽略 CODEBUDDY_API_KEY
    env.pop("CODEBUDDY_API_KEY_DISABLED", None)
    env.pop("CODEBUDDY_API_KEY_HELPER_DISABLED", None)
    env["CODEBUDDY_API_KEY"] = cfg["api_key"]
    env["CODEBUDDY_INTERNET_ENVIRONMENT"] = cfg["internet_env"]
    # 桌面端精简 CLI 目录只有 lite-wb 产物，独立调用必须带上这个开关
    env["CODEBUDDY_FORCE_LITE_WB_BUNDLE"] = "1"

    timeout = max(10, int(cfg["timeout"]))
    print(f"[workbuddy] run model={use_model} workdir={workdir} session={sid or '(new)'}", flush=True)

    proc = await asyncio.create_subprocess_exec(
        *args, cwd=workdir, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        limit=16 * 1024 * 1024,
    )
    err_lines: list[str] = []

    async def _drain_stderr() -> None:
        try:
            while True:
                raw = await proc.stderr.readline()
                if not raw:
                    break
                err_lines.append(raw.decode("utf-8", "replace"))
                if len(err_lines) > 50:
                    del err_lines[:-50]
        except Exception:  # noqa: BLE001
            pass

    stderr_task = asyncio.create_task(_drain_stderr())

    timed_out = False

    async def _watchdog() -> None:
        nonlocal timed_out
        await asyncio.sleep(timeout)
        timed_out = True
        try:
            proc.kill()
        except ProcessLookupError:
            pass

    watch_task = asyncio.create_task(_watchdog())

    got_text = False
    pending_text = ""
    final_text = ""
    result_text = ""
    result_error = ""
    got_sid = sid
    tool_names: dict[str, str] = {}

    def flush_progress():
        """工具调用之前的中间说明：只当作 progress 产出，不当作最终交付。"""
        nonlocal pending_text
        text = pending_text.strip()
        pending_text = ""
        return {"type": "progress", "text": text} if text else None

    try:
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(ev, dict):
                continue
            etype = ev.get("type")

            if etype == "system" and ev.get("subtype") == "init":
                new_sid = str(ev.get("session_id") or ev.get("sessionId") or "").strip()
                if new_sid and new_sid != got_sid:
                    got_sid = new_sid
                    yield {"type": "session", "session_id": got_sid}

            elif etype == "assistant":
                msg = ev.get("message") or {}
                for block in (msg.get("content") or []):
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "tool_use":
                        progress = flush_progress()
                        if progress:
                            yield progress
                        name = str(block.get("name") or "工具")
                        tid = str(block.get("id") or "")
                        if tid:
                            tool_names[tid] = name
                        brief = _brief_tool_input(block.get("input"))
                        yield {"type": "log", "text": f"调用 {name}：{brief}" if brief else f"调用 {name}",
                               "tool": name}
                    elif btype == "text":
                        text = str(block.get("text") or "")
                        if text.strip():
                            pending_text += text

            elif etype == "user":
                msg = ev.get("message") or {}
                content = msg.get("content")
                blocks = content if isinstance(content, list) else [content]
                for block in blocks:
                    if not isinstance(block, dict) or block.get("type") != "tool_result":
                        continue
                    name = tool_names.get(str(block.get("tool_use_id") or ""), "工具")
                    brief = _one_line(_tool_result_text(block.get("content")), 120)
                    flag = "失败" if block.get("is_error") else "完成"
                    yield {"type": "log", "text": f"{name} {flag}：{brief}" if brief else f"{name} {flag}"}

            elif etype == "result":
                result_text = str(ev.get("result") if ev.get("result") is not None else "").strip()
                final_text = pending_text.strip() or result_text
                pending_text = ""
                new_sid = str(ev.get("session_id") or ev.get("sessionId") or "").strip()
                if new_sid and new_sid != got_sid:
                    got_sid = new_sid
                    yield {"type": "session", "session_id": got_sid}
                if ev.get("is_error") or ev.get("subtype") not in (None, "", "success"):
                    result_error = (
                        f"WorkBuddy 返回错误（{ev.get('subtype') or 'error'}）：{result_text[-300:]}"
                    )

        try:
            await asyncio.wait_for(proc.wait(), timeout=10)
        except Exception:  # noqa: BLE001
            pass
    finally:
        watch_task.cancel()
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except Exception:  # noqa: BLE001
                pass
        try:
            await stderr_task
        except Exception:  # noqa: BLE001
            pass

    if timed_out:
        raise RuntimeError(f"WorkBuddy 执行超时（{timeout} 秒），已中断。")
    if result_error:
        raise RuntimeError(result_error)
    if not got_text and final_text:
        yield {"type": "text", "text": final_text}
        got_text = True
    stderr = "".join(err_lines).strip()
    if not got_text:
        if proc.returncode != 0:
            blob = (stderr or result_text)[-300:]
            if "Authentication required" in blob or "401" in blob:
                raise RuntimeError("WorkBuddy CLI 认证失败（API Key 无效或账号未开通 CLI 访问）。")
            raise RuntimeError(f"WorkBuddy CLI 执行失败（退出码 {proc.returncode}）：{blob or '无输出'}")
        raise RuntimeError("WorkBuddy 没有返回任何文字：" + (stderr[-200:] or "无输出"))
