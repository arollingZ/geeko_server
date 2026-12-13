"""流水线编排：录音 -> ASR -> [按模式处理] -> TTS -> 回传。

2026-12-13 架构调整：按模式分派
-------------------------------
设备端只负责"采集 + 播放"，用 `utt_start.mode` 告诉服务端要做什么。
本模块把流程拆成三段：

    ① 公共前段：音频 -> ASR -> 文本（所有模式都一样）
    ② 模式处理：文本 -> 待朗读的回复（**这里是扩展点**）
    ③ 公共后段：回复 -> TTS -> 音频下发（所有模式都一样）

新增一个功能模式只需要写一个 handler 并注册进 `_HANDLERS`，
①②段完全复用。设备端只加一个枚举值。

设计参照了"策略模式"：Pipeline 不关心具体做什么，
只负责调度；handler 不关心 ASR/TTS 怎么调，只负责"拿到文本产出回复"。

关键设计：结果渐进式回传
------------------------
不是等全部处理完再一次性发，而是：
1. ASR 一完成立即回传文本 → 设备马上上屏，用户看到"自己说了什么"
2. 模式处理完成回传结果文本 → 上屏
3. TTS 边生成边下发 → 尽快出声

实测这种"渐进式"比压缩总时长更能改善主观体验：用户松开按键约 1 秒
就能看到反馈，不会觉得设备卡住了。

错误处理原则
------------
任何一环失败都不让整次交互白费：有文本就先显示文本。
ASR 失败 → 报错终止；模式处理失败 → 仍显示原文；TTS 失败 → 只显示文本。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

from ..audio import wavutil
from ..gateway.protocol import (
    AsrOut, ErrorCode, ErrOut, MtOut, ServiceMode, TtsBeginOut, TtsEndOut,
)
from ..providers.base import AsrProvider, MtProvider, ProviderError, TtsProvider
from ..providers.chat.base import ChatProvider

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
    chat: Optional[ChatProvider] = None
    sample_rate: int = 24000
    send_asr_first: bool = True
    tts_stream: bool = True

    async def run(self, pcm: bytes, utt_id: int, src: str, dst: str,
                  voice: str | None, send_json: SendJson,
                  send_bin: SendBin, mode: ServiceMode = ServiceMode.TRANSLATE,
                  session_id: str = "") -> Timing:
        """跑完整条流水线。异常不外抛，统一转成 err 消息。

        mode 决定第 ② 段用哪个 handler；session_id 供聊天模式区分上下文。
        """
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

        # ---------- 3. 按模式处理（唯一的扩展点） ----------
        #
        # 到这一步已经有识别文本了，接下来"文本 -> 回复文本"由 handler 决定。
        # handler 的契约：
        #   输入: 识别文本 + 语言参数 + session_id
        #   输出: _ModeResult(text=要朗读的回复, shown=要上屏的文本, err=失败信息)
        #
        # 为什么不直接在这里写 if/else：
        #   每加一个模式就要改一次主流程，久而久之这个函数会变成
        #   几百行的分支地狱。抽成 handler 后，主流程永远不变。
        t0 = time.perf_counter()
        handler = _HANDLERS.get(mode)
        if handler is None:
            log.warning("unknown mode %s, falling back to translate", mode)
            handler = _handle_translate

        try:
            res = await handler(self, text, src, dst, asr_res.lang, session_id)
        except ProviderError as e:
            log.warning("mode %s failed: %s", mode.value, e)
            await send_json(ErrOut(id=utt_id, code=ErrorCode.MT_FAIL,
                                   msg=str(e)[:80]).model_dump_json())
            tm.mt_s = time.perf_counter() - t0
            tm.total_s = time.perf_counter() - t_start
            return tm
        tm.mt_s = time.perf_counter() - t0

        if res.err_code is not None:
            await send_json(ErrOut(id=utt_id, code=res.err_code,
                                   msg=res.err_msg[:80]).model_dump_json())
            tm.total_s = time.perf_counter() - t_start
            return tm

        # 上屏文本先发（设备端第二行显示）。字段仍复用 mt 帧，
        # 对设备端来说"服务端返回的可显示文本"语义是一致的，
        # 不必为聊天模式新增一种帧类型。
        await send_json(
            MtOut(id=utt_id, text=res.shown, frm=res.src_lang,
                  to=res.dst_lang).model_dump_json()
        )

        # ---------- 4. TTS ----------
        # 朗读用的是 res.text：翻译模式下它与 shown 相同，
        # 聊天模式下也可能不同（比如上屏带标点、朗读去掉）。
        speak_text = res.text
        tts_lang = res.dst_lang if res.dst_lang in ("zh", "en") else "en"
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
                    speak_text, tts_lang, voice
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
                pcm_out = await self.tts.synthesize(speak_text, tts_lang, voice)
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
                     speak_text[:60])

        await send_json(
            TtsEndOut(id=utt_id, bytes=sent_bytes).model_dump_json()
        )

        tm.total_s = time.perf_counter() - t_start
        return tm


# ============================ 模式 handler ============================
#
# handler 契约：
#   入参: pipeline 实例 / 识别文本 / 源语言 / 目标语言 / ASR 判定语种 / 会话 id
#   返回: _ModeResult
# 抛 ProviderError 表示失败，主流程会转成 err 帧。
#
# 加新模式的步骤：
#   1. 写一个 async 函数，签名同上
#   2. 在下面的 _HANDLERS 里注册
#   3. 设备端 ws_protocol.h 的 ws_mode_t 加一项（枚举 + 名字表）
#   4. 服务端 protocol.py 的 ServiceMode 加一项
# 主流程一行都不用改。


@dataclass
class _ModeResult:
    """模式处理的产物。

    text      —— 送去 TTS 朗读的文本
    shown     —— 上屏文本（设备第二行）。翻译模式下与 text 相同；
                 聊天模式下可能要做长度控制。
    src_lang  —— 回传给设备的"源语言"字段（仅用于显示/调试）
    dst_lang  —— 回复的语言，决定 TTS 用什么音色
    err_code  —— 非 None 表示这一轮失败，主流程据此发 err 帧
    err_msg   —— 失败原因（给日志和用户看的短句）
    """
    text: str = ""
    shown: str = ""
    src_lang: str = "auto"
    dst_lang: str = "en"
    err_code: Optional[ErrorCode] = None
    err_msg: str = ""


async def _handle_translate(p: Pipeline, text: str, src: str, dst: str,
                            asr_lang: str, session_id: str) -> _ModeResult:
    """翻译模式：识别文本 -> 翻译成目标语言。

    源语言未知时用 ASR 判定的结果，避免让模型再猜一次。
    """
    mt_src = src if src != "auto" else (asr_lang or "auto")

    try:
        mt_res = await p.mt.translate(text, mt_src, dst)
    except ProviderError as e:
        # 翻译失败不终止整轮：设备仍能显示原文
        return _ModeResult(err_code=ErrorCode.MT_FAIL, err_msg=str(e))

    out = (mt_res.text or "").strip()
    if not out:
        return _ModeResult(err_code=ErrorCode.MT_FAIL,
                           err_msg="empty translation")

    return _ModeResult(text=out, shown=out, src_lang=mt_src, dst_lang=dst)


async def _handle_chat(p: Pipeline, text: str, src: str, dst: str,
                       asr_lang: str, session_id: str) -> _ModeResult:
    """AI 聊天模式：识别文本 -> 对话回复。

    与翻译的区别：
    - 有上下文（session_id 隔离不同设备的对话历史）
    - 回复语言跟随用户说的语言（中文问就中文答），不强制转成 dst
    """
    if p.chat is None:
        return _ModeResult(err_code=ErrorCode.INTERNAL,
                           err_msg="chat provider not configured")

    # 回复语言：优先用 ASR 判定的语种；判不出来时按目标语言走。
    # 这样"用中文问就中文答"，符合聊天的直觉（翻译模式才有明确的 to）。
    reply_lang = asr_lang if asr_lang in ("zh", "en") else (
        dst if dst in ("zh", "en") else "zh"
    )

    try:
        res = await p.chat.reply(text, session_id=session_id)
    except ProviderError as e:
        return _ModeResult(err_code=ErrorCode.MT_FAIL, err_msg=str(e))

    out = (res.text or "").strip()
    if not out:
        return _ModeResult(err_code=ErrorCode.MT_FAIL, err_msg="empty reply")

    # 源/目标语言都填回复语言：聊天是"同语言对话"，
    # 不是"A 语言转 B 语言"。这样 mt 帧里的 frm/to 显示成 zh->zh，
    # 比 auto->en 更符合实际（设备端也只是拿来显示）。
    lang = reply_lang if reply_lang in ("zh", "en") else "zh"
    return _ModeResult(text=out, shown=out, src_lang=lang, dst_lang=lang)


# 模式 -> handler 的注册表。
_HANDLERS: dict[ServiceMode, Callable[..., Awaitable[_ModeResult]]] = {
    ServiceMode.TRANSLATE: _handle_translate,
    ServiceMode.CHAT: _handle_chat,
}
