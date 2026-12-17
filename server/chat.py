"""实时对话管线：WorkBuddy CLI 流式输出 → 分句 → TTS → 浏览器 PCM。

对话大脑是本机 WorkBuddy CLI（见 workbuddy_cli.py，配置在 config/config.json ->
workbuddy_api）。口播节奏：
  1. 用户一发话立刻先回一句收到（IMMEDIATE_ACK），不等 CLI 启动；
  2. 长任务每隔 PROGRESS_INTERVAL 秒插一句状态播报，不让长时间没反应；
  3. 工具调用之间的中间说明只打日志不念；
  4. 最终交付文本交给 speech_text.summarize_for_speech 压成一句短摘要再念。
TTS 顺序：阿里 Qwen 实时 TTS（有 Key）→ edge-tts（免费）→ Windows SAPI（离线）。
后两级不需要任何 Key，用于在本机先把整条链路跑起来。

事件格式（SSE data 里的一行 JSON）：
  {"type": "delta",  "content": "..."}          文本增量（无时间戳的 TTS 后端用）
  {"type": "audio",  "pcm": "<base64 s16le>"}   16 kHz 单声道 PCM
  {"type": "done"}                              本轮结束
  {"type": "error",  "msg": "..."}

本机 TTS（edge-tts / SAPI）带词级时间戳：音频事件额外带 "text" 与
"words":[{"text","start","end"}]（时间相对本段 PCM 开头），前端据此随语音进度
逐字显字幕，这时不再提前发 delta。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from queue import Queue

import aiohttp

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from local_tts import SentenceTTS, make_local_tts  # noqa: E402
import brain_router  # noqa: E402
import computer_use  # noqa: E402
import workbuddy_cli  # noqa: E402
from speech_text import summarize_for_speech  # noqa: E402

# 用户发话后立刻念的回应（不等 WorkBuddy CLI 启动）
IMMEDIATE_ACK = "好的，马上安排。"
# 长任务每隔多少秒补一句状态播报（环境变量可临时调小做测试）
PROGRESS_INTERVAL = max(0.5, float(os.environ.get("XLDRIVERS_PROGRESS_INTERVAL", "15")))
_PROGRESS_LINES = (
    "还在处理中，请稍等。",
    "还在继续处理，请稍等。",
    "任务还在进行中，请稍等一下。",
)


def _credential(name: str, default: str = "") -> str:
    """环境变量优先，其次同目录的 key.py。"""
    value = os.environ.get(name)
    if value:
        return value
    try:
        import key as key_module  # type: ignore[import-not-found]

        return str(getattr(key_module, name, default) or default)
    except Exception:  # noqa: BLE001
        return default


ALIYUN_TTS_API_KEY = _credential("ALIYUN_TTS_API_KEY")
ALIYUN_TTS_VOICE = _credential("ALIYUN_TTS_VOICE")

ALIYUN_TTS_WS_URL = os.environ.get(
    "XLDRIVERS_TTS_WS_URL",
    "wss://llm-prl2mma08soey3qf.cn-beijing.maas.aliyuncs.com/api-ws/v1/inference",
)
ALIYUN_TTS_MODEL = os.environ.get("XLDRIVERS_TTS_MODEL", "qwen-audio-3.1-tts-flash")

SENTENCE_PUNCT = "。.？?．"


def llm_backend_name() -> str:
    """当前对话后端，供 /api/health 展示。"""
    return workbuddy_cli.backend_name()


def tts_backend_name() -> str:
    """当前语音合成后端，供 /api/health 展示。"""
    if ALIYUN_TTS_API_KEY and ALIYUN_TTS_VOICE:
        return "aliyun-qwen-tts"
    try:
        import edge_tts  # noqa: F401

        return "edge-tts"
    except Exception:  # noqa: BLE001
        return "windows-sapi"


class SentenceSplitter:
    """累积流式增量文本，按句末标点切分，边切边送 TTS。"""

    def __init__(self) -> None:
        self._buf = ""

    def _protected(self, index: int) -> bool:
        """判断该位置的句点是否属于小数、缩写或省略号。"""
        if self._buf[index] not in ".．":
            return False
        nxt = self._buf[index + 1:index + 2]
        if nxt:
            if nxt.isdigit():
                return True
            if nxt in ".．":
                return True
            if "a" <= nxt <= "z" or "A" <= nxt <= "Z" or "\u0400" <= nxt <= "\u04ff":
                return True
        else:
            prev = self._buf[index - 1:index]
            if prev.isdigit() or "A" <= prev <= "Z":
                return True
        cursor = index - 1
        while cursor >= 0 and (
            "a" <= self._buf[cursor] <= "z"
            or "A" <= self._buf[cursor] <= "Z"
            or "\u0400" <= self._buf[cursor] <= "\u04ff"
        ):
            cursor -= 1
        token = self._buf[cursor + 1:index]
        return len(token) == 1 and token.isupper()

    def push(self, text: str) -> list[str]:
        self._buf += text
        segments: list[str] = []
        start = 0
        for index, char in enumerate(self._buf):
            if char in SENTENCE_PUNCT and not self._protected(index):
                segment = self._buf[start:index + 1].strip()
                if segment:
                    segments.append(segment)
                start = index + 1
        self._buf = self._buf[start:]
        return segments

    def flush(self) -> str:
        tail = self._buf.strip()
        self._buf = ""
        return tail


class AliyunTTSClient:
    """阿里云百炼实时语音合成 WS 客户端，音频以 binary 帧裸 PCM 推送。"""

    def __init__(self, http: aiohttp.ClientSession, submit, voice_id: str) -> None:
        self.http = http
        self.submit = submit
        self.voice_id = voice_id
        self.task_id = uuid.uuid4().hex
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self._audio_done = asyncio.Event()
        self._error: dict | None = None
        self._reader_task: asyncio.Task | None = None

    async def _send(self, action: str, payload: dict) -> None:
        assert self.ws is not None
        message = {
            "header": {"action": action, "task_id": self.task_id, "streaming": "duplex"},
            "payload": payload,
        }
        await self.ws.send_str(json.dumps(message, ensure_ascii=False))

    async def _wait_event(self, event_type: str, timeout: float = 30) -> dict:
        assert self.ws is not None
        while True:
            message = await asyncio.wait_for(self.ws.receive(), timeout=timeout)
            if message.type == aiohttp.WSMsgType.BINARY:
                continue
            if message.type != aiohttp.WSMsgType.TEXT:
                if message.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    raise ConnectionError(f"TTS 连接已关闭：{message.type}")
                continue
            event = json.loads(message.data)
            name = event.get("header", {}).get("event")
            if name == event_type:
                return event
            if name == "task-failed":
                header = event.get("header", {})
                raise RuntimeError(
                    f"TTS 任务失败：{header.get('error_code')} {header.get('error_message')}"
                )

    async def connect(self) -> None:
        self.ws = await self.http.ws_connect(
            ALIYUN_TTS_WS_URL,
            headers={"Authorization": f"Bearer {ALIYUN_TTS_API_KEY}"},
            heartbeat=30,
            max_msg_size=16 * 1024 * 1024,
        )
        await self._send(
            "run-task",
            {
                "task_group": "audio",
                "task": "tts",
                "function": "SpeechSynthesizer",
                "model": ALIYUN_TTS_MODEL,
                "input": {},
                "parameters": {
                    "text_type": "PlainText",
                    "voice": self.voice_id,
                    "format": "pcm",
                    "sample_rate": 16000,
                },
            },
        )
        await self._wait_event("task-started")

    def start_reader(self) -> None:
        self._reader_task = asyncio.create_task(self._reader())

    async def append(self, text: str) -> None:
        await self._send("continue-task", {"input": {"text": text}})

    async def complete(self) -> None:
        await self._send("finish-task", {"input": {}})

    async def wait_audio_done(self, timeout: float = 180) -> None:
        await asyncio.wait_for(self._audio_done.wait(), timeout=timeout)
        if self._error:
            raise RuntimeError(f"TTS 错误：{self._error}")

    async def close(self) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            self._reader_task = None
        if self.ws is not None and not self.ws.closed:
            await self.ws.close()
        self.ws = None

    async def _reader(self) -> None:
        assert self.ws is not None
        try:
            async for message in self.ws:
                if message.type == aiohttp.WSMsgType.BINARY:
                    self.submit(message.data)
                    continue
                if message.type != aiohttp.WSMsgType.TEXT:
                    if message.type in (
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.CLOSING,
                        aiohttp.WSMsgType.ERROR,
                    ):
                        break
                    continue
                event = json.loads(message.data)
                header = event.get("header", {})
                name = header.get("event")
                if name == "task-finished":
                    self._audio_done.set()
                    break
                if name == "task-failed":
                    self._error = {
                        "code": header.get("error_code"),
                        "msg": header.get("error_message"),
                    }
                    self._audio_done.set()
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._error = {"msg": repr(exc)}
            self._audio_done.set()


# session_id -> {"workbuddy_session_id": str | None, "runner": ChatRunner | None}
_SESSIONS: dict[str, dict] = {}
_SESSIONS_LOCK = threading.Lock()


def _session_state(session_id: str) -> dict:
    with _SESSIONS_LOCK:
        return _SESSIONS.setdefault(session_id, {"workbuddy_session_id": None, "runner": None})


def reset_conversation(session_id: str) -> None:
    """结束互动：丢掉 WorkBuddy 会话号，下次从新会话开始。"""
    _session_state(session_id)["workbuddy_session_id"] = None


def get_runner(session_id: str) -> "ChatRunner | None":
    with _SESSIONS_LOCK:
        state = _SESSIONS.get(session_id)
        return state.get("runner") if state else None


class ChatRunner:
    """一轮问答：在独立线程的事件循环里跑完整管线，事件回传给 SSE 生成器。"""

    def __init__(self, session_id: str, text: str, events: Queue,
                 say_only: bool = False) -> None:
        self.session_id = session_id
        self.text = text
        self.events = events
        # say_only：text 就是要念的成品，不调 LLM
        self.say_only = say_only
        self.loop: asyncio.AbstractEventLoop | None = None
        self.task: asyncio.Task | None = None
        self.tts: AliyunTTSClient | None = None
        self._connect_task: asyncio.Task | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except asyncio.CancelledError:
            # 打断是正常路径，不往外抛，避免线程打印异常堆栈
            pass

    async def _main(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.task = asyncio.current_task()
        try:
            await self._pipeline()
        except asyncio.CancelledError:
            self._emit({"type": "error", "msg": "已打断"})
            raise
        except Exception as exc:  # noqa: BLE001
            self._emit({"type": "error", "msg": str(exc)})
        finally:
            await self._cleanup()
            self._emit(None)
            self._clear_state()

    def _clear_state(self) -> None:
        """本轮结束后摘掉 runner 引用，避免后续打断打到已关闭的事件循环。"""
        with _SESSIONS_LOCK:
            state = _SESSIONS.get(self.session_id)
            if state is not None and state.get("runner") is self:
                state["runner"] = None

    async def _cleanup(self) -> None:
        task = self._connect_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except BaseException:  # noqa: BLE001
                pass
        if self.tts is not None:
            try:
                await self.tts.close()
            except BaseException:  # noqa: BLE001
                pass

    def cancel(self) -> None:
        loop, task = self.loop, self.task
        if loop is None or task is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(task.cancel)
        except RuntimeError:  # 事件循环在本轮收尾时已关闭
            pass

    def _emit(self, payload: dict | None) -> None:
        self.events.put(payload)

    async def _pipeline(self) -> None:
        session_id = self.session_id
        state = _session_state(session_id)
        t0 = time.monotonic()
        first_delta: float | None = None
        first_segment: float | None = None
        first_audio: float | None = None
        started = False

        def submit(pcm: bytes, text: str = "", words: list | None = None) -> None:
            nonlocal first_audio
            if first_audio is None:
                first_audio = time.monotonic() - t0
                print(
                    f"[chat {session_id}] tts first audio {first_audio:.2f}s "
                    f"({len(pcm) / 32000.0:.2f}s pcm)",
                    flush=True,
                )
            event = {"type": "audio", "pcm": base64.b64encode(pcm).decode("ascii")}
            if text:
                event["text"] = text
                event["words"] = words or []
            self._emit(event)

        async with aiohttp.ClientSession() as http:
            tts = self._make_tts(http, submit)
            self.tts = tts
            aliyun = isinstance(tts, AliyunTTSClient)
            if aliyun:
                self._connect_task = asyncio.create_task(tts.connect())
            else:
                tts.start_reader()

            print(
                f"[chat {session_id}] backends llm={llm_backend_name()} "
                f"tts={tts_backend_name()}",
                flush=True,
            )

            splitter = SentenceSplitter()
            async for content in self._answer_stream(state):
                if not content:
                    continue
                if first_delta is None:
                    first_delta = time.monotonic() - t0
                    print(
                        f"[chat {session_id}] first delta {first_delta:.2f}s",
                        flush=True,
                    )
                for segment in splitter.push(content):
                    if first_segment is None:
                        first_segment = time.monotonic() - t0
                        print(
                            f"[chat {session_id}] first sentence "
                            f"{first_segment:.2f}s len={len(segment)} {segment[:20]!r}",
                            flush=True,
                        )
                    if aliyun and not started:
                        started = True
                        await self._connect_task
                        print(
                            f"[chat {session_id}] tts ready "
                            f"{time.monotonic() - t0:.2f}s",
                            flush=True,
                        )
                        tts.start_reader()
                    await tts.append(segment)

            tail = splitter.flush()
            if tail:
                if aliyun and not started:
                    started = True
                    await self._connect_task
                    tts.start_reader()
                await tts.append(tail)
            if aliyun and not started:
                await self._connect_task
                tts.start_reader()

            await tts.complete()
            await tts.wait_audio_done()
            print(
                f"[chat {session_id}] audio done {time.monotonic() - t0:.2f}s",
                flush=True,
            )

        self._emit({"type": "done"})

    async def _answer_stream(self, state: dict):
        """本轮要念的文本流（按口播顺序产出）。

        先走调用阶段三档路由（brain_router.route）：
          看屏问答/闲聊 → L1 快脑直接出一句 speak；多步重任务或路由异常 → delegate=True 走 WorkBuddy CLI。
        问答（CLI 路径）：立刻念一句收到 → 本机 WorkBuddy CLI 执行（中间说明只打日志；
        等待期间每隔 PROGRESS_INTERVAL 秒补一句状态播报）→ 最终交付文本摘要后念。
        主动播报（say_only）：text 已经是成品，原样吐出来——不调 WorkBuddy，
        免得话被改写。
        带词级时间戳的本机 TTS 不发 delta：文本随音频事件一起下，字幕等声音开播再出。
        """
        timed = bool(getattr(self.tts, "timed", False))

        def speak(text: str):
            """要念的一句：无时间戳的 TTS 先发 delta 字幕，再交给管线分句合成。"""
            if text and not timed:
                self._emit({"type": "delta", "content": text})
            return text

        if self.say_only:
            yield speak(self.text)
            return

        # 路由是同步 HTTP，放线程里跑，打断时任务能立刻取消（最多等一次超时）
        decision = await asyncio.to_thread(brain_router.route, self.text, self.session_id)
        if decision.get("run_goal"):
            # 用户确认了屏幕操作：先答应一声，再跑看屏-操作闭环（等待期间补状态播报）
            yield speak(decision.get("speak") or "好的，开始操作。")
            async for line in self._computer_use_stream(decision["run_goal"], decision.get("approved") or ""):
                yield speak(line)
            return
        if not decision.get("delegate"):
            yield speak(decision.get("speak") or "")
            return

        yield speak(IMMEDIATE_ACK)

        session = state.get("workbuddy_session_id") or ""
        events: asyncio.Queue = asyncio.Queue()

        async def pump() -> None:
            """把 workbuddy_cli.run 的事件灌进队列；异常原样交给消费端抛出。"""
            try:
                async for event in workbuddy_cli.run(self.text, session_id=session):
                    await events.put(event)
            except BaseException as exc:  # noqa: BLE001 - CancelledError 也在 finally 里处理
                if not isinstance(exc, asyncio.CancelledError):
                    await events.put(exc)
            finally:
                await events.put(None)

        pump_task = asyncio.create_task(pump())
        last_spoken = time.monotonic()
        progress_index = 0
        try:
            while True:
                wait = max(0.1, PROGRESS_INTERVAL - (time.monotonic() - last_spoken))
                try:
                    event = await asyncio.wait_for(events.get(), timeout=wait)
                except asyncio.TimeoutError:
                    line = _PROGRESS_LINES[progress_index % len(_PROGRESS_LINES)]
                    progress_index += 1
                    last_spoken = time.monotonic()
                    yield speak(line)
                    continue
                if event is None:
                    break
                if isinstance(event, BaseException):
                    raise event
                etype = event.get("type")
                if etype == "session":
                    state["workbuddy_session_id"] = event.get("session_id") or ""
                    print(f"[chat {self.session_id}] workbuddy session={state['workbuddy_session_id']}", flush=True)
                elif etype == "log":
                    print(f"[chat {self.session_id}] workbuddy {event.get('text', '')}", flush=True)
                elif etype == "progress":
                    text = " ".join(str(event.get("text") or "").split())[:160]
                    if text:
                        print(f"[chat {self.session_id}] workbuddy 中间说明（不念）：{text}", flush=True)
                elif etype == "text":
                    spoken = summarize_for_speech(event.get("text") or "")
                    print(f"[chat {self.session_id}] 交付摘要：{spoken}", flush=True)
                    yield speak(spoken)
                    break
        finally:
            if not pump_task.done():
                pump_task.cancel()
            try:
                await asyncio.wait_for(pump_task, timeout=3)
            except BaseException:  # noqa: BLE001 - 收尾超时/被取消都不影响本轮
                pass

    async def _computer_use_stream(self, goal: str, approved: str):
        """线程里跑看屏操作闭环；等待期间按 PROGRESS_INTERVAL 补状态，打断时让执行器停下。"""
        task = asyncio.create_task(asyncio.to_thread(computer_use.run, goal, approved))
        last = time.monotonic()
        try:
            while True:
                timeout = max(0.2, PROGRESS_INTERVAL - (time.monotonic() - last))
                done, _ = await asyncio.wait({task}, timeout=timeout)
                if done:
                    break
                last = time.monotonic()
                print(f"[chat {self.session_id}] computer_use 仍在操作", flush=True)
                yield _PROGRESS_LINES[0]
            yield task.result()
        except asyncio.CancelledError:
            computer_use.request_stop()
            raise

    def _make_tts(self, http: aiohttp.ClientSession, submit):
        """有 Key 走阿里云实时 TTS，否则用免费的 edge-tts / Windows SAPI。"""
        if ALIYUN_TTS_API_KEY and ALIYUN_TTS_VOICE:
            return AliyunTTSClient(http, submit, ALIYUN_TTS_VOICE)
        return make_local_tts(submit)


def start(session_id: str, text: str, events: Queue) -> ChatRunner:
    """启动一轮问答；同一会话尚未结束的上一轮会先被取消。"""
    runner = ChatRunner(session_id, text, events)
    state = _session_state(session_id)
    previous = state.get("runner")
    if previous is not None and previous is not runner:
        previous.cancel()
    state["runner"] = runner
    runner.start()
    return runner


def say(session_id: str, text: str, events: Queue) -> ChatRunner:
    """把一段现成的话念出来，不经过模型。

    数字人面板要主动播报（活干完了、日报出来了）：那些话是主控写好的成品，
    再送一遍 LLM 只会被改写甚至答偏，而且白等一次推理。这里只做 TTS，
    文本原样念，和"回答问题"共用同一条音频管线。
    """
    runner = ChatRunner(session_id, text, events, say_only=True)
    state = _session_state(session_id)
    previous = state.get("runner")
    if previous is not None and previous is not runner:
        previous.cancel()
    state["runner"] = runner
    runner.start()
    return runner


def interrupt(session_id: str) -> None:
    """打断当前播报：取消管线，音频由前端清空；正在进行的屏幕操作也停下。"""
    computer_use.request_stop()
    runner = get_runner(session_id)
    if runner is not None:
        runner.cancel()
