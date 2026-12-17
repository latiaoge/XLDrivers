# -*- coding: utf-8 -*-
"""最新屏幕帧缓存：Electron 主进程把主屏缩略图 POST 到 /api/screen/frame。

只存内存、不落盘、不写日志；超过 max_age 秒未更新视为「无屏幕」。
"""

from __future__ import annotations

import threading
import time

# 单帧上限约 8MB（1280x720 JPEG 通常几十~两百 KB，留足余量）
_MAX_IMAGE_CHARS = 8 * 1024 * 1024

_LOCK = threading.Lock()
_LATEST: dict = {"image": "", "width": 0, "height": 0, "ts": 0.0}


def set_frame(image: str, width: int = 0, height: int = 0) -> None:
    if not isinstance(image, str) or not image:
        raise ValueError("image 为空")
    if len(image) > _MAX_IMAGE_CHARS:
        raise ValueError("image 过大")
    with _LOCK:
        _LATEST.update(
            image=image,
            width=int(width or 0),
            height=int(height or 0),
            ts=time.time(),
        )


def latest(max_age: float = 10.0) -> dict | None:
    """返回最新帧（image / width / height / ts）；为空或超过 max_age 秒未更新返回 None。"""
    with _LOCK:
        if not _LATEST["image"]:
            return None
        if max_age > 0 and (time.time() - _LATEST["ts"]) > max_age:
            return None
        return dict(_LATEST)


def status(max_age: float = 10.0) -> dict:
    with _LOCK:
        has = bool(_LATEST["image"])
        age = round(time.time() - _LATEST["ts"], 1) if has else None
        return {
            "fresh": has and age is not None and age <= max_age,
            "age": age,
            "width": _LATEST["width"],
            "height": _LATEST["height"],
        }
