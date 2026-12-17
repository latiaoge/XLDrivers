"""无需第三方 Key 的本地兜底 TTS。

链路：edge-tts（联网，带词级时间戳）→ Windows SAPI（离线）。
参考 LOCAL CUT helpers/tts.py 的几条实测经验：
  - edge-tts 整段合成一次，不逐句发请求：分开合成会把每句掐成独立一段、每句从头起调，
    拼起来就是「一段一段黏起来」；整段读一遍语调是连的，同时拿到 WordBoundary 词级时间戳。
  - 已排队的句子合成前并成一批整段念；流式先到的首句仍立刻开念，不牺牲首包延迟。
  - edge-tts 用不了（没装 / 断网 / 超时）就整批换本机 SAPI，不在句间来回切引擎；
    失败后一段时间内直接走 SAPI，免得每句都白等一遍超时。
  - SAPI 每句新开一个 SpFileStream 同步落盘（同一引擎连续写第二个文件会挂死）；
    落盘后切掉句首尾静音（实测每句自带约 0.8s 尾静音，直接拼就是「一句一停」），
    句间只留 SAPI_GAP；没有词边界，按字宽把词铺在句时长上估算时间戳。
输出统一为 16 kHz 单声道 s16le PCM（与浏览器端音频主时钟一致）。
每段 PCM 附带 (text, words)：words 的 start/end 相对本段 PCM 开头，供前端随语音进度显字幕。
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

PCM_RATE = 16000
SAPI_GAP = 0.25          # 本机语音句间停顿（切掉句尾静音后自己补，避免 SAPI 自带 0.8s 空白）
EDGE_TIMEOUT = 20        # edge-tts 一次整段合成的上限，超时也算「用不了」→ 换本机语音
EDGE_DOWN_SECONDS = 60   # edge-tts 失败后这段时间内直接走 SAPI，不再每句等一遍超时

_SENTENCE_RE = re.compile(r"(?<=[。！？；!?;])")
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]|[A-Za-z]+|\d+(?:\.\d+)?")
# 词边界不带标点/空格：按原文把紧跟其后的标点贴回词尾，字幕读起来才断得开
_PUNCT_CHARS = "。，、；：！？…—～·.,;:!?\"'“”‘’（）()《》〈〉【】[]{}—- "


def _credential(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    if value:
        return value
    try:
        import key as key_module  # type: ignore[import-not-found]

        return str(getattr(key_module, name, default) or default)
    except Exception:  # noqa: BLE001
        return default


EDGE_VOICE = _credential("EDGE_TTS_VOICE", "zh-TW-HsiaoChenNeural")
EDGE_RATE = _credential("EDGE_TTS_RATE", "+0%")


def _sapi_rate() -> int:
    """本机语音语速档（SAPI 只认 -10~10，0 为正常）。"""
    try:
        return max(-10, min(10, int(_credential("SAPI_TTS_RATE", "0") or 0)))
    except ValueError:
        return 0


def _ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    bundled = HERE.parent / "tools" / "ffmpeg" / "bin" / "ffmpeg.exe"
    if bundled.exists():
        return str(bundled)
    raise RuntimeError(
        "未找到 ffmpeg：请用 start.bat 启动，或把 ffmpeg 放进 tools\\ffmpeg\\bin"
    )


def _decode_to_pcm16k(data: bytes) -> bytes:
    """mp3/wav → 16 kHz 单声道 s16le 裸 PCM。"""
    if not data:
        return b""
    proc = subprocess.run(
        [
            _ffmpeg(), "-hide_banner", "-loglevel", "error",
            "-i", "pipe:0", "-ar", str(PCM_RATE), "-ac", "1", "-f", "s16le", "pipe:1",
        ],
        input=data,
        capture_output=True,
    )
    if proc.returncode != 0 or not proc.stdout:
        message = proc.stderr.decode("utf-8", "ignore")[-300:]
        raise RuntimeError(f"音频转码失败：{message}")
    return proc.stdout


def _pcm_seconds(pcm: bytes) -> float:
    return len(pcm) / float(PCM_RATE * 2)


def _attach_punct(text: str, words: list[dict]) -> list[dict]:
    """把原文里紧跟每个词的标点/空格贴回词尾（edge-tts 的词边界不带标点）。"""
    out: list[dict] = []
    pos = 0
    for w in words:
        at = text.find(w["text"], pos)
        if at < 0:
            out.append(dict(w))
            continue
        end = at + len(w["text"])
        while end < len(text) and text[end] in _PUNCT_CHARS:
            end += 1
        out.append({**w, "text": text[at:end]})
        pos = end
    return out


async def _synth_edge(text: str) -> tuple[bytes, list[dict]]:
    """edge-tts：整段合成一次，拿到 PCM 与词级时间戳（时间相对音频开头）。"""
    import edge_tts

    communicate = edge_tts.Communicate(
        text, EDGE_VOICE, rate=EDGE_RATE, boundary="WordBoundary")
    mp3 = bytearray()
    words: list[dict] = []
    async for chunk in communicate.stream():
        kind = chunk.get("type")
        if kind == "audio" and chunk.get("data"):
            mp3.extend(chunk["data"])
        elif kind == "WordBoundary":
            # offset/duration 单位是 100ns
            start = chunk["offset"] / 1e7
            end = (chunk["offset"] + chunk["duration"]) / 1e7
            words.append({"text": str(chunk["text"]),
                          "start": round(start, 3), "end": round(end, 3)})
    if not mp3:
        raise RuntimeError("edge-tts 没有返回音频")
    pcm = await asyncio.to_thread(_decode_to_pcm16k, bytes(mp3))
    if not pcm:
        raise RuntimeError("edge-tts 音频解码为空")
    limit = _pcm_seconds(pcm)
    words = [{**w, "end": round(min(w["end"], limit), 3)}
             for w in _attach_punct(text, words) if w["start"] < limit]
    return pcm, words


def _sapi_pick(sp) -> str:
    """在 SpVoice 上选中文音色并返回描述；没有中文音色返回空串。"""
    voices = sp.GetVoices()
    for i in range(voices.Count):
        voice = voices.Item(i)
        desc = str(voice.GetDescription() or "")
        if "Chinese" in desc or "中文" in desc:
            sp.Voice = voice
            return desc
    return ""


def sapi_ready() -> tuple[bool, str]:
    """本机 SAPI 能不能念中文：返回 (能不能, 中文音色名或原因)。"""
    try:
        import pythoncom
        import win32com.client
    except Exception:  # noqa: BLE001
        return False, "没装 pywin32（本机语音要用它调 SAPI）"
    try:
        pythoncom.CoInitialize()
        try:
            sp = win32com.client.Dispatch("SAPI.SpVoice")
            desc = _sapi_pick(sp)
        finally:
            pythoncom.CoUninitialize()
    except Exception as exc:  # noqa: BLE001
        return False, f"SAPI 起不来（{type(exc).__name__}）"
    if not desc:
        return False, "本机没有中文 SAPI 音色（设置 → 时间和语言 → 语音 → 添加中文语音）"
    return True, desc


def _synth_sapi_once(text: str) -> bytes:
    """Windows SAPI 离线合成一句。用 SAPI 原生文件流，每句新开流（连用同一流会挂死）。"""
    target = Path(tempfile.gettempdir()) / f"xldrivers_sapi_{uuid.uuid4().hex}.wav"
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        voice = win32com.client.Dispatch("SAPI.SpVoice")
        if not _sapi_pick(voice):
            raise RuntimeError("Windows SAPI 没有中文音色（设置 → 时间和语言 → 语音 → 添加中文语音）")
        try:
            voice.Rate = _sapi_rate()
        except Exception:  # noqa: BLE001 - 个别音色不接受语速档，按原速念
            pass
        stream = win32com.client.Dispatch("SAPI.SpFileStream")
        # 3 = SSFMCreateForWrite，写出 wav 文件
        stream.Open(str(target), 3, False)
        try:
            voice.AudioOutputStream = stream
            voice.Speak(text)
        finally:
            stream.Close()
        if not target.exists() or target.stat().st_size <= 64:
            raise RuntimeError("Windows SAPI 没有生成音频（检查是否装了中文语音包）")
        wav = target.read_bytes()
    finally:
        pythoncom.CoUninitialize()
        target.unlink(missing_ok=True)
    return _decode_to_pcm16k(wav)


def _trim_silence(pcm: bytes, head: float = 0.03, tail: float = 0.05,
                  threshold: float = 0.01) -> bytes:
    """切掉 SAPI 这句自带的首尾静音，只留 head/tail 的呼吸余量。

    SAPI 落盘每句尾随约 0.8s 静音（实测）：不切的话，逐句拼出来句间会空近一秒，
    听着就是「一句一停」。按 20ms 窗的 RMS 判说话起止，没有语音的段原样返回。
    """
    samples = memoryview(pcm).cast("h")
    total = len(samples)
    win = PCM_RATE // 50  # 20ms

    def rms(at: int, end: int) -> float:
        if end <= at:
            return 0.0
        acc = 0
        for value in samples[at:end]:
            acc += value * value
        return (acc / (end - at)) ** 0.5

    level = threshold * 32768.0
    first = -1
    for at in range(0, total, win):
        if rms(at, min(total, at + win)) >= level:
            first = at
            break
    if first < 0:
        return pcm
    last = total
    for at in range(((total - 1) // win) * win, -1, -win):
        if rms(at, min(total, at + win)) >= level:
            last = min(total, at + win)
            break
    begin = max(0, first - int(head * PCM_RATE))
    finish = min(total, last + int(tail * PCM_RATE))
    if finish <= begin:
        return pcm
    return pcm[begin * 2:finish * 2]


def _units(sentence: str) -> list[str]:
    """一句 → 字幕显示单元（一个汉字 / 一个英文词 / 一个数，尾随标点并进同一单元）。

    拼起来严格等于原句，前端逐单元显示时不会丢字或跳标点。
    """
    units: list[str] = []
    used = 0
    for match in _TOKEN_RE.finditer(sentence):
        if used < match.start():
            gap = sentence[used:match.start()]
            if units:
                units[-1] += gap
            else:
                units.append(gap)
        units.append(match.group())
        used = match.end()
    if used < len(sentence):
        tail = sentence[used:]
        if units:
            units[-1] += tail
        else:
            units.append(tail)
    return [u for u in units if u]


def _unit_weight(unit: str) -> float:
    """这个单元念出来占多久：汉字 1，英文/数字按 0.6 字宽（最短也占 1）。"""
    match = _TOKEN_RE.match(unit)
    tok = match.group() if match else unit
    if tok and "\u4e00" <= tok[0] <= "\u9fff":
        return 1.0
    return max(1.0, 0.6 * len(tok))


def _spread_units(sentence: str, seconds: float) -> list[dict]:
    """SAPI 没有词边界：把单元按字宽铺在这句实际说话的时长上，估出时间戳。"""
    total = sum(_unit_weight(u) for u in _units(sentence)) or 1.0
    out: list[dict] = []
    done = 0.0
    for unit in _units(sentence):
        start = done / total * seconds
        done += _unit_weight(unit)
        end = done / total * seconds
        out.append({"text": unit, "start": round(start, 3), "end": round(end, 3)})
    return out


def _synth_sapi(text: str) -> tuple[bytes, list[dict]]:
    """整段本机 SAPI：逐句落盘 → 切首尾静音 → 句间留 SAPI_GAP → 摊词级时间戳。"""
    sentences = [s.strip() for s in _SENTENCE_RE.split(text)]
    sentences = [s for s in sentences if s and _TOKEN_RE.search(s)]
    if not sentences:
        raise RuntimeError("这段文字没有能念出来的字")
    gap = b"\x00\x00" * int(SAPI_GAP * PCM_RATE)
    parts: list[bytes] = []
    words: list[dict] = []
    at = 0.0
    for index, sentence in enumerate(sentences):
        pcm = _trim_silence(_synth_sapi_once(sentence))
        seconds = _pcm_seconds(pcm)
        if seconds <= 0:
            continue
        for item in _spread_units(sentence, seconds):
            words.append({"text": item["text"],
                          "start": round(at + item["start"], 3),
                          "end": round(at + min(item["end"], seconds), 3)})
        parts.append(pcm)
        at += seconds
        if index + 1 < len(sentences):
            parts.append(gap)
            at += SAPI_GAP
    if not parts:
        raise RuntimeError("Windows SAPI 没有生成音频")
    return b"".join(parts), words


def has_edge_tts() -> bool:
    try:
        import edge_tts  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


_EDGE_DOWN_UNTIL = 0.0   # edge-tts 失败后的冷却截止（monotonic 秒）；期间直接走 SAPI


class SentenceTTS:
    """按批合成：append() 入队，后台把当前已排队的句子并成一批整段合成并回调 submit。

    submit(pcm, text, words) 里的 words 时间相对本段 pcm 开头。
    与 AliyunTTSClient 保持同一套接口（append / complete / wait_audio_done /
    start_reader / close），方便 chat.py 里两条链路共用同一段管线代码。
    """

    timed = True   # 本引擎产出词级时间戳：音频事件带 text + words，前端随语音进度显字幕

    def __init__(self, submit, name: str) -> None:
        self.submit = submit
        self.name = name          # 首选引擎 "edge-tts" / "sapi"；edge 失败后固定为 "sapi"
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._worker: asyncio.Task | None = None
        self._done = asyncio.Event()
        self._error: str | None = None
        self._eof = False

    # ---- 与 AliyunTTSClient 对齐的接口 ----
    def start_reader(self) -> None:
        if self._worker is None:
            self._worker = asyncio.create_task(self._run())

    async def append(self, text: str) -> None:
        if text and text.strip():
            await self._queue.put(text)

    async def complete(self) -> None:
        await self._queue.put(None)

    async def wait_audio_done(self, timeout: float = 180) -> None:
        try:
            await asyncio.wait_for(self._done.wait(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise RuntimeError("本机语音合成超时") from exc
        if self._error:
            raise RuntimeError(self._error)

    async def close(self) -> None:
        if self._worker is not None and not self._worker.done():
            self._worker.cancel()
            try:
                await self._worker
            except BaseException:  # noqa: BLE001
                pass
        self._worker = None

    # ---- 内部 ----
    def _label(self) -> str:
        return "本机语音" if self.name == "sapi" else "edge-tts"

    async def _synth(self, text: str) -> tuple[bytes, list[dict]]:
        """先 edge-tts；用不了就整批改走 SAPI 并固定下来（同一轮后面不再试 edge）。"""
        global _EDGE_DOWN_UNTIL
        if self.name == "edge-tts":
            try:
                return await asyncio.wait_for(_synth_edge(text), timeout=EDGE_TIMEOUT)
            except Exception as exc:  # noqa: BLE001 - 没装/断网/超时/接口变更都归这里
                ok, why = sapi_ready()
                if not ok:
                    raise RuntimeError(f"edge-tts 用不了（{exc}）；本机语音也不行（{why}）") from exc
                print(f"[tts] edge-tts 用不了（{type(exc).__name__}: {exc}）→ 改走本机语音：{why}",
                      flush=True)
                self.name = "sapi"
                _EDGE_DOWN_UNTIL = time.monotonic() + EDGE_DOWN_SECONDS
        return await asyncio.to_thread(_synth_sapi, text)

    async def _run(self) -> None:
        try:
            while not self._eof:
                item = await self._queue.get()
                if item is None:
                    break
                batch = [item]
                # 当前已经排队的句子合进同一批：一次整段合成，语调是连的
                while True:
                    try:
                        nxt = self._queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    if nxt is None:
                        self._eof = True
                        break
                    batch.append(nxt)
                text = "".join(batch).strip()
                if not text:
                    continue
                try:
                    pcm, words = await self._synth(text)
                except Exception as exc:  # noqa: BLE001
                    self._error = f"{self._label()} 合成失败：{exc}"
                    break
                if pcm:
                    self.submit(pcm, text, words)
        except asyncio.CancelledError:
            raise
        finally:
            self._done.set()


def make_local_tts(submit) -> SentenceTTS:
    """按可用性挑首选后端：edge-tts（联网，带词级时间戳）优先，其次 Windows SAPI。

    edge-tts 运行时失败会在 SentenceTTS 内部自动整批切到 SAPI；冷却期内下次直接用 SAPI。
    """
    if has_edge_tts() and time.monotonic() >= _EDGE_DOWN_UNTIL:
        return SentenceTTS(submit, "edge-tts")
    ok, why = sapi_ready()
    if ok:
        return SentenceTTS(submit, "sapi")
    if has_edge_tts():
        return SentenceTTS(submit, "edge-tts")   # 刚失败过但 SAPI 也不可用：再给 edge 一次机会
    raise RuntimeError(f"没有可用的免费 TTS：请 pip install edge-tts，或装中文本机语音（{why}）")
