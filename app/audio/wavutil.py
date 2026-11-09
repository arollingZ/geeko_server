"""音频工具：PCM 重采样、WAV 封装、基础检测。

设备端全程只发/收裸 PCM（s16le 24kHz 单声道），所有格式转换都在这里完成。
这样 ESP32 那边不需要任何音频编解码库。
"""
from __future__ import annotations

import io
import wave

import numpy as np

try:
    import soxr

    _HAS_SOXR = True
except ImportError:  # 降级：用 numpy 线性插值（质量略差但零依赖）
    _HAS_SOXR = False


def pcm16_to_float(pcm: bytes) -> np.ndarray:
    """s16le 字节流 -> float32 [-1, 1]"""
    if len(pcm) % 2:
        pcm = pcm[:-1]  # 丢掉半个样本，避免越界
    return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0


def float_to_pcm16(x: np.ndarray) -> bytes:
    """float32 [-1, 1] -> s16le，带软限幅防削顶爆音"""
    np.clip(x, -1.0, 1.0, out=x)
    return (x * 32767.0).astype("<i2").tobytes()


def resample(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
    """s16le PCM 重采样，返回 s16le。"""
    if src_rate == dst_rate:
        return pcm

    x = pcm16_to_float(pcm)
    if x.size == 0:
        return b""

    if _HAS_SOXR:
        y = soxr.resample(x, src_rate, dst_rate, quality="HQ")
    else:
        # 线性插值兜底：够 ASR 用，质量不如 soxr
        n_out = int(round(x.size * dst_rate / src_rate))
        y = np.interp(
            np.linspace(0, x.size - 1, n_out, dtype=np.float64),
            np.arange(x.size, dtype=np.float64),
            x,
        ).astype(np.float32)

    return float_to_pcm16(y)


def pcm_to_wav(pcm: bytes, rate: int, channels: int = 1) -> bytes:
    """给裸 PCM 加 44 字节 WAV 头，ASR 接口需要。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def wav_to_pcm(data: bytes) -> tuple[bytes, int, int]:
    """解析 WAV，返回 (pcm, rate, channels)。用于测试与模拟客户端。"""
    with wave.open(io.BytesIO(data), "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError(f"only 16-bit wav supported, got {w.getsampwidth()*8}-bit")
        return w.readframes(w.getnframes()), w.getframerate(), w.getnchannels()


def to_mono(pcm: bytes, channels: int) -> bytes:
    """多声道下混为单声道（取平均）。"""
    if channels <= 1:
        return pcm
    x = pcm16_to_float(pcm)
    usable = x.size - x.size % channels
    x = x[:usable].reshape(-1, channels).mean(axis=1)
    return float_to_pcm16(x.astype(np.float32))


def duration_s(pcm: bytes, rate: int, channels: int = 1) -> float:
    samples = len(pcm) // 2 // max(channels, 1)
    return samples / float(rate) if rate else 0.0


def rms(pcm: bytes) -> float:
    """归一化 RMS。用于判断是否静音。"""
    x = pcm16_to_float(pcm)
    if x.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(x))))


def is_silent(pcm: bytes, threshold: float = 0.003) -> bool:
    """粗判静音。阈值约为 -50 dBFS，正常说话通常远高于此。"""
    return rms(pcm) < threshold


def normalize(pcm: bytes, target_rms: float = 0.12, max_gain: float = 8.0) -> bytes:
    """音量归一化，提升远场/小声录音的识别率。

    只在偏小的情况下放大，不压缩大声，避免把环境噪声一起抬高。
    """
    x = pcm16_to_float(pcm)
    if x.size == 0:
        return pcm
    cur = float(np.sqrt(np.mean(np.square(x))))
    if cur < 1e-6:
        return pcm
    gain = min(target_rms / cur, max_gain)
    if gain <= 1.05:  # 已经够响，不动
        return pcm
    return float_to_pcm16(x * gain)


def highpass(pcm: bytes, rate: int, cutoff: float = 80.0) -> bytes:
    """一阶高通，滤掉直流与低频嗡声（风机、空调、手持震动）。

    很多板载麦克风的低频噪声会显著拖累 ASR，这一步成本极低。
    """
    x = pcm16_to_float(pcm)
    if x.size == 0:
        return pcm
    rc = 1.0 / (2.0 * np.pi * cutoff)
    dt = 1.0 / rate
    alpha = rc / (rc + dt)
    y = np.empty_like(x)
    prev_x = 0.0
    prev_y = 0.0
    # 纯 Python 循环对 3 秒音频（7.2 万样本）也可接受，避免引入 scipy 依赖
    for i, v in enumerate(x):
        cur = alpha * (prev_y + v - prev_x)
        y[i] = cur
        prev_x = v
        prev_y = cur
    return float_to_pcm16(y.astype(np.float32))


def trim_silence(pcm: bytes, rate: int, threshold: float = 0.005) -> bytes:
    """掐掉首尾静音（保留 100ms 余量），减少上传量并提升识别率。"""
    x = pcm16_to_float(pcm)
    if x.size == 0:
        return pcm
    win = max(1, rate // 100)  # 10ms 窗
    n = x.size // win
    if n == 0:
        return pcm
    frames = np.abs(x[: n * win]).reshape(n, win).max(axis=1)
    voiced = np.where(frames > threshold)[0]
    if voiced.size == 0:
        return b""
    pad = 10  # 前后各留 100ms
    start = max(0, (voiced[0] - pad)) * win
    end = min(n, (voiced[-1] + 1 + pad)) * win
    return float_to_pcm16(x[start:end])


def prepare_for_asr(pcm: bytes, rate: int = 24000, target_rate: int = 16000) -> bytes:
    """录音 -> ASR 可直接消费的 WAV。

    串起整条预处理：高通 -> 归一化 -> 掐静音 -> 重采样 -> 封 WAV。
    顺序有讲究：先滤低频再归一化，否则低频会把 RMS 抬高导致归一化不足。
    """
    if not pcm:
        return b""
    y = highpass(pcm, rate)
    y = normalize(y)
    y = trim_silence(y, rate)
    if not y:
        return b""
    y = resample(y, rate, target_rate)
    return pcm_to_wav(y, target_rate, 1)
