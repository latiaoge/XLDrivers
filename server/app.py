"""XLDrivers Web：浏览器端推理 + 服务端只做 ASR / LLM / TTS。

没有 WebRTC：视频由浏览器自己用 ONNX Runtime Web 生成，服务端只负责：
  /api/asr       语音识别（Qwen-Audio-ASR）
  /api/chat      WorkBuddy CLI 对话 + TTS，SSE 推文本与 PCM
  /api/say       念一段现成的话（只做 TTS）
  /api/interrupt 打断本轮播报
其余是静态资源（模型、素材、前端页面）。

启动：
  python server/app.py            # 默认 127.0.0.1:7861
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import shutil
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path
from queue import Empty, Queue

from flask import Flask, Response, jsonify, request, send_from_directory

import app_catalog
import asr
import chat
import hotkey
import local_llm
import screen

# Windows 上 .mjs/.wasm 常被识别成 text/plain，模块和 wasm 流式编译都会失败。
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("application/wasm", ".wasm")
mimetypes.add_type("image/webp", ".webp")

PROJECT = Path(__file__).resolve().parent.parent
CLIENT_DIR = PROJECT / "client"
ASSETS_DIR = PROJECT / "assets"
MODELS_DIR = PROJECT / "models"

AVATAR = os.environ.get("XLDRIVERS_AVATAR", "model010-1080-short")
# 视觉模型可以和形象解耦：换形象时复用同一个通用口型模型，不必复制 20 MB 的 onnx
VISUAL_MODEL = os.environ.get("XLDRIVERS_VISUAL", AVATAR)
AVATAR_DIR = ASSETS_DIR / AVATAR
MAX_UPLOAD = 32 * 1024 * 1024

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD


class _QuietHotkeyPoll(logging.Filter):
    """桌面壳每 100ms 轮询 /api/hotkey，不往控制台刷访问日志（免得淹没对话/操作日志）。"""

    def filter(self, record: logging.LogRecord) -> bool:
        return "/api/hotkey" not in record.getMessage()


logging.getLogger("werkzeug").addFilter(_QuietHotkeyPoll())


@app.after_request
def _no_cache(response: Response) -> Response:
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    elif request.path.endswith((".html", ".js", ".mjs", ".css")):
        # 前端代码必须每次回源校验，否则改了 worker.js 浏览器还在跑旧模块。
        response.headers["Cache-Control"] = "no-cache"
    # 跨源隔离：让 onnxruntime-web 的 wasm 线程（SharedArrayBuffer）可用。
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["Cross-Origin-Embedder-Policy"] = "require-corp"
    return response


def _loop_source() -> tuple[str, bool]:
    """选素材视频，返回 (文件名, 是否绿幕)。

    loop.mp4       原始素材：画好的插画背景 + 人。直接挂到主控页面上就是一块带底图的方贴片。
    loop-green.mp4 同一段视频，人物被合成到纯绿 #00B140 上（tools/regen_green.py 的产物）。
                   浏览器的"融合模式"用色键把它抠掉，人物就是透明的。

    为什么不在浏览器里做真抠图：素材背景是插画（灰绿/米色/赭黄），不是纯色，
    按颜色距离算怎么都会把白衬衫一起吃掉；而绿幕是"先离线合成到纯色再抠"，
    边缘干净得多，且运行时零成本。绿幕版缺了才退回原素材。
    """
    for name, keyed in (("loop-green.mp4", True), ("loop.mp4", False)):
        if (AVATAR_DIR / name).exists():
            return name, keyed
    return "loop.mp4", False


def _avatar_meta() -> dict:
    path = AVATAR_DIR / "meta.json"
    if not path.exists():
        raise FileNotFoundError(
            f"缺少素材索引 {path}，先运行 tools/prepare_assets.py"
        )
    return json.loads(path.read_text(encoding="utf-8"))


def _to_wav16k(source: Path, target: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise RuntimeError("未找到 ffmpeg，请先安装并加入 PATH")
    command = [
        ffmpeg, "-y", "-loglevel", "error", "-i", str(source),
        "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(target),
    ]
    proc = subprocess.run(command, capture_output=True, text=True, errors="replace")
    if proc.returncode != 0:
        raise RuntimeError("音频转码失败：" + proc.stderr[-500:])


@app.get("/")
def index() -> Response:
    return send_from_directory(CLIENT_DIR, "index.html")


@app.get("/<path:filename>")
def client_files(filename: str) -> Response:
    return send_from_directory(CLIENT_DIR, filename)


@app.get("/api/config")
def config() -> Response:
    try:
        meta = _avatar_meta()
    except FileNotFoundError as exc:
        return jsonify(error=str(exc)), 500
    loop_name, loop_keyed = _loop_source()
    return jsonify(
        avatar=meta["avatar"],
        meta=meta,
        models={
            "feather": "/models/live_hubert.onnx",
            "visual": f"/models/{VISUAL_MODEL}.onnx",
        },
        media={
            "loop": f"/assets/{meta['avatar']}/{loop_name}",
            "keyed": loop_keyed,
            "faces": f"/assets/{meta['avatar']}/faces",
        },
        ort={
            "script": "/vendor/ort/ort.webgpu.min.js",
            "wasm": "/vendor/ort/",
        },
        audio={},
    )


@app.get("/models/<path:filename>")
def model_files(filename: str) -> Response:
    return send_from_directory(MODELS_DIR, filename)


@app.get("/assets/<avatar>/<path:filename>")
def asset_files(avatar: str, filename: str) -> Response:
    return send_from_directory(ASSETS_DIR / avatar, filename)


@app.get("/vendor/<path:filename>")
def vendor_files(filename: str) -> Response:
    return send_from_directory(CLIENT_DIR / "vendor", filename)


@app.post("/api/asr")
def api_asr() -> Response:
    upload = request.files.get("audio")
    if upload is None or not upload.filename:
        return jsonify(error="没有收到音频"), 400
    suffix = Path(upload.filename).suffix.lower() or ".webm"
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / f"input{suffix}"
        upload.save(raw)
        wav = Path(tmp) / "converted.wav"
        try:
            _to_wav16k(raw, wav)
            text = asr.recognize(wav.read_bytes(), fmt="wav")
        except Exception as exc:  # noqa: BLE001
            return jsonify(error=str(exc)), 502
    return jsonify(text=text, empty=not text.strip())


def _event_stream(events: Queue, session_id: str) -> Response:
    """把一轮对话/播报的事件队列包成 SSE（/api/chat 与 /api/say 共用）。"""

    def stream():
        yield f"data: {json.dumps({'type': 'session', 'sessionid': session_id})}\n\n"
        while True:
            try:
                item = events.get(timeout=15)
            except Empty:
                yield ": keep-alive\n\n"
                continue
            if item is None:
                break
            yield "data: " + json.dumps(item, ensure_ascii=False) + "\n\n"
            if item.get("type") in ("done", "error"):
                break

    return Response(
        stream(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/chat")
def api_chat() -> Response:
    payload = request.get_json(silent=True) or {}
    text = (payload.get("text") or "").strip()
    session_id = str(payload.get("sessionid") or uuid.uuid4().hex)
    if not text:
        return jsonify(error="内容为空"), 400

    events: Queue = Queue()
    chat.start(session_id, text, events)
    return _event_stream(events, session_id)


@app.post("/api/say")
def api_say() -> Response:
    """念一段现成的话（不调 WorkBuddy）。

    调用方偶尔要主动播报一段写好的成品，再送一遍模型只会被改写，
    甚至答成别的（老板原话："文不对题"）。
    打断/音频清空跟问答走同一套，前端不用区分。
    """
    payload = request.get_json(silent=True) or {}
    text = (payload.get("text") or "").strip()
    session_id = str(payload.get("sessionid") or uuid.uuid4().hex)
    if not text:
        return jsonify(error="内容为空"), 400

    events: Queue = Queue()
    chat.say(session_id, text, events)
    return _event_stream(events, session_id)


@app.post("/api/interrupt")
def api_interrupt() -> Response:
    payload = request.get_json(silent=True) or {}
    chat.interrupt(str(payload.get("sessionid") or ""))
    return jsonify(ok=True)


@app.get("/api/hotkey")
def api_hotkey() -> Response:
    """桌面壳轮询：全局 Ctrl 轻按的累计计数，变化一次切一次麦克风。"""
    return jsonify(count=hotkey.count())


@app.post("/api/screen/frame")
def api_screen_frame() -> Response:
    """Electron 主进程推送当前主屏缩略图（base64 JPEG，仅存内存）。"""
    payload = request.get_json(silent=True) or {}
    try:
        screen.set_frame(
            payload.get("image") or "",
            payload.get("width") or 0,
            payload.get("height") or 0,
        )
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    return jsonify(ok=True)


@app.post("/api/reset")
def api_reset() -> Response:
    payload = request.get_json(silent=True) or {}
    chat.reset_conversation(str(payload.get("sessionid") or ""))
    return jsonify(ok=True)


@app.get("/api/health")
def api_health() -> Response:
    return jsonify(
        ok=True,
        avatar=AVATAR,
        avatar_ready=AVATAR_DIR.exists(),
        models_ready=all(
            (MODELS_DIR / name).exists()
            for name in ("live_hubert.onnx", f"{VISUAL_MODEL}.onnx")
        ),
        backends={
            "asr": asr.backend_name(),
            "tts": chat.tts_backend_name(),
            "llm": chat.llm_backend_name(),
        },
        local_brain=local_llm.status(),
        screen=screen.status(),
    )


def _warmup_backends() -> None:
    """本地识别/快脑首次加载要几秒，放到后台线程预热，别让第一句话等。"""
    backend = asr.backend_name()
    if backend.startswith("local-"):
        print(f"[asr] warming up {backend} ...", flush=True)
        asr.warmup()
        print(f"[asr] {backend} ready", flush=True)
    if local_llm.is_enabled():
        print("[local_llm] warming up fast brain ...", flush=True)
        local_llm.warmup()


threading.Thread(target=_warmup_backends, daemon=True).start()
threading.Thread(target=app_catalog.warmup, daemon=True).start()
hotkey.start()


if __name__ == "__main__":
    port = int(os.environ.get("XLDRIVERS_WEB_PORT", "7861"))
    host = os.environ.get("XLDRIVERS_WEB_HOST", "0.0.0.0")
    print(f"[web] client   = {CLIENT_DIR}")
    print(f"[web] avatar   = {AVATAR_DIR}")
    print(f"[web] models   = {MODELS_DIR}")
    print(f"[web] http://{host}:{port}/")
    app.run(host=host, port=port, threaded=True)
