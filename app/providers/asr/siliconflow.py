"""硅基流动 SenseVoice ASR 适配器。

接口：POST {base}/audio/transcriptions  (multipart/form-data)
- file: 音频文件（wav）
- model: FunAudioLLM/SenseVoiceSmall
返回：{"text": "..."}

兼容 OpenAI 的 transcriptions 格式，所以将来换 OpenAI Whisper 只需改 base 和 model。
"""
from __future__ import annotations

import time

import httpx

from ..base import AsrResult, ProviderError


class SiliconFlowAsr:
    name = "siliconflow"

    def __init__(self, api_key: str, base: str = "https://api.siliconflow.cn/v1",
                 model: str = "FunAudioLLM/SenseVoiceSmall", timeout: float = 30.0):
        if not api_key:
            raise ProviderError("siliconflow: missing api key")
        self._key = api_key
        self._url = f"{base.rstrip('/')}/audio/transcriptions"
        self._model = model
        self._timeout = timeout
        # 复用连接：连续对话时省掉 TLS 握手，实测能省 50~150ms
        self._client = httpx.AsyncClient(timeout=timeout, http2=False)

    async def close(self) -> None:
        await self._client.aclose()

    async def transcribe(self, wav: bytes) -> AsrResult:
        if not wav:
            raise ProviderError("siliconflow: empty audio")

        files = {"file": ("audio.wav", wav, "audio/wav")}
        data = {"model": self._model}
        headers = {"Authorization": f"Bearer {self._key}"}

        t0 = time.perf_counter()
        try:
            resp = await self._client.post(self._url, files=files, data=data,
                                           headers=headers)
        except httpx.HTTPError as e:
            raise ProviderError(f"siliconflow: network error: {e}") from e

        if resp.status_code != 200:
            raise ProviderError(
                f"siliconflow: http {resp.status_code}: {resp.text[:200]}"
            )

        try:
            payload = resp.json()
        except ValueError as e:
            raise ProviderError(f"siliconflow: bad json: {e}") from e

        text = (payload.get("text") or "").strip()
        elapsed = time.perf_counter() - t0

        return AsrResult(
            text=text,
            lang=_guess_lang(text),
            duration=elapsed,
        )


def _guess_lang(text: str) -> str:
    """粗判语种：含中日韩字符则视为中文，仅含 ASCII 字母则英文。

    SenseVoice 本身能返回语种，但当前接口只给 text，所以这里做启发式判断。
    只用于给翻译 prompt 提供提示，判断错也不致命（翻译端还会再判一次）。
    """
    if not text:
        return "unknown"
    for ch in text:
        code = ord(ch)
        if 0x4E00 <= code <= 0x9FFF:      # CJK 统一汉字
            return "zh"
        if 0x3040 <= code <= 0x30FF:      # 日文假名
            return "ja"
    if any("a" <= c.lower() <= "z" for c in text):
        return "en"
    return "unknown"
