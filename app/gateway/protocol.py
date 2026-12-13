"""WebSocket 协议定义（设备 ↔ 服务端）。

设计约束：客户端是 ESP32 上的 C 代码，用 cJSON 解析。
因此消息保持扁平、只一层嵌套、键名短、字符串短。

帧类型
------
- 文本帧：UTF-8 JSON，控制与文本结果
- 二进制帧：纯 PCM 裸数据，无头部；采样格式由 hello 握手确定

音频约定（双向一致）
--------------------
s16le / 24kHz / 单声道
设备端 ES8388 的 ADC 与 DAC 共用 LRCK，所以录音与播放必须同采样率，
24k 全程统一，格式转换（重采样、WAV 封装）全部由服务端负责。
"""
from __future__ import annotations

from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

PROTOCOL_VERSION = 1

# 设备端每帧固定发送 20ms 音频，便于对齐 I2S DMA 且控制内存
FRAME_MS = 20
SAMPLE_RATE = 24000
BYTES_PER_SAMPLE = 2
CHANNELS = 1
FRAME_BYTES = SAMPLE_RATE * FRAME_MS // 1000 * BYTES_PER_SAMPLE * CHANNELS  # 960


class MsgType(str, Enum):
    """所有文本帧的 t 字段取值。"""

    # 设备 → 服务端
    HELLO = "hello"
    UTT_START = "utt_start"
    UTT_END = "utt_end"
    ABORT = "abort"
    PING = "ping"

    # 服务端 → 设备
    HELLO_OK = "hello_ok"
    ASR = "asr"
    MT = "mt"
    TTS_BEGIN = "tts_begin"
    TTS_END = "tts_end"
    ERR = "err"
    PONG = "pong"


class ErrorCode(str, Enum):
    """错误码。设备据此决定提示文案，不含自由文本。"""

    ASR_EMPTY = "asr_empty"      # 没识别出内容（静音/太短）
    ASR_FAIL = "asr_fail"        # ASR 服务异常
    MT_FAIL = "mt_fail"          # 翻译失败
    TTS_FAIL = "tts_fail"        # 合成失败
    BUSY = "busy"                # 上一句尚未处理完
    BAD_PROTO = "bad_proto"      # 协议错误
    TOO_LONG = "too_long"        # 录音超长
    INTERNAL = "internal"        # 其他内部错误


# ============================ 设备 → 服务端 ============================


class AudioSpec(BaseModel):
    rate: int = SAMPLE_RATE
    ch: int = CHANNELS
    bits: int = 16


class HelloIn(BaseModel):
    t: Literal["hello"] = MsgType.HELLO
    ver: int = PROTOCOL_VERSION
    dev: str = Field(default="unknown", max_length=32)
    au: AudioSpec = Field(default_factory=AudioSpec)


class ServiceMode(str, Enum):
    """设备端请求的服务类型。

    设备端只负责采集与播放，"要做什么处理"由这个字段决定。
    新增一个功能模式时：
      1. 这里加一项
      2. pipeline 的 handler 注册表里加一行
    设备端同步在 ws_protocol.h 的 ws_mode_t 加一项即可。
    """

    TRANSLATE = "translate"   # 语音翻译：识别 -> 翻译 -> 合成
    CHAT = "chat"             # AI 对话：识别 -> 上下文对话 -> 合成


class UttStartIn(BaseModel):
    t: Literal["utt_start"] = MsgType.UTT_START
    id: int = Field(ge=0, le=65535)
    # 缺省 translate：兼容还没升级的老固件
    mode: ServiceMode = ServiceMode.TRANSLATE
    frm: str = Field(default="auto", alias="from", max_length=8)   # auto/zh/en
    to: str = Field(default="en", max_length=8)
    voice: Optional[str] = Field(default=None, max_length=32)

    model_config = {"populate_by_name": True}


class UttEndIn(BaseModel):
    t: Literal["utt_end"] = MsgType.UTT_END
    id: int = Field(ge=0, le=65535)


