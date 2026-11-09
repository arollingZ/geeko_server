"""Edge TTS 适配器（微软 Edge 在线语音合成，免费）。

输出格式问题：edge-tts 只能给 MP3/WebM，而设备端要裸 PCM。
所以这里必须解码。按依赖可用性分三级：

1. 有 miniaudio/ffmpeg → 正常解码（推荐）
2. 都没有 → 抛 ProviderError 并给出明确提示，由编排层降级到 mock 或报错

为什么不自己写 MP3 解码器：MP3 解码涉及哈夫曼表与合成滤波器组，
自己实现既不可靠也没必要，交给现成库。
"""
from __future__ import annotations

import asyncio
import io
import shutil
import subprocess

from ..base import ProviderError

TARGET_RATE = 24000


class EdgeTts:
    name = "edge"

    def __init__(self, voice_zh: str = "zh-CN-XiaoxiaoNeural",
                 voice_en: str = "en-US-AriaNeural",
                 timeout: float = 15.0):
        self._voices = {"zh": voice_zh, "en": voice_en}
        self._timeout = timeout
        self._decoder = _pick_decoder()

    # ---------------- 内部 ----------------

    def _voice_for(self, lang: str, voice: str | None) -> str:
        if voice:
            return voice
        return self._voices.get(lang, self._voices["zh"])

    async def _synth_mp3(self, text: str, voice: str) -> bytes:
        try:
            import edge_tts
        except ImportError as e:
            raise ProviderError(
                "edge-tts 未安装。请执行：pip install edge-tts"
            ) from e

        # 明确指定 mp3 输出，便于后续解码
        params = edge_tts.Communicate(text, voice, rate="+0%", volume="+0%")
        buf = bytearray()
        try:
            async for chunk in params.stream():
                if chunk["type"] == "audio":
                    buf.extend(chunk["data"])
        except Exception as e:
            raise ProviderError(f"edge: synthesis failed: {e}") from e

        if not buf:
            raise ProviderError("edge: empty audio")
        return bytes(buf)

    def _decode_to_pcm(self, mp3: bytes) -> bytes:
        if self._decoder == "ffmpeg":
            return _ffmpeg_decode(mp3, TARGET_RATE)
        if self._decoder == "miniaudio":
            return _miniaudio_decode(mp3, TARGET_RATE)
        raise ProviderError(
            "edge: 需要 MP3 解码能力。请二选一：\n"
            "  1) 安装 ffmpeg 并加入 PATH（推荐）\n"
            "  2) pip install miniaudio"
        )

    # ---------------- 对外 ----------------

    async def synthesize(self, text: str, lang: str = "zh",
                         voice: str | None = None) -> bytes:
        text = (text or "").strip()
        if not text:
            return b""
        mp3 = await self._synth_mp3(text, self._voice_for(lang, voice))
        # 解码是 CPU 密集型，放线程池避免阻塞事件循环（否则会拖慢其他设备）
        return await asyncio.to_thread(self._decode_to_pcm, mp3)

    async def synthesize_stream(self, text: str, lang: str = "zh",
                               voice: str | None = None):
        """Edge TTS 的流式是 MP3 分片，逐片解码会有接缝。

        因此这里退化为整段合成后按 20ms 切块发出：设备端的播放体验
        （首字节延迟）与真流式差别不大，因为合成本身很快。
        """
        pcm = await self.synthesize(text, lang, voice)
        step = TARGET_RATE // 50 * 2  # 20ms
        for i in range(0, len(pcm), step):
            yield pcm[i:i + step]
            await asyncio.sleep(0)  # 让出事件循环


def _pick_decoder() -> str | None:
    if shutil.which("ffmpeg"):
        return "ffmpeg"
    try:
        import miniaudio  # noqa: F401
        return "miniaudio"
    except ImportError:
        return None


def _ffmpeg_decode(data: bytes, rate: int) -> bytes:
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-i", "pipe:0",
        "-f", "s16le", "-acodec", "pcm_s16le",
        "-ac", "1", "-ar", str(rate),
        "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, input=data, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired as e:
        raise ProviderError("edge: ffmpeg decode timeout") from e
    if proc.returncode != 0:
        raise ProviderError(
            f"edge: ffmpeg failed: {proc.stderr.decode('utf-8', 'ignore')[:200]}"
        )
    return proc.stdout


def _miniaudio_decode(data: bytes, rate: int) -> bytes:
    try:
        import miniaudio
    except ImportError as e:
        raise ProviderError("edge: miniaudio not installed") from e

    decoded = miniaudio.decode(
        data,
        output_format=miniaudio.SampleFormat.SIGNED16,
        nchannels=1,
        sample_rate=rate,
    )
    return bytes(decoded.samples)
