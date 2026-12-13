"""桌面模拟客户端：扮演 ESP32 设备，与真实服务端走同一套协议。

硬件未就绪时，这是验证服务端最有效的工具：
- 按实时速率发送 PCM（模拟真实录音节奏，而不是一次性灌完）
- 打印各阶段延迟，一眼看出瓶颈在哪
- 把返回的 PCM 存成 wav，可直接用播放器听效果

用法：
    python tools/sim_client.py --synth --seconds 3 --from zh --to en
    python tools/sim_client.py --wav test_zh.wav --from zh --to en
    python tools/sim_client.py --url ws://192.168.1.10:8000/ws --wav x.wav

注意：本脚本会清掉 http_proxy 等环境变量。因为连接的是本机/局域网服务，
走系统代理必然失败（实测返回 502）。真实设备当然没有代理，行为一致。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 必须在 import websockets 之前清理，否则它会缓存代理配置
for _k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
           "all_proxy", "ALL_PROXY", "ws_proxy", "wss_proxy"):
    os.environ.pop(_k, None)

import websockets  # noqa: E402

SAMPLE_RATE = 24000
FRAME_MS = 20
FRAME_BYTES = SAMPLE_RATE * FRAME_MS // 1000 * 2  # 960


def load_wav(path: str) -> bytes:
    """读 wav，统一转成 24k 单声道 16bit PCM。"""
    from app.audio import wavutil

    data = Path(path).read_bytes()
    pcm, rate, ch = wavutil.wav_to_pcm(data)
    pcm = wavutil.to_mono(pcm, ch)
    if rate != SAMPLE_RATE:
        pcm = wavutil.resample(pcm, rate, SAMPLE_RATE)
    return pcm


def synth_speech_like(seconds: float = 3.0) -> bytes:
    """生成"像人说话"的测试音频：有声段与停顿交替，带谐波。

    比纯正弦更接近真实语音的频谱分布，能顺带检验掐静音与高通滤波。
    """
    import numpy as np

    n = int(SAMPLE_RATE * seconds)
    t = np.arange(n, dtype=np.float32) / SAMPLE_RATE
    sig = (
        np.sin(2 * np.pi * 180 * t)
        + 0.5 * np.sin(2 * np.pi * 360 * t)
        + 0.3 * np.sin(2 * np.pi * 540 * t)
    ).astype(np.float32) * 0.2

    env = np.zeros_like(t)
    pos = 0
    seg = int(SAMPLE_RATE * 0.17)
    step = int(SAMPLE_RATE * 0.25)
    while pos < n:
        env[pos:min(pos + seg, n)] = 1.0
        pos += step

    kernel = max(1, int(SAMPLE_RATE * 0.01))
    if kernel > 1:
        env = np.convolve(env, np.ones(kernel, dtype=np.float32) / kernel, mode="same")

    return (sig * env * 32767).astype("<i2").tobytes()


async def run(args: argparse.Namespace) -> int:
    pcm = load_wav(args.wav) if args.wav else synth_speech_like(args.seconds)
    dur = len(pcm) / 2 / SAMPLE_RATE
    print(f"音频输入: {dur:.2f} s, {len(pcm)} 字节")
    print(f"连接 {args.url} ...")

    t_start = time.perf_counter()
    marks: dict[str, float] = {}
    audio_out = bytearray()
    ok = False

    async with websockets.connect(args.url, max_size=None) as ws:
        ok = await _interact(ws, pcm, args, t_start, marks, audio_out)

    print("-" * 56)
    print("延迟分解:")
    for k in ("upload_ms", "asr_ms", "mt_ms", "tts_first_ms", "tts_end_ms"):
        if k in marks:
            print(f"  {k:14s} {marks[k]:8.0f} ms")
    total = marks.get("tts_end_ms", (time.perf_counter() - t_start) * 1000)
    print(f"  {'total':14s} {total:8.0f} ms")

    if not audio_out:
        print("未收到音频")
        return 1

    print(f"输出音频: {len(audio_out)/2/SAMPLE_RATE:.2f} s")
    if args.save:
        with wave.open(args.save, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SAMPLE_RATE)
            w.writeframes(bytes(audio_out))
        print(f"已保存: {args.save}")
    return 0 if ok else 1


async def _interact(ws, pcm: bytes, args, t_start: float,
                    marks: dict, audio_out: bytearray) -> bool:
    await ws.send(json.dumps({
        "t": "hello", "ver": 1, "dev": "sim-client",
        "au": {"rate": SAMPLE_RATE, "ch": 1, "bits": 16},
    }))
    hello = json.loads(await ws.recv())
    print(f"握手: {hello}")
    print("-" * 56)

    utt_id = int(time.perf_counter() * 1000) % 65535
    await ws.send(json.dumps({
        "t": "utt_start", "id": utt_id, "mode": args.mode,
        "from": args.src, "to": args.dst,
    }, ensure_ascii=False))

    # 按实时速率发送：真实设备是边录边发，服务端的缓冲/超时行为才还原得准
    t_audio0 = time.perf_counter()
    for i in range(0, len(pcm), FRAME_BYTES):
        chunk = pcm[i:i + FRAME_BYTES]
        await ws.send(chunk)
        if args.realtime:
            target = t_audio0 + (i + len(chunk)) / 2 / SAMPLE_RATE
            delay = target - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
    marks["upload_ms"] = (time.perf_counter() - t_start) * 1000

    await ws.send(json.dumps({"t": "utt_end", "id": utt_id}))

    completed = False
    try:
        while True:
            msg = await asyncio.wait_for(ws.recv(), timeout=args.timeout)
            now = (time.perf_counter() - t_start) * 1000

            if isinstance(msg, bytes):
                audio_out.extend(msg)
                marks.setdefault("tts_first_ms", now)
                continue

            data = json.loads(msg)
            t = data.get("t")
            if t == "asr":
                marks.setdefault("asr_ms", now)
                print(f"[asr] {data['text']}  lang={data.get('lang')}  +{now:.0f}ms")
            elif t == "mt":
                marks.setdefault("mt_ms", now)
                print(f"[mt ] {data['text']}  {data.get('from')}->{data.get('to')}  +{now:.0f}ms")
            elif t == "tts_begin":
                print(f"[tts] 开始接收音频  +{now:.0f}ms")
            elif t == "tts_end":
                marks["tts_end_ms"] = now
                print(f"[tts] 完成 {len(audio_out)} 字节  +{now:.0f}ms")
                completed = True
                break
            elif t == "err":
                print(f"[err] {data.get('code')}: {data.get('msg')}  +{now:.0f}ms")
                break
    except asyncio.TimeoutError:
        print(f"[超时] {args.timeout}s 内未收到完整结果")
    return completed


def main() -> int:
    ap = argparse.ArgumentParser(description="geeko 设备模拟客户端")
    ap.add_argument("--url", default="ws://127.0.0.1:8000/ws")
    ap.add_argument("--wav", help="输入 wav 文件")
    ap.add_argument("--synth", action="store_true", help="生成仿真语音")
    ap.add_argument("--seconds", type=float, default=3.0)
    ap.add_argument("--mode", default="translate", choices=["translate", "chat"],
                    help="服务模式：translate 翻译 / chat AI 聊天")
    ap.add_argument("--from", dest="src", default="zh", choices=["auto", "zh", "en"])
    ap.add_argument("--to", dest="dst", default="en", choices=["zh", "en"])
    ap.add_argument("--realtime", action="store_true", default=True)
    ap.add_argument("--fast", dest="realtime", action="store_false")
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("--save", default="reply.wav")
    args = ap.parse_args()
    if not args.wav and not args.synth:
        ap.error("需要 --wav 或 --synth")
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
