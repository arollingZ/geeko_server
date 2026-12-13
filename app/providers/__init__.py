"""供应商工厂：按配置装配具体实现。

新增一家只需在这里加一个分支，业务代码不受影响。
"""
from __future__ import annotations

import logging

from ..config import Settings
from .base import AsrProvider, MtProvider, ProviderError, TtsProvider
from .chat.base import ChatProvider

log = logging.getLogger(__name__)


def build_asr(s: Settings) -> AsrProvider:
    name = s.asr_provider.lower()
    if name == "siliconflow":
        from .asr.siliconflow import SiliconFlowAsr
        return SiliconFlowAsr(s.siliconflow_api_key, s.siliconflow_base, s.asr_model)
    if name == "deepseek":
        # 与翻译共用一把 Key，省一次注册和一份配额管理
        from .asr.deepseek import DeepSeekAsr
        return DeepSeekAsr(s.deepseek_api_key, s.deepseek_base, s.mt_timeout_s)
    if name == "mock":
        from .asr.mock import MockAsr
        return MockAsr()
    raise ProviderError(f"unknown asr provider: {name}")


def build_mt(s: Settings) -> MtProvider:
    name = s.mt_provider.lower()
    if name == "deepseek":
        from .mt.deepseek import DeepSeekMt
        return DeepSeekMt(
            s.deepseek_api_key, s.deepseek_base, s.mt_model,
            s.mt_temperature, s.mt_timeout_s,
        )
    if name == "mock":
        from .mt.mock import MockMt
        return MockMt()
    raise ProviderError(f"unknown mt provider: {name}")


def build_tts(s: Settings) -> TtsProvider:
    name = s.tts_provider.lower()
    if name == "edge":
        from .tts.edge import EdgeTts
        return EdgeTts(s.tts_voice, s.tts_voice_en, s.tts_timeout_s)
    if name == "deepseek":
        # 输出即 24k 单声道裸 PCM，不需要 mp3 解码器
        from .tts.deepseek import DeepSeekTts
        return DeepSeekTts(s.deepseek_api_key, s.deepseek_base,
                           s.deepseek_tts_voice, s.tts_timeout_s)
    if name == "mock":
        from .tts.mock import MockTts
        return MockTts()
    raise ProviderError(f"unknown tts provider: {name}")


def build_all(s: Settings) -> tuple[AsrProvider, MtProvider, TtsProvider]:
    """构建三件套。某个真实供应商初始化失败时自动回退到 mock 并告警，

    这样即使 key 填错也不会导致服务起不来——设备端仍能连上并收到错误提示，
    比服务直接崩掉更好排查。
    """
    def _safe(factory, kind: str, cfg_name: str):
        try:
            return factory(s)
        except Exception as e:
            log.warning("%s provider '%s' failed (%s), fallback to mock",
                        kind, cfg_name, e)
            if kind == "asr":
                from .asr.mock import MockAsr
                return MockAsr()
            if kind == "mt":
                from .mt.mock import MockMt
                return MockMt()
            from .tts.mock import MockTts
            return MockTts()

    asr = _safe(build_asr, "asr", s.asr_provider)
    mt = _safe(build_mt, "mt", s.mt_provider)
    tts = _safe(build_tts, "tts", s.tts_provider)
    return asr, mt, tts


def build_chat_safe(s: Settings) -> ChatProvider | None:
    """构建聊天能力（AI 聊天模式用）。

    失败时返回 None 而不是回退到 mock：聊天没有"随便糊一个"的合理替身，
    宁可让该模式报错，也不要返回假回复误导用户。
    翻译模式不受影响（它不依赖 chat）。
    """
    try:
        from .chat import build_chat
        return build_chat(s)
    except Exception as e:
        log.warning("chat provider '%s' failed (%s), chat mode disabled",
                    s.chat_provider, e)
        return None
