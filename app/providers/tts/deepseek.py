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
import re

import httpx

from ..base import ProviderError

TARGET_RATE = 24000
DEFAULT_VOICE = "stella"
VALID_VOICES = {"stella", "tide"}


def is_readable(text: str) -> bool:
    """文本里有没有"能读出来"的字符。

    实测 DeepSeek TTS 对下列输入一律返回 400 "No readable text"：
        '—'  '...'  '。'  '、、、'  '   '  '\\u200b'  '?!'  '- - -'  '""'  '[]'  '{}'
    而带数字或字母的都能合成：
        '1, 2, 3, 4' → 200    'a\\u200b' → 200

    所以判据是"至少有一个字母/数字/汉字"，零宽字符和控制符不算。
    这个判断放在请求之前，比等 400 再兜底更省一次网络往返，
    也让上层能干净地走"只显示文本、不播放"的降级路径。
    """
    return re.search(r"[0-9A-Za-z\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", text) is not None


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

        # 纯标点/空白/零宽字符：TTS 一定 400，提前返回空让上层降级为"只显示文本"。
        # 返回空串而不是抛异常，是因为这不是错误——文本本身是合法结果
        # （比如用户只说了个语气词，翻译成 "..."）。
        if not is_readable(text):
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
            # 400 "No readable text" 时，把实际送进去的文本原样打出来。
            # 光看报错猜不出是什么内容被判成不可读——实测纯数字 "1, 2, 3, 4"
            # 是能合成的，所以必然是别的东西（控制符/零宽字符/纯标点等）。
            if resp.status_code == 400:
                raise ProviderError(
                    f"deepseek-tts: http 400 unreadable text "
                    f"input={text[:120]!r}"
                )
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
