"""核心逻辑单元测试（标准库 unittest，零额外依赖）。

只测纯逻辑，不依赖网络和外部 API，所以无 Key、无硬件时随时可跑：

    python -m unittest discover -s tests -v
    # 或
    python tests/test_core.py

如果用 pytest 也可以：pytest tests/ -v
"""
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.audio import wavutil
from app.gateway.protocol import (
    FRAME_BYTES, AsrOut, ErrorCode, ErrOut, HelloIn, MtOut, ProtocolError,
    UttStartIn, parse_inbound, validate_frame_size,
)
from app.pipeline.orchestrator import Pipeline
from app.providers.asr.mock import MockAsr
from app.providers.base import ProviderError
from app.providers.mt.mock import MockMt
from app.providers.tts.mock import MockTts

SR = 24000


def tone(seconds: float, hz: float = 440.0, amp: float = 0.3) -> bytes:
    n = int(SR * seconds)
    t = np.arange(n, dtype=np.float32) / SR
    return (np.sin(2 * np.pi * hz * t) * amp * 32767).astype("<i2").tobytes()


class Recorder:
    """收集服务端要发出的消息，便于断言时序与内容。"""

    def __init__(self):
        self.json: list[dict] = []
        self.audio = bytearray()

    async def send_json(self, text: str):
        self.json.append(json.loads(text))

    async def send_bin(self, data: bytes):
        self.audio.extend(data)

    @property
    def types(self) -> list[str]:
        return [m["t"] for m in self.json]


def run_pipeline(pcm: bytes, stream: bool = False, **kw):
    rec = Recorder()
    pipe = Pipeline(
        asr=kw.get("asr") or MockAsr(),
        mt=kw.get("mt") or MockMt(),
        tts=kw.get("tts") or MockTts(),
        sample_rate=SR, send_asr_first=True, tts_stream=stream,
    )
    tm = asyncio.run(pipe.run(pcm, 1, "zh", "en", None,
                              rec.send_json, rec.send_bin))
    return rec, tm


# ==================== 协议 ====================


class TestProtocol(unittest.TestCase):
    def test_frame_size_matches_20ms(self):
        # 960 字节 = 20ms @ 24kHz/16bit/mono，设备端按此切帧
        self.assertEqual(FRAME_BYTES, 960)

    def test_parse_hello(self):
        m = parse_inbound('{"t":"hello","ver":1,"dev":"esp32-x"}')
        self.assertIsInstance(m, HelloIn)
        self.assertEqual(m.dev, "esp32-x")
        self.assertEqual(m.au.rate, 24000)

    def test_parse_utt_start_from_alias(self):
        # 设备端发 'from'，Python 侧字段名是 frm，必须正确映射
        m = parse_inbound('{"t":"utt_start","id":7,"from":"zh","to":"en"}')
        self.assertIsInstance(m, UttStartIn)
        self.assertEqual(m.frm, "zh")
        self.assertEqual(m.to, "en")

    def test_parse_rejects_bad(self):
        for raw in [
            "not json",
            '{"no_type":1}',
            '{"t":"unknown_type"}',
            '{"t":"utt_start"}',
            '{"t":"utt_start","id":99999}',
        ]:
            with self.subTest(raw=raw):
                with self.assertRaises(ProtocolError):
                    parse_inbound(raw)

    def test_outbound_uses_public_field_names(self):
        # 'from' 必须是 'from'，不能是 'frm'，否则设备端解析不到
        payload = json.loads(MtOut(id=1, text="hi", frm="zh", to="en").model_dump_json())
        self.assertEqual(payload["from"], "zh")
        self.assertNotIn("frm", payload)

    def test_outbound_error_code_is_string(self):
        err = json.loads(ErrOut(id=1, code=ErrorCode.BUSY, msg="x").model_dump_json())
        self.assertEqual(err["code"], "busy")

    def test_outbound_drops_none(self):
        payload = json.loads(AsrOut(id=1, text="hi").model_dump_json())
        self.assertNotIn("msg", payload)

    def test_validate_frame_size(self):
        self.assertTrue(validate_frame_size(960))
        self.assertTrue(validate_frame_size(480))   # 末帧可不填满
        self.assertFalse(validate_frame_size(0))
        self.assertFalse(validate_frame_size(FRAME_BYTES * 11))  # 拒绝巨帧


# ==================== 音频 ====================


