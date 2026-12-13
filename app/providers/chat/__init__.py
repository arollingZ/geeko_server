"""Chat 供应商工厂。"""

from __future__ import annotations

from ...config import Settings
from ..base import ProviderError
from .base import ChatProvider


def build_chat(s: Settings) -> ChatProvider:
    name = s.chat_provider.lower()
    if name == "deepseek":
        from .deepseek import DeepSeekChat
        return DeepSeekChat(
            s.deepseek_api_key, s.deepseek_base, s.chat_model,
            s.chat_temperature, s.chat_max_tokens, s.chat_timeout_s,
        )
    raise ProviderError(f"unknown chat provider: {name}")
