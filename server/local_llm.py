# -*- coding: utf-8 -*-
"""局域网快脑客户端：调 Ollama /api/chat 的 qwen3.5:9b（文本/视觉 + JSON 输出）。

配置：config/config.json -> "local_llm"
  api_base / api_key / language_model / vision_model / timeout / keep_alive

实测要点（本机 Ollama）：
  - 必须 think:false，否则思考过程吃光 num_predict、content 为空；
  - format（JSON Schema）可用；
  - keep_alive:"30m" + 启动预热，避免首调 ~9s 冷加载；
  - 超时/网络/解析失败统一抛 LocalLLMError，由调用方（brain_router）回落 WorkBuddy CLI。
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path

import requests

PROJECT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT / "config" / "config.json"

_DEFAULT_TIMEOUT = 8.0
_DEFAULT_KEEP_ALIVE = "30m"
_CFG: dict | None = None
_LOCK = threading.Lock()
_WARM = False


class LocalLLMError(RuntimeError):
    """快脑调用失败（未配置 / 网络 / 超时 / 非 JSON）。"""


def resolve_config() -> dict:
    global _CFG
    if _CFG is not None:
        return _CFG
    cfg = {}
    try:
        if CONFIG_PATH.is_file():
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                cfg = (json.load(f) or {}).get("local_llm") or {}
    except Exception as exc:  # noqa: BLE001
        print(f"[local_llm] 读取 {CONFIG_PATH} 失败，快脑视为未启用：{exc}", flush=True)
        cfg = {}
    _CFG = {
        "api_base": str(cfg.get("api_base") or "").strip(),
        "api_key": str(cfg.get("api_key") or "").strip(),
        "language_model": str(cfg.get("language_model") or "").strip(),
        "vision_model": str(cfg.get("vision_model") or "").strip(),
        "timeout": float(cfg.get("timeout") or _DEFAULT_TIMEOUT),
        "keep_alive": str(cfg.get("keep_alive") or _DEFAULT_KEEP_ALIVE),
    }
    return _CFG


def is_enabled() -> bool:
    cfg = resolve_config()
    return bool(cfg["api_base"] and (cfg["language_model"] or cfg["vision_model"]))


def backend_name() -> str:
    cfg = resolve_config()
    if not is_enabled():
        return ""
    return "local-llm:" + (cfg["vision_model"] or cfg["language_model"])


def status() -> dict:
    cfg = resolve_config()
    return {
        "enabled": is_enabled(),
        "model": (cfg["vision_model"] or cfg["language_model"]) if is_enabled() else "",
        "warm": _WARM,
    }


def _headers(cfg: dict) -> dict:
    headers = {"Content-Type": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    return headers


def _parse_json(content: str) -> dict:
    text = (content or "").strip()
    # 少数情况模型会把 JSON 包在 ```json 代码块里
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fenced:
        text = fenced.group(1)
    try:
        data = json.loads(text)
    except Exception:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise LocalLLMError("快脑返回非 JSON")
        try:
            data = json.loads(text[start:end + 1])
        except Exception as exc:  # noqa: BLE001
            raise LocalLLMError(f"快脑返回 JSON 解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise LocalLLMError("快脑返回的不是 JSON 对象")
    return data


def chat_json(text: str, system: str = "", image_b64: str | None = None,
              schema: dict | None = None, model: str | None = None) -> dict:
    """调一次快脑，返回 JSON 对象；超时/网络/解析失败抛 LocalLLMError。"""
    cfg = resolve_config()
    if not is_enabled():
        raise LocalLLMError("local_llm 未配置")
    use_model = (model or "").strip() or (
        cfg["vision_model"] if image_b64 else cfg["language_model"]
    ) or cfg["language_model"] or cfg["vision_model"]

    messages: list[dict] = []
    if system:
        messages.append({"role": "system", "content": system})
    user_msg: dict = {"role": "user", "content": text}
    if image_b64:
        user_msg["images"] = [image_b64]
    messages.append(user_msg)

    payload: dict = {
        "model": use_model,
        "messages": messages,
        "stream": False,
        "think": False,
        "keep_alive": cfg["keep_alive"],
        "options": {"temperature": 0.2, "num_predict": 256},
    }
    if schema:
        payload["format"] = schema

    t0 = time.monotonic()
    try:
        resp = requests.post(
            cfg["api_base"], json=payload, headers=_headers(cfg),
            timeout=(min(3.0, cfg["timeout"]), cfg["timeout"]),
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.Timeout as exc:
        raise LocalLLMError(f"快脑超时（{cfg['timeout']:g}s）") from exc
    except Exception as exc:  # noqa: BLE001
        raise LocalLLMError(f"快脑不可达：{exc}") from exc

    content = ""
    if isinstance(data, dict):
        content = str((data.get("message") or {}).get("content") or "")
    parsed = _parse_json(content)
    print(
        f"[local_llm] model={use_model} image={'yes' if image_b64 else 'no'} "
        f"cost={time.monotonic() - t0:.2f}s",
        flush=True,
    )
    return parsed


def warmup() -> bool:
    """启动预热：加载模型进显存并续 keep_alive；失败只记日志返回 False，不抛。"""
    global _WARM
    cfg = resolve_config()
    if not is_enabled():
        return False
    model = cfg["language_model"] or cfg["vision_model"]
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "hi"}],
        "stream": False,
        "think": False,
        "keep_alive": cfg["keep_alive"],
        "options": {"num_predict": 1},
    }
    t0 = time.monotonic()
    try:
        with _LOCK:
            resp = requests.post(
                cfg["api_base"], json=payload, headers=_headers(cfg),
                timeout=(min(3.0, cfg["timeout"]), max(60.0, cfg["timeout"])),
            )
            resp.raise_for_status()
        _WARM = True
        print(f"[local_llm] warmup ok model={model} cost={time.monotonic() - t0:.2f}s", flush=True)
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"[local_llm] warmup 失败（后续请求会自动回落 CLI）：{exc}", flush=True)
        return False