class AbortIn(BaseModel):
    t: Literal["abort"] = MsgType.ABORT
    id: int = Field(ge=0, le=65535)


class PingIn(BaseModel):
    t: Literal["ping"] = MsgType.PING


# ============================ 服务端 → 设备 ============================


class OutMsg(BaseModel):
    """所有出站消息的基类。

    统一在这里处理序列化细节，避免各调用点忘记传 by_alias 导致
    字段名对不上（例如 'from' 被写成 'frm'，设备端就解析不到了）。
    """

    def model_dump_json(self, **kwargs):  # type: ignore[override]
        kwargs.setdefault("by_alias", True)      # 用对外字段名
        kwargs.setdefault("exclude_none", True)  # 省带宽
        return super().model_dump_json(**kwargs)


class HelloOkOut(OutMsg):
    t: Literal["hello_ok"] = MsgType.HELLO_OK
    ver: int = PROTOCOL_VERSION
    sid: str
    au: AudioSpec = Field(default_factory=AudioSpec)


class AsrOut(OutMsg):
    t: Literal["asr"] = MsgType.ASR
    id: int
    text: str
    lang: str = "unknown"
    final: bool = True


class MtOut(OutMsg):
    t: Literal["mt"] = MsgType.MT
    id: int
    text: str
    frm: str = Field(default="auto", serialization_alias="from")
    to: str = "en"


class TtsBeginOut(OutMsg):
    t: Literal["tts_begin"] = MsgType.TTS_BEGIN
    id: int
    rate: int = SAMPLE_RATE
    ch: int = CHANNELS
    bits: int = 16
    bytes: int = 0            # 期望总字节数，0 表示未知（流式）


class TtsEndOut(OutMsg):
    t: Literal["tts_end"] = MsgType.TTS_END
    id: int
    bytes: int = 0            # 实际发送字节数，便于设备校验


class ErrOut(OutMsg):
    t: Literal["err"] = MsgType.ERR
    id: int = 0
    code: str = ErrorCode.INTERNAL
    msg: str = ""


class PongOut(OutMsg):
    t: Literal["pong"] = MsgType.PONG


# ============================ 编解码 ============================


class ProtocolError(Exception):
    """设备发来的消息不合法。"""

    def __init__(self, msg: str, code: ErrorCode = ErrorCode.BAD_PROTO):
        super().__init__(msg)
        self.code = code


_INBOUND = {
    MsgType.HELLO: HelloIn,
    MsgType.UTT_START: UttStartIn,
    MsgType.UTT_END: UttEndIn,
    MsgType.ABORT: AbortIn,
    MsgType.PING: PingIn,
}


def parse_inbound(raw: str) -> BaseModel:
    """把设备发来的 JSON 文本解析成对应的模型。

    只接受 _INBOUND 里登记的 t 值，其余一律拒绝——避免设备端升级后
    发出未知消息把服务端搞乱。
    """
    import json

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ProtocolError(f"invalid json: {e}") from e

    if not isinstance(data, dict):
        raise ProtocolError("message must be a json object")

    t = data.get("t")
    if not isinstance(t, str):
        raise ProtocolError("missing field: t")

    model = _INBOUND.get(t)
    if model is None:
        raise ProtocolError(f"unknown message type: {t}")

    try:
        return model.model_validate(data)
    except Exception as e:
        raise ProtocolError(f"bad {t}: {e}") from e


def dump(model: BaseModel) -> str:
    """序列化为紧凑 JSON（无空格），省带宽也方便 C 端日志阅读。"""
    return model.model_dump_json(by_alias=True, exclude_none=True)


def validate_frame_size(n: int) -> bool:
    """二进制帧尺寸是否合理。

    允许非整帧（末帧通常不满 20ms），但拒绝超过 200ms 的巨帧，
    防止设备异常时一次性灌爆内存。
    """
    return 0 < n <= FRAME_BYTES * 10
