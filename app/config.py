"""配置：从 .env 或环境变量读取，全部带默认值以便用 mock 模式直接启动。"""
from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # ---------------- 服务 ----------------
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "INFO"

    # ---------------- 供应商选择 ----------------
    # 默认走 DeepSeek 三合一（一把 Key 覆盖识别/翻译/合成）。
    # 想用 mock 跑离线链路，在 .env 里显式写 *_PROVIDER=mock 即可。
    # mock / siliconflow / deepseek
    asr_provider: str = "deepseek"
    # mock / deepseek
    mt_provider: str = "deepseek"
    # mock / edge / deepseek
    tts_provider: str = "deepseek"

    # ---------------- 语音识别：硅基流动 ----------------
    siliconflow_api_key: str = ""
    siliconflow_base: str = "https://api.siliconflow.cn/v1"
    asr_model: str = "FunAudioLLM/SenseVoiceSmall"

    # ---------------- 翻译：DeepSeek ----------------
    deepseek_api_key: str = ""
    deepseek_base: str = "https://api.deepseek.com"
    # 官方现用模型名是 deepseek-flash；旧的 deepseek-v4-flash 已退役，
    # 虽然仍被接受，但请求会被转到 V4.1-Flash 计费，不如直接写新名字。
    mt_model: str = "deepseek-flash"
    mt_temperature: float = 0.3
    mt_timeout_s: float = 15.0

    # ---------------- 语音合成：DeepSeek ----------------
    # 只有 stella（女）/ tide（男）两个音色
    deepseek_tts_voice: str = "stella"

    # ---------------- AI 聊天模式（2026-12-13 新增） ----------------
    # 与翻译共用同一把 DeepSeek Key
    chat_provider: str = "deepseek"      # deepseek
    chat_model: str = "deepseek-flash"
    chat_temperature: float = 0.7        # 比翻译高，聊天需要一点随机性
    chat_max_tokens: int = 400
    chat_timeout_s: float = 20.0         # 比翻译宽松，聊天回复更长

    # ---------------- 语音合成：Edge TTS ----------------
    tts_voice: str = "zh-CN-XiaoxiaoNeural"
    tts_voice_en: str = "en-US-AriaNeural"
    tts_timeout_s: float = 15.0

    # ---------------- 音频与限额 ----------------
    # 单次录音上限（秒）。超过则返回 too_long，防止设备异常灌爆内存。
    max_utterance_s: float = 30.0
    # 允许的最短录音（秒），低于此值直接 asr_empty，省一次 API 调用
    min_utterance_s: float = 0.3

    # ---------------- 流水线 ----------------
    # 是否把识别结果先回传（强烈建议开启，显著降低主观等待）
    send_asr_first: bool = True
    # TTS 是否流式转发（边合成边下发），需 provider 支持
    tts_stream: bool = True


@lru_cache
def get_settings() -> Settings:
    return Settings()