class TestAudio(unittest.TestCase):
    def test_resample_length(self):
        out = wavutil.resample(tone(1.0), SR, 16000)
        self.assertLessEqual(abs(len(out) // 2 - 16000), 2)

    def test_pcm_wav_roundtrip(self):
        pcm = tone(0.5)
        data = wavutil.pcm_to_wav(pcm, SR)
        self.assertEqual(len(data), len(pcm) + 44)   # 44 字节标准头
        back, rate, ch = wavutil.wav_to_pcm(data)
        self.assertEqual(back, pcm)
        self.assertEqual((rate, ch), (SR, 1))

    def test_to_mono_from_stereo(self):
        left = tone(0.2)
        inter = np.frombuffer(left, dtype="<i2")
        stereo = np.empty(inter.size * 2, dtype="<i2")
        stereo[0::2] = inter
        stereo[1::2] = inter
        mono = wavutil.to_mono(stereo.tobytes(), 2)
        self.assertEqual(len(mono), len(left))

    def test_duration(self):
        self.assertAlmostEqual(wavutil.duration_s(tone(1.5), SR), 1.5, places=3)

    def test_silence_detection(self):
        self.assertTrue(wavutil.is_silent(b"\x00\x00" * 12000))
        self.assertFalse(wavutil.is_silent(tone(0.5)))

    def test_highpass_removes_dc(self):
        dc = (np.ones(SR, dtype=np.int16) * 5000).astype("<i2").tobytes()
        out = wavutil.highpass(dc, SR, cutoff=80.0)
        self.assertLess(wavutil.rms(out), 0.02)

    def test_normalize_boosts_quiet_audio(self):
        quiet = tone(0.5, amp=0.01)
        out = wavutil.normalize(quiet, target_rms=0.12)
        self.assertGreater(wavutil.rms(out), wavutil.rms(quiet) * 2)

    def test_trim_silence_cuts_padding(self):
        pcm = b"\x00\x00" * 12000 + tone(0.5) + b"\x00\x00" * 12000
        out = wavutil.trim_silence(pcm, SR)
        self.assertLess(wavutil.duration_s(out, SR), wavutil.duration_s(pcm, SR))
        self.assertGreater(wavutil.duration_s(out, SR), 0.3)

    def test_prepare_for_asr_produces_16k_wav(self):
        wav = wavutil.prepare_for_asr(tone(1.0), SR, 16000)
        _, rate, ch = wavutil.wav_to_pcm(wav)
        self.assertEqual((rate, ch), (16000, 1))

    def test_prepare_for_asr_empty_input(self):
        self.assertEqual(wavutil.prepare_for_asr(b"", SR), b"")
        # 全静音应被掐掉，返回空
        self.assertEqual(wavutil.prepare_for_asr(b"\x00\x00" * 24000, SR), b"")


# ==================== 流水线 ====================


class FailAsr:
    name = "fail"

    async def transcribe(self, wav):
        raise ProviderError("boom")


class FailMt:
    name = "fail"

    async def translate(self, text, src, dst):
        raise ProviderError("boom")


class FailTts:
    name = "fail"

    async def synthesize(self, text, lang="zh", voice=None):
        raise ProviderError("boom")

    async def synthesize_stream(self, text, lang="zh", voice=None):
        raise ProviderError("boom")
        yield b""


class TestPipeline(unittest.TestCase):
    def test_happy_path_order(self):
        rec, tm = run_pipeline(tone(1.0))
        # 顺序必须是 asr → mt → tts_begin → tts_end
        self.assertEqual(rec.types, ["asr", "mt", "tts_begin", "tts_end"])
        self.assertGreater(len(rec.audio), 0)
        self.assertGreater(tm.audio_out_s, 0)

    def test_asr_first_gives_early_feedback(self):
        """识别结果必须先发出，这是降低主观等待的关键设计。"""
        rec, _ = run_pipeline(tone(1.0))
        self.assertEqual(rec.json[0]["t"], "asr")

    def test_rejects_silence(self):
        rec, _ = run_pipeline(b"\x00\x00" * 24000)
        self.assertEqual(rec.json[0]["code"], "asr_empty")
        self.assertEqual(len(rec.audio), 0)

    def test_asr_failure_stops_pipeline(self):
        rec, _ = run_pipeline(tone(1.0), asr=FailAsr())
        self.assertEqual(rec.json[0]["code"], "asr_fail")
        self.assertEqual(len(rec.audio), 0)

    def test_mt_failure_keeps_asr_text(self):
        """翻译失败不能让整次交互白费：ASR 文本已先上屏。"""
        rec, _ = run_pipeline(tone(1.0), mt=FailMt())
        self.assertIn("asr", rec.types)
        self.assertEqual(rec.json[-1]["code"], "mt_fail")

    def test_tts_failure_keeps_both_texts(self):
        rec, _ = run_pipeline(tone(1.0), stream=True, tts=FailTts())
        self.assertIn("asr", rec.types)
        self.assertIn("mt", rec.types)
        self.assertEqual(rec.json[-1]["code"], "tts_fail")

    def test_stream_mode(self):
        rec, _ = run_pipeline(tone(1.0), stream=True)
        self.assertEqual(rec.types, ["asr", "mt", "tts_begin", "tts_end"])
        self.assertGreater(len(rec.audio), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
