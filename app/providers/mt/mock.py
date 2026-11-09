"""Mock 翻译：给原文加语言标记前缀，便于一眼看出走的是 mock。"""
from __future__ import annotations

import asyncio

from ..base import MtResult


class MockMt:
    name = "mock"

    def __init__(self, delay: float = 0.2):
        self._delay = delay

    async def translate(self, text: str, src: str, dst: str) -> MtResult:
        await asyncio.sleep(self._delay)
        return MtResult(text=f"[{dst}] {text}", src_lang=src, dst_lang=dst)
