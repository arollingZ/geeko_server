"""单设备会话：状态机 + 音频缓冲 + 流水线调度。

状态迁移
--------
    idle ──utt_start──▶ recording ──utt_end──▶ processing ──完成──▶ idle
      ▲                     │                                        │
      └──────abort──────────┴────────────────────────────────────────┘

并发策略
--------
同一会话严格串行：processing 期间收到新的 utt_start 直接回 busy。
不同会话之间并行（各自独立 task），所以 3 台设备同时说话不会互相干扰。
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from enum import Enum

from ..audio import wavutil
from ..config import Settings
from ..pipeline.orchestrator import Pipeline
from ..providers.base import AsrProvider, MtProvider, TtsProvider
from ..providers.chat.base import ChatProvider
from .protocol import (
    BYTES_PER_SAMPLE, SAMPLE_RATE, AbortIn, AsrOut, ErrorCode, ErrOut,
    HelloIn, HelloOkOut, MtOut, PingIn, ProtocolError, ServiceMode,
    TtsBeginOut, TtsEndOut, UttEndIn, UttStartIn, dump, parse_inbound,
)

log = logging.getLogger(__name__)


class State(str, Enum):
    IDLE = "idle"
    RECORDING = "recording"
    PROCESSING = "processing"


class Session:
    def __init__(self, ws, settings: Settings, asr: AsrProvider,
                 mt: MtProvider, tts: TtsProvider,
                 chat: ChatProvider | None = None):
        self.ws = ws
        self.settings = settings
        self.sid = f"s-{uuid.uuid4().hex[:8]}"
        self.state = State.IDLE
        self.device = "unknown"

        self._pipeline = Pipeline(
            asr=asr, mt=mt, tts=tts, chat=chat,
            sample_rate=SAMPLE_RATE,
            send_asr_first=settings.send_asr_first,
            tts_stream=settings.tts_stream,
        )

        # 当前这轮录音
        self._utt_id: int = -1
        self._chunks: list[bytes] = []
        self._chunk_bytes: int = 0
        self._src: str = "auto"
        self._dst: str = "en"
        self._voice: str | None = None
        # 本轮的服务模式。由 utt_start.mode 决定，默认翻译（兼容老固件）。
        self._mode: ServiceMode = ServiceMode.TRANSLATE
        self._task: asyncio.Task | None = None
        self._aborted = False

        self._max_bytes = int(
            settings.max_utterance_s * SAMPLE_RATE * BYTES_PER_SAMPLE
        )

    # ==================== 发送封装 ====================

    async def _send_json(self, text: str) -> None:
        await self.ws.send_text(text)

    async def _send_bin(self, data: bytes) -> None:
        await self.ws.send_bytes(data)

    async def _send_err(self, utt_id: int, code: ErrorCode, msg: str = "") -> None:
        await self._send_json(
            ErrOut(id=utt_id, code=code, msg=msg[:80]).model_dump_json()
        )

    # ==================== 主循环 ====================

    async def run(self) -> None:
        """处理一条连接，直到断开。"""
        log.info("session %s connected", self.sid)
        try:
            while True:
                msg = await self.ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break

                if (data := msg.get("bytes")) is not None:
                    await self._on_audio(data)
                elif (text := msg.get("text")) is not None:
                    if not await self._on_text(text):
                        break
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("session %s crashed", self.sid)
        finally:
            await self._cleanup()
            log.info("session %s closed", self.sid)

    async def _cleanup(self) -> None:
        self._aborted = True
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._chunks.clear()
        self._chunk_bytes = 0

    # ==================== 文本帧 ====================

    async def _on_text(self, raw: str) -> bool:
        """返回 False 表示应关闭连接。"""
        try:
            msg = parse_inbound(raw)
        except ProtocolError as e:
            log.warning("session %s bad message: %s", self.sid, e)
            await self._send_err(0, e.code, str(e))
            return True   # 协议错误不踢连接，让设备有机会自愈

        if isinstance(msg, HelloIn):
            self.device = msg.dev
            await self._send_json(
                HelloOkOut(sid=self.sid).model_dump_json()
            )
            log.info("session %s hello from %s (proto v%d)",
                     self.sid, msg.dev, msg.ver)
            return True

        if isinstance(msg, PingIn):
            from .protocol import PongOut
            await self._send_json(PongOut().model_dump_json())
            return True

        if isinstance(msg, UttStartIn):
            await self._on_utt_start(msg)
            return True

        if isinstance(msg, UttEndIn):
            await self._on_utt_end(msg)
            return True

        if isinstance(msg, AbortIn):
            await self._on_abort(msg)
            return True

        return True

    async def _on_utt_start(self, m: UttStartIn) -> None:
        if self.state is State.PROCESSING:
            log.info("session %s busy, rejecting utt %d", self.sid, m.id)
            await self._send_err(m.id, ErrorCode.BUSY, "still processing")
            return

        self.state = State.RECORDING
        self._utt_id = m.id
        self._chunks = []
        self._chunk_bytes = 0
        self._src = (m.frm or "auto").lower()
        self._dst = (m.to or "en").lower()
        self._voice = m.voice
        self._mode = m.mode
        self._aborted = False

        log.info("session %s utt %d mode=%s", self.sid, m.id, m.mode.value)

    async def _on_audio(self, data: bytes) -> None:
        if self.state is not State.RECORDING:
            # 不在录音态时收到的音频直接丢弃（可能是上一轮的残留）
            return

        if self._chunk_bytes + len(data) > self._max_bytes:
            # 超长：立即截断并结束这一轮，避免内存被灌爆
            log.warning("session %s utterance too long, truncating", self.sid)
            self._chunk_bytes = self._max_bytes
            await self._send_err(self._utt_id, ErrorCode.TOO_LONG,
                                 f">{int(self.settings.max_utterance_s)}s")
            await self._finish_recording()
            return

        self._chunks.append(data)
        self._chunk_bytes += len(data)

    async def _on_utt_end(self, m: UttEndIn) -> None:
        if self.state is not State.RECORDING or m.id != self._utt_id:
            return
        await self._finish_recording()

    async def _finish_recording(self) -> None:
        pcm = b"".join(self._chunks)
        self._chunks = []
        dur = wavutil.duration_s(pcm, SAMPLE_RATE)

        if dur < self.settings.min_utterance_s:
            self.state = State.IDLE
            await self._send_err(self._utt_id, ErrorCode.ASR_EMPTY,
                                 f"too short: {dur:.2f}s")
            return

        self.state = State.PROCESSING
        utt_id = self._utt_id
        self._task = asyncio.create_task(self._process(pcm, utt_id))

    async def _process(self, pcm: bytes, utt_id: int) -> None:
        t0 = time.perf_counter()
        try:
            tm = await self._pipeline.run(
                pcm=pcm, utt_id=utt_id,
                src=self._src, dst=self._dst, voice=self._voice,
                send_json=self._send_json, send_bin=self._send_bin,
                mode=self._mode,
                # 用本会话 id 作为聊天上下文的分组键：
                # 同一台设备连续说几句能接上上文，不同设备互不干扰。
                session_id=self.sid,
            )
            if not self._aborted:
                log.info("session %s utt %d done %s",
                         self.sid, utt_id, tm.as_dict())
        except asyncio.CancelledError:
            log.info("session %s utt %d cancelled", self.sid, utt_id)
            raise
        except Exception as e:
            log.exception("session %s utt %d pipeline error", self.sid, utt_id)
            await self._send_err(utt_id, ErrorCode.INTERNAL, str(e))
        finally:
            self.state = State.IDLE

    async def _on_abort(self, m: AbortIn) -> None:
        """设备端主动取消（例如用户中途松手或按键被长按打断）。"""
        log.info("session %s abort utt %d", self.sid, m.id)
        self._aborted = True
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._chunks = []
        self._chunk_bytes = 0
        self.state = State.IDLE
