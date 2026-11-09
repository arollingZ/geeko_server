"""Mock ASR：不调用外部 API，返回固定文本。

价值：API Key 未配或网络不通时，仍能验证「协议 → 编排 → 回传」全链路，
把播放是否顺畅、文本是否及时上屏这些体验问题提前暴露。
"""
from __future__ import annotations

import asyncio

from ..base import AsrResult


class MockAsr:
    name = "mock"

    def __init__(self, text: str = "你好，今天天气不错。", lang: str = "zh",
                 delay: float = 0.15):
        self._text = text
        self._lang = lang
        self._delay = delay

    async def transcribe(self, wav: bytes) -> AsrResult:
        await asyncio.sleep(self._delay)  # 模拟网络往返
        # 用音频长度粗略反映"听到了多久"，便于肉眼确认数据真的传上来了
        approx = max(0.0, (len(wav) - 44) / 2 / 16000)
        return AsrResult(text=self._text, lang=self._lang, duration=approx)
