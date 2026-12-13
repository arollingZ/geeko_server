"""流水线编排：录音 -> ASR -> 翻译 -> TTS -> 回传。

关键设计：结果渐进式回传
------------------------
不是等全部处理完再一次性发，而是：
1. ASR 一完成立即回传文本 → 设备马上上屏，用户看到"自己说了什么"
2. 翻译完成回传译文 → 上屏
3. TTS 边生成边下发 → 尽快出声

实测这种"渐进式"比压缩总时长更能改善主观体验：用户松开按键约 1 秒
就能看到反馈，不会觉得设备卡住了。

错误处理原则
------------
任何一环失败都不让整次交互白费：有文本就先显示文本。
ASR 失败 → 报错终止；翻译失败 → 仍显示原文；TTS 失败 → 只显示文本。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from ..audio import wavutil
from ..gateway.protocol import (
    AsrOut, ErrorCode, ErrOut, MtOut, TtsBeginOut, TtsEndOut,
)
from ..providers.base import AsrProvider, MtProvider, ProviderError, TtsProvider

log = logging.getLogger(__name__)


@dataclass
class Timing:
    """各阶段耗时，用于日志与后续优化定位瓶颈。"""

    upload_s: float = 0.0
    asr_s: float = 0.0
    mt_s: float = 0.0
    tts_first_s: float = 0.0
    tts_total_s: float = 0.0
    total_s: float = 0.0
    audio_in_s: float = 0.0
    audio_out_s: float = 0.0

    def as_dict(self) -> dict:
        return {
            "upload_ms": round(self.upload_s * 1000),
            "asr_ms": round(self.asr_s * 1000),
            "mt_ms": round(self.mt_s * 1000),
            "tts_first_ms": round(self.tts_first_s * 1000),
            "tts_total_ms": round(self.tts_total_s * 1000),
            "total_ms": round(self.total_s * 1000),
            "audio_in_s": round(self.audio_in_s, 2),
            "audio_out_s": round(self.audio_out_s, 2),
        }


# 回调签名：发送一条 JSON 文本帧 / 发送一块二进制 PCM
SendJson = Callable[[str], Awaitable[None]]
SendBin = Callable[[bytes], Awaitable[None]]


@dataclass
class Pipeline:
    asr: AsrProvider
    mt: MtProvider
    tts: TtsProvider
    sample_rate: int = 24000
    send_asr_first: bool = True
    tts_stream: bool = True

    async def run(self, pcm: bytes, utt_id: int, src: str, dst: str,
                  voice: str | None, send_json: SendJson,
                  send_bin: SendBin) -> Timing:
        """跑完整条流水线。异常不外抛，统一转成 err 消息。"""
        tm = Timing()
        t_start = time.perf_counter()
        tm.audio_in_s = wavutil.duration_s(pcm, self.sample_rate)

        # ---------- 1. 预处理 ----------
        if tm.audio_in_s <= 0:
            await send_json(ErrOut(id=utt_id, code=ErrorCode.ASR_EMPTY,
                                   msg="no audio").model_dump_json())
            tm.total_s = time.perf_counter() - t_start
            return tm

        wav = await asyncio.to_thread(
            wavutil.prepare_for_asr, pcm, self.sample_rate, 16000
        )
        if not wav:
            await send_json(ErrOut(id=utt_id, code=ErrorCode.ASR_EMPTY,
                                   msg="silent").model_dump_json())
            tm.total_s = time.perf_counter() - t_start
            return tm

        # ---------- 2. ASR ----------
        t0 = time.perf_counter()
        try:
            asr_res = await self.asr.transcribe(wav)
        except ProviderError as e:
            log.warning("asr failed: %s", e)
            await send_json(ErrOut(id=utt_id, code=ErrorCode.ASR_FAIL,
                                   msg=str(e)[:80]).model_dump_json())
            tm.asr_s = time.perf_counter() - t0
            tm.total_s = time.perf_counter() - t_start
            return tm
        tm.asr_s = time.perf_counter() - t0

        text = (asr_res.text or "").strip()
        if not text:
            await send_json(ErrOut(id=utt_id, code=ErrorCode.ASR_EMPTY,
                                   msg="empty").model_dump_json())
            tm.total_s = time.perf_counter() - t_start
            return tm

        # 识别结果先行回传：这一步让用户立刻看到反馈
        if self.send_asr_first:
            await send_json(
                AsrOut(id=utt_id, text=text, lang=asr_res.lang).model_dump_json()
            )

        # ---------- 3. 翻译 ----------
        # 源语言未知时用 ASR 判定的结果，避免模型再猜一次
        mt_src = src if src != "auto" else (asr_res.lang or "auto")
        t0 = time.perf_counter()
        translated = ""
        try:
            mt_res = await self.mt.translate(text, mt_src, dst)
            translated = (mt_res.text or "").strip()
        except ProviderError as e:
            # 翻译失败不终止：设备仍能显示原文
            log.warning("mt failed: %s", e)
            await send_json(ErrOut(id=utt_id, code=ErrorCode.MT_FAIL,
                                   msg=str(e)[:80]).model_dump_json())
            tm.mt_s = time.perf_counter() - t0
            tm.total_s = time.perf_counter() - t_start
            return tm
        tm.mt_s = time.perf_counter() - t0

        if not translated:
            await send_json(ErrOut(id=utt_id, code=ErrorCode.MT_FAIL,
                                   msg="empty translation").model_dump_json())
            tm.total_s = time.perf_counter() - t_start
            return tm

        await send_json(
            MtOut(id=utt_id, text=translated, frm=mt_src, to=dst).model_dump_json()
        )

        # ---------- 4. TTS ----------
        tts_lang = dst if dst in ("zh", "en") else "en"
        t0 = time.perf_counter()
        sent_bytes = 0
        first_chunk = True

        try:
            if self.tts_stream and hasattr(self.tts, "synthesize_stream"):
                # 流式：先发 begin（总长未知），再逐块下发
                await send_json(
                    TtsBeginOut(id=utt_id, rate=self.sample_rate,
                                bytes=0).model_dump_json()
                )
                # 按 20ms 的真实节奏下发，而不是全速灌。
                #
                # 为什么必须控速：设备端是"收一帧写一帧 I2S"，
                # 写一帧要等 DMA 腾出 20ms 的空位。如果服务端几毫秒内
                # 把整段音频推完，数据会全部堆在 TCP 缓冲里，设备只能
                # 慢慢消费；这期间 WiFi 的任何短暂抖动都会让 DMA 断供，
                # 而 auto_clear 会把断供处填成静音 —— 听感就是句子中间顿一下。
                #
                # 按真实节奏发，设备端收到的速度正好等于播放速度，
                # DMA 始终有活儿干，不会出现"饿死"的片段。
                # 代价：多一个 20ms 的节奏等待，对端到端延迟几乎无影响
                #（本来播放所需时间就是音频时长）。
                next_send = time.perf_counter()
                async for chunk in self.tts.synthesize_stream(
                    translated, tts_lang, voice
                ):
                    if not chunk:
                        continue
                    if first_chunk:
                        tm.tts_first_s = time.perf_counter() - t0
                        first_chunk = False
                    await send_bin(chunk)
                    sent_bytes += len(chunk)

                    # 这一块对应的播放时长
                    block_s = (len(chunk) / 2) / self.sample_rate
                    next_send += block_s
                    now = time.perf_counter()
                    if next_send > now:
                        await asyncio.sleep(next_send - now)
                    else:
                        # 落后太多（网络慢或合成本身就慢）：重新对齐时间轴，
                        # 不要试图"追帧"补发，否则会瞬间灌爆设备缓冲。
                        next_send = now
            else:
                pcm_out = await self.tts.synthesize(translated, tts_lang, voice)
                tm.tts_first_s = time.perf_counter() - t0
                await send_json(
                    TtsBeginOut(id=utt_id, rate=self.sample_rate,
                                bytes=len(pcm_out)).model_dump_json()
                )
                step = self.sample_rate // 50 * 2   # 20ms
                for i in range(0, len(pcm_out), step):
                    chunk = pcm_out[i:i + step]
                    await send_bin(chunk)
                    sent_bytes += len(chunk)
        except ProviderError as e:
            log.warning("tts failed: %s", e)
            await send_json(ErrOut(id=utt_id, code=ErrorCode.TTS_FAIL,
                                   msg=str(e)[:80]).model_dump_json())
            tm.tts_total_s = time.perf_counter() - t0
            tm.total_s = time.perf_counter() - t_start
            return tm

        tm.tts_total_s = time.perf_counter() - t0
        tm.audio_out_s = sent_bytes / 2 / self.sample_rate

        # 一段音频都没发出去：说明文本不可朗读（纯标点、空白等），
        # 供应商那边返回了空 PCM。这不算失败——译文是有效结果，只是没法读出来。
        # 设备已经收到的 mt 帧足够上屏，这里补一个 tts_end(bytes=0) 收尾，
        # 避免设备停在"等待音频"的状态。真出错的情况上面已经走 err 分支了。
        if sent_bytes == 0 and first_chunk:
            log.info("tts produced no audio (unreadable text %r), text-only reply",
                     translated[:60])

        await send_json(
            TtsEndOut(id=utt_id, bytes=sent_bytes).model_dump_json()
        )

        tm.total_s = time.perf_counter() - t_start
        return tm
