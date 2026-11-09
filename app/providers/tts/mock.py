"""Mock TTS：按文本长度生成正弦波，用于验证播放链路与时长是否合理。"""
from __future__ import annotations

import asyncio
import math

import numpy as np

SAMPLE_RATE = 24000


class MockTts:
    name = "mock"

    def __init__(self, delay: float = 0.1, tone_hz: float = 1000.0):
        self._delay = delay
        self._tone_hz = tone_hz

    def _make_pcm(self, text: str) -> bytes:
        seconds = min(max(len(text) * 0.12, 0.4), 10.0)
        n = int(SAMPLE_RATE * seconds)
        t = np.arange(n, dtype=np.float32) / SAMPLE_RATE
        wave = np.sin(2 * math.pi * self._tone_hz * t) * 0.25
        # 首尾各 20ms 淡入淡出，避免"啪"的爆音
        fade = int(SAMPLE_RATE * 0.02)
        if n > 2 * fade:
            ramp = np.linspace(0, 1, fade, dtype=np.float32)
            wave[:fade] *= ramp
            wave[-fade:] *= ramp[::-1]
        return (wave * 32767).astype("<i2").tobytes()

    async def synthesize(self, text: str, lang: str = "zh",
                         voice: str | None = None) -> bytes:
        await asyncio.sleep(self._delay)
        return self._make_pcm(text)

    async def synthesize_stream(self, text: str, lang: str = "zh",
                               voice: str | None = None):
        pcm = await self.synthesize(text, lang, voice)
        step = SAMPLE_RATE // 50 * 2  # 每块 20ms，模拟真实流式节奏
        for i in range(0, len(pcm), step):
            yield pcm[i:i + step]
            await asyncio.sleep(0.02)
