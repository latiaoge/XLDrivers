"""语音识别：阿里云百炼 Qwen-Audio-ASR（HTTP，有 Key 时）或本地识别。

本地优先级：faster-whisper small（models/faster-whisper-small，CTranslate2 CPU int8）
→ Paraformer ONNX（funasr-onnx，旧模型兜底）。两者都纯 CPU、不需要 Key。
"""

from __future__ import annotations

import base64
import os
import sys
import tempfile
import threading
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _credential(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    if value:
        return value
    try:
        import key as key_module  # type: ignore[import-not-found]

        return str(getattr(key_module, name, default) or default)
    except Exception:  # noqa: BLE001
        return default


ASR_MODEL = os.environ.get("XLDRIVERS_ASR_MODEL", "qwen-audio-3.1-asr-flash")
# 参考项目的 key.py 里没有 ALIYUN_WORKSPACE_ID，这里从 TTS 域名反推同一个业务空间。
_DEFAULT_WORKSPACE = "llm-prl2mma08soey3qf"
WORKSPACE_ID = (
    os.environ.get("ALIYUN_WORKSPACE_ID")
    or _credential("ALIYUN_WORKSPACE_ID")
    or _DEFAULT_WORKSPACE
)
ASR_URL = (
    f"https://{WORKSPACE_ID}.cn-beijing.maas.aliyuncs.com"
    "/api/v1/services/aigc/multimodal-generation/generation"
)

LOCAL_MODEL_DIR = Path(
    os.environ.get("XLDRIVERS_ASR_DIR") or (ROOT / "models" / "asr" / "paraformer")
)
_WHISPER_MODEL_DIR = Path(
    os.environ.get("XLDRIVERS_WHISPER_DIR")
    or (ROOT / "models" / "faster-whisper-small")
)
_LOCAL_MODEL = None
_LOCAL_LOCK = threading.Lock()
_WHISPER_MODEL = None
_WHISPER_LOCK = threading.Lock()
# faster-whisper 的 generate 不是线程安全的，单用户场景串行化推理，加载另用锁
_WHISPER_RUN_LOCK = threading.Lock()
# 指令类短句常用词：纠正「钉钉 / 文件小助手 / 输入框」这类专名，并让模型输出简体
_WHISPER_PROMPT = (
    "以下是普通话语音指令，常用词：点击、输入、发送、搜索、打开、钉钉、微信、"
    "文件小助手、浏览器、百度热搜、输入框。"
)

MIME_TYPES = {
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "opus": "audio/opus",
    "ogg": "audio/ogg",
}


def backend_name() -> str:
    """当前会用到的识别后端，供 /api/health 展示。"""
    if _credential("ALIYUN_TTS_API_KEY"):
        return "aliyun-qwen-asr"
    if (_WHISPER_MODEL_DIR / "model.bin").exists():
        return "local-faster-whisper"
    if (LOCAL_MODEL_DIR / "model_quant.onnx").exists() or (
        LOCAL_MODEL_DIR / "model.onnx"
    ).exists():
        return "local-paraformer"
    return "none"


def _whisper_model():
    """懒加载 faster-whisper 模型（CPU int8，首次约 1~2 秒）。"""
    global _WHISPER_MODEL
    with _WHISPER_LOCK:
        if _WHISPER_MODEL is None:
            from faster_whisper import WhisperModel  # 重量级导入，放到用时

            threads = max(2, min(8, (os.cpu_count() or 4) // 2))
            _WHISPER_MODEL = WhisperModel(
                str(_WHISPER_MODEL_DIR),
                device="cpu",
                compute_type="int8",
                cpu_threads=threads,
            )
        return _WHISPER_MODEL


def _local_model():
    """懒加载本地模型，第一次调用会慢 1~3 秒。"""
    global _LOCAL_MODEL
    with _LOCAL_LOCK:
        if _LOCAL_MODEL is None:
            from funasr_onnx import Paraformer  # 重量级导入，放到用时

            quantized = (LOCAL_MODEL_DIR / "model_quant.onnx").exists()
            threads = max(2, min(8, (os.cpu_count() or 4) // 2))
            _LOCAL_MODEL = Paraformer(
                str(LOCAL_MODEL_DIR),
                batch_size=1,
                quantize=quantized,
                intra_op_num_threads=threads,
            )
        return _LOCAL_MODEL


def _result_to_text(result) -> str:
    """funasr-onnx 返回 [{'preds': (text, tokens)}]，这里统一取文本。"""
    if isinstance(result, str):
        return result.strip()
    if isinstance(result, (list, tuple)):
        return _result_to_text(result[0]) if result else ""
    if isinstance(result, dict):
        preds = result.get("text") or result.get("preds") or ""
        if isinstance(preds, (list, tuple)):
            preds = preds[0] if preds else ""
        return str(preds or "").strip()
    return str(result or "").strip()


def warmup() -> None:
    """服务启动后预加载模型，并按真实调用方式跑一次，把首次开销摊在启动阶段。"""
    try:
        import wave

        # 1 秒静音 wav：走的是和真实请求完全相同的“文件路径”分支
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
            path = Path(handle.name)
        with wave.open(str(path), "wb") as writer:
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.setframerate(16000)
            writer.writeframes(b"\x00\x00" * 16000)
        try:
            if backend_name() == "local-faster-whisper":
                model = _whisper_model()
                with _WHISPER_RUN_LOCK:
                    segments, _info = model.transcribe(
                        str(path),
                        language="zh",
                        beam_size=1,
                        vad_filter=True,
                        initial_prompt=_WHISPER_PROMPT,
                        condition_on_previous_text=False,
                    )
                    list(segments)  # 生成器惰性解码，必须消费完才算真正跑过
            else:
                _local_model()(str(path))
        finally:
            path.unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[asr] local warmup failed: {exc}", flush=True)


def _recognize_local(audio: bytes) -> str:
    import time

    t0 = time.monotonic()
    model = _local_model()
    load = time.monotonic() - t0
    handle = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    path = Path(handle.name)
    try:
        handle.write(audio)
        handle.close()
        result = model(str(path))
    finally:
        path.unlink(missing_ok=True)
        if not handle.closed:
            handle.close()
    text = _result_to_text(result)
    print(
        f"[asr] local infer {time.monotonic() - t0:.2f}s (load {load:.2f}s, "
        f"audio {len(audio) / 32000.0:.2f}s) -> {text[:40]!r}",
        flush=True,
    )
    return text


def _recognize_whisper(audio: bytes) -> str:
    import time

    t0 = time.monotonic()
    model = _whisper_model()
    load = time.monotonic() - t0
    handle = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    path = Path(handle.name)
    try:
        handle.write(audio)
        handle.close()
        with _WHISPER_RUN_LOCK:
            segments, _info = model.transcribe(
                str(path),
                language="zh",
                beam_size=1,
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 600, "speech_pad_ms": 200},
                initial_prompt=_WHISPER_PROMPT,
                condition_on_previous_text=False,
            )
            text = "".join(segment.text for segment in segments).strip()
    finally:
        path.unlink(missing_ok=True)
        if not handle.closed:
            handle.close()
    # 去掉模型自动补的句末标点，与旧识别结果风格一致（路由/口令匹配不受标点干扰）
    text = text.rstrip("。．.，,、；;：:！!？? ")
    print(
        f"[asr] whisper infer {time.monotonic() - t0:.2f}s (load {load:.2f}s, "
        f"audio {len(audio) / 32000.0:.2f}s) -> {text[:40]!r}",
        flush=True,
    )
    return text


def _recognize_aliyun(audio: bytes, fmt: str, sample_rate: int, timeout: float) -> str:
    fmt = (fmt or "wav").lower()
    if fmt not in MIME_TYPES:
        raise RuntimeError(f"不支持的音频格式：{fmt}")

    data_uri = f"data:{MIME_TYPES[fmt]};base64,{base64.b64encode(audio).decode()}"
    payload = {
        "model": ASR_MODEL,
        "input": {
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "input_audio", "input_audio": {"data": data_uri}}],
                }
            ]
        },
        "parameters": {"format": fmt, "sample_rate": str(sample_rate)},
    }
    headers = {
        "Authorization": f"Bearer {_credential('ALIYUN_TTS_API_KEY')}",
        "Content-Type": "application/json",
        "X-DashScope-SSE": "disable",
    }

    response = requests.post(ASR_URL, json=payload, headers=headers, timeout=timeout)
    if response.status_code != 200:
        raise RuntimeError(f"ASR HTTP {response.status_code}：{response.text[:500]}")

    result = response.json()
    output = result.get("output") or {}
    text = output.get("text") or (output.get("sentence") or {}).get("text", "")
    return (text or "").strip()


def recognize(audio: bytes, fmt: str = "wav", sample_rate: int = 16000,
              timeout: float = 60) -> str:
    """识别一段音频并返回文本；有 Key 走云端，否则走本地模型。"""
    if _credential("ALIYUN_TTS_API_KEY"):
        return _recognize_aliyun(audio, fmt, sample_rate, timeout)
    backend = backend_name()
    if backend == "none":
        raise RuntimeError(
            "没有可用的语音识别模型：请确认 models/faster-whisper-small/model.bin 存在"
        )
    if fmt.lower() != "wav":
        raise RuntimeError("本地识别只接受 wav（app.py 会用 ffmpeg 先转 16k 单声道 wav）")
    if backend == "local-faster-whisper":
        return _recognize_whisper(audio)
    return _recognize_local(audio)
