"""DeepSeek TTS 适配器（文字转语音）。

接口：POST {base}/v1/tools/tts
- JSON body: {"text": "...", "voice_id": "stella", "format": "pcm"}
- 响应体直接是音频流（不是 JSON）

**format=pcm 正好是设备要的格式**：16bit 单声道 24kHz 裸 PCM。
这带来一个很大的好处 —— 不需要 edge-tts，也不需要 ffmpeg/miniaudio 解码 MP3，
少两个外部依赖，容器里部署更省事。

音色只有两个：
- stella：女声（默认）
- tide：男声
语种自动从文本判定，没有 language 参数。

计费：每 1 万字符 $0.225（限时五折），中文字符按 2 个计。
"""
from __future__ import annotations

import asyncio

import httpx

from ..base import ProviderError

TARGET_RATE = 24000
DEFAULT_VOICE = "stella"
VALID_VOICES = {"stella", "tide"}


class DeepSeekTts:
    name = "deepseek"

    def __init__(self, api_key: str, base: str = "https://api.deepseek.com",
                 voice: str = DEFAULT_VOICE, timeout: float = 30.0):
        if not api_key:
            raise ProviderError("deepseek-tts: missing api key")
        self._key = api_key
        self._url = f"{base.rstrip('/')}/v1/tools/tts"
        self._timeout = timeout
        # 配置里写的音色不在白名单就退回默认，避免请求被 400
        self._voice = voice if voice in VALID_VOICES else DEFAULT_VOICE
        self._client = httpx.AsyncClient(timeout=timeout, http2=False)

    async def close(self) -> None:
        await self._client.aclose()

    async def synthesize(self, text: str, lang: str = "zh",
                         voice: str | None = None) -> bytes:
        text = (text or "").strip()
        if not text:
            return b""

        # 调用方可以按需指定音色（协议里的 voice 字段），非法值忽略
        use_voice = voice if voice in VALID_VOICES else self._voice

        body = {
            "text": text,
            "voice_id": use_voice,
            "format": "pcm",     # 直接给设备能播的裸 PCM
        }
        headers = {
            "Authorization": f"Bearer {self._key}",
            "Content-Type": "application/json",
        }

        try:
            resp = await self._client.post(self._url, json=body, headers=headers)
        except httpx.HTTPError as e:
            raise ProviderError(f"deepseek-tts: network error: {e}") from e

        if resp.status_code != 200:
            raise ProviderError(
                f"deepseek-tts: http {resp.status_code}: {resp.text[:200]}"
            )

        pcm = resp.content
        if not pcm:
            raise ProviderError("deepseek-tts: empty audio")

        # 万一服务端忽略了 format 参数返回 WAV，前面会有 RIFF 头。
        # 剥掉它，否则设备会把文件头当成噪声播出来。
        if pcm[:4] == b"RIFF":
            idx = pcm.find(b"data")
            if idx > 0:
                pcm = pcm[idx + 8:]

        return pcm

    async def synthesize_stream(self, text: str, lang: str = "zh",
                                voice: str | None = None):
        """整段合成后按 20ms 切块下发。

        文档说响应本身是流式的，但 httpx 的非流式 post 会等整段拿到。
        对本地播放体验影响不大（合成本身很快），换真实的增量下发
        需要改成 client.stream()，等有性能需求再说。
        """
        pcm = await self.synthesize(text, lang, voice)
        step = TARGET_RATE // 50 * 2   # 20ms = 960 字节
        for i in range(0, len(pcm), step):
            yield pcm[i:i + step]
            await asyncio.sleep(0)
