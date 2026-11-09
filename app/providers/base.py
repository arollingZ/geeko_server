"""供应商抽象基类。

三家（ASR / 翻译 / TTS）都按同一模式封装，便于：
1. 用 mock 在没有任何 API Key 的情况下跑通全链路
2. 换供应商只改配置，不动业务代码
3. 加降级链时组合多个实现
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import AsyncIterator, Protocol, runtime_checkable


class ProviderError(Exception):
    """供应商调用失败。上层据此决定降级还是报错。"""


@dataclass
class AsrResult:
    text: str
    lang: str = "unknown"      # zh / en / unknown
    duration: float = 0.0


@dataclass
class MtResult:
    text: str
    src_lang: str = "auto"
    dst_lang: str = "en"


@runtime_checkable
class AsrProvider(Protocol):
    name: str

    async def transcribe(self, wav: bytes) -> AsrResult:
        """wav 为带头的 PCM（16kHz 单声道 16bit），返回识别文本。"""
        ...


@runtime_checkable
class MtProvider(Protocol):
    name: str

    async def translate(self, text: str, src: str, dst: str) -> MtResult:
        """src 可为 auto；实现方负责判断源语言。"""
        ...


@runtime_checkable
class TtsProvider(Protocol):
    name: str

    async def synthesize(self, text: str, lang: str = "zh",
                         voice: str | None = None) -> bytes:
        """整段合成，返回 s16le PCM（24kHz 单声道）。"""
        ...

    def synthesize_stream(self, text: str, lang: str = "zh",
                          voice: str | None = None) -> AsyncIterator[bytes]:
        """流式合成，逐个 yield PCM 块。默认实现退化为整段合成后一次性返回。"""
        ...
