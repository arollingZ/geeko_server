"""DeepSeek ASR 适配器（语音转文字）。

接口：POST {base}/v1/tools/asr
- multipart/form-data，音频放在 file 字段
- 支持 16bit PCM WAV / Ogg Opus，采样率 8k/16k/22.05k/24k/32k/44.1k/48k
- 单次最长 120 秒、最大 8 MiB
- 返回 {"request_id": "...", "text": "...", "duration_ms": 3200}

注意：**没有 language 参数**，语种由服务端从音频自动判定。
所以 AsrResult.lang 只能按检测结果给，拿不到时返回 "unknown"，
上层 pipeline 会退回用 utt_start 里的 from。

为什么值得用它：与翻译共用同一个 API Key，少注册一家、少配一把钥匙；
按音频时长计费（$0.058/小时，限时价），一句话的成本可以忽略。
"""
from __future__ import annotations

import time

import httpx

from ..base import AsrResult, ProviderError


class DeepSeekAsr:
    name = "deepseek"

    def __init__(self, api_key: str, base: str = "https://api.deepseek.com",
                 timeout: float = 30.0):
        if not api_key:
            raise ProviderError("deepseek-asr: missing api key")
        self._key = api_key
        # 文档给的路径自带 /v1，这里不再重复拼接，避免出现 /v1/v1
        self._url = f"{base.rstrip('/')}/v1/tools/asr"
        self._timeout = timeout
        self._client = httpx.AsyncClient(timeout=timeout, http2=False)

    async def close(self) -> None:
        await self._client.aclose()

    async def transcribe(self, wav: bytes) -> AsrResult:
        if not wav:
            raise ProviderError("deepseek-asr: empty audio")

        files = {"file": ("audio.wav", wav, "audio/wav")}
        headers = {"Authorization": f"Bearer {self._key}"}

        t0 = time.perf_counter()
        try:
            resp = await self._client.post(self._url, files=files,
                                           headers=headers)
        except httpx.HTTPError as e:
            raise ProviderError(f"deepseek-asr: network error: {e}") from e

        # 429 表示并发超限（每账号最多 50 个在途），503 是服务忙，
        # 这两种都是暂时的，交给上层决定是否重试，不要把文本丢掉
        if resp.status_code != 200:
            raise ProviderError(
                f"deepseek-asr: http {resp.status_code}: {resp.text[:200]}"
            )

        try:
            payload = resp.json()
        except ValueError as e:
            raise ProviderError(f"deepseek-asr: bad json: {e}") from e

        text = (payload.get("text") or "").strip()
        duration_ms = payload.get("duration_ms") or 0
        elapsed = time.perf_counter() - t0

        # 接口不返回语种，保持 unknown 让 pipeline 用请求里的 from
        return AsrResult(text=text, lang="unknown",
                         duration=float(duration_ms) / 1000.0 or elapsed)
