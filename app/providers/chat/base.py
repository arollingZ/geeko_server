"""对话（Chat）供应商抽象。

与翻译（MT）的区别：
- MT 是"文本 -> 文本"的有损转换，无状态、无上下文
- Chat 是"文本 -> 回复"，有上下文（多轮对话），需要维护会话历史

设备端每次录音是一轮，但同一个 WebSocket 会话里的多轮应该能连贯对话，
所以这里用「会话 ID」把历史分开存。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable


@dataclass
class ChatResult:
    text: str
    lang: str = "zh"


@runtime_checkable
class ChatProvider(Protocol):
    name: str

    async def reply(self, text: str, session_id: str = "",
                    system: str | None = None) -> ChatResult:
        """根据用户输入生成一轮回复。

        session_id 用于区分不同设备的对话历史；空串表示不保留上下文。
        """
        ...

    def reset(self, session_id: str = "") -> None:
        """清空某个会话的历史（用户切换模式或主动重置时调用）。"""
        ...
