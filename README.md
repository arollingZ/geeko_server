# geeko_server —— 语音翻译网关

给 [geeko_esp32](../geeko_esp32) 设备用的服务端：设备按下按键说一句话，
服务端负责**语音识别 → 翻译 → 语音合成**，把文本回给设备上屏、把音频流回给设备播放。

```
设备按键说话 ──PCM──▶ 网关 ──▶ ASR(硅基流动 SenseVoice)
                        │      ──▶ 翻译(DeepSeek v4-flash)
                        │      ──▶ TTS(Edge TTS)
                        ▼
              ◀──文本先上屏，音频随后流式下发──
```

已实现的能力：

| 环节 | 供应商 | 状态 |
| ---- | ---- | ---- |
| 语音识别 | 硅基流动 SenseVoiceSmall | ✅ 已接入 |
| 翻译 | DeepSeek `deepseek-v4-flash` | ✅ 已接入 |
| 语音合成 | Edge TTS（免费） | ✅ 已接入 |
| 全链路 | mock 适配器 | ✅ 无需任何 Key 即可跑通 |

## 快速开始

```bash
# 1. 依赖
pip install -r requirements.txt
pip install edge-tts          # 语音合成需要
#    Edge TTS 输出 MP3，转 PCM 需要二选一：
#    - 安装 ffmpeg 并加入 PATH（推荐）
#    - pip install miniaudio

# 2. 配置
cp .env.example .env          # 然后填入 Key

# 3. 启动
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --ws websockets-sansio

# 4. 验证（不需要设备）
python tools/sim_client.py --synth --seconds 3 --from zh --to en
```

`--ws websockets-sansio` 不能省：uvicorn 0.54 起旧的 websockets 实现已弃用，
不指定会有警告，将来直接失效。

### 先用 mock 跑通

`.env` 里保持默认即可，三个供应商都是 `mock`：

```env
ASR_PROVIDER=mock
MT_PROVIDER=mock
TTS_PROVIDER=mock
```

此时识别返回固定文本、翻译加语言前缀、合成生成正弦波——**完整链路照样走通**，
用来验证协议、时序、播放体验，不花一分钱。

### 切到真实供应商

```env
ASR_PROVIDER=siliconflow
SILICONFLOW_API_KEY=sk-xxx      # https://cloud.siliconflow.cn/account/ak

MT_PROVIDER=deepseek
DEEPSEEK_API_KEY=sk-xxx         # https://platform.deepseek.com/api_keys

TTS_PROVIDER=edge
TTS_VOICE=zh-CN-XiaoxiaoNeural
```

三家可以混用（比如 ASR 用真实、TTS 用 mock），便于逐个排查。

> **模型名注意**：`deepseek-chat` 和 `deepseek-reasoner` 已于 2026-07-24 弃用，
> 本项默认用 `deepseek-v4-flash`（非思考模式，快且便宜，翻译足够）。

## WebSocket 协议

设备端 C 代码按此实现即可，服务端无需改动。

### 音频约定

| 项目 | 值 |
| ---- | ---- |
| 格式 | **PCM s16le，裸数据无头部** |
| 采样率 | 24000 Hz |
| 声道 | 单声道 |
| 每帧 | 960 字节（20ms） |

双向都用同一格式。**设备端不需要任何音频编解码库**——录音直接发裸 PCM，
收到 PCM 直接灌 I2S。所有格式转换（重采样、WAV 封装）都在服务端完成。

> 选 PCM 而非 Opus/MP3 的原因：48 KB/s 在 WiFi 下完全够用，
> 而省掉解码器能让 ESP32 的 C 代码简单很多。

### 设备 → 服务端

| 帧 | 内容 |
| ---- | ---- |
| 文本 | `{"t":"hello","ver":1,"dev":"esp32-a1b2","au":{"rate":24000,"ch":1,"bits":16}}` |
| 文本 | `{"t":"utt_start","id":7,"from":"auto","to":"en","voice":"zh-CN-XiaoxiaoNeural"}` |
| 二进制 | 多个 PCM 帧，每帧 960 字节 |
| 文本 | `{"t":"utt_end","id":7}` |
| 文本 | `{"t":"abort","id":7}` — 取消本轮 |
| 文本 | `{"t":"ping"}` |

- `from` 可为 `auto`（自动检测）、`zh`、`en`
- `to` 为 `zh` 或 `en`
- `voice` 可选，不传用服务端默认音色
- `id` 建议用递增计数器，用于把响应和请求对上

### 服务端 → 设备

| 帧 | 内容 |
| ---- | ---- |
| 文本 | `{"t":"hello_ok","ver":1,"sid":"s-3f9a","au":{...}}` |
| 文本 | `{"t":"asr","id":7,"text":"你好，今天天气不错","lang":"zh","final":true}` |
| 文本 | `{"t":"mt","id":7,"text":"Hello, the weather is nice today.","from":"zh","to":"en"}` |
| 文本 | `{"t":"tts_begin","id":7,"rate":24000,"ch":1,"bits":16,"bytes":0}` |
| 二进制 | 多个 PCM 帧 |
| 文本 | `{"t":"tts_end","id":7,"bytes":92160}` |
| 文本 | `{"t":"err","id":7,"code":"asr_empty","msg":"silent"}` |
| 文本 | `{"t":"pong"}` |

**时序很重要**：`asr` 会在 `mt` 之前到达，`mt` 又在音频之前到达。
设备端应当收到 `asr` 就立即上屏——这是让用户"松手后约 1 秒就看到反馈"的关键，
比压缩总时长更能改善体感。

### 错误码

| code | 含义 | 建议设备行为 |
| ---- | ---- | ---- |
| `asr_empty` | 没听到内容（静音/太短） | 显示"没听清，请再说一次" |
| `asr_fail` | 识别服务异常 | 显示"识别失败" |
| `mt_fail` | 翻译失败 | 保留原文显示，提示翻译失败 |
| `tts_fail` | 合成失败 | 只显示文本，不播放 |
| `busy` | 上一句还在处理 | 忽略或提示稍后 |
| `too_long` | 超过录音上限 | 提示太长 |
| `bad_proto` | 协议错误 | 忽略该条，可继续用 |
| `internal` | 其他内部错误 | 提示失败 |

原则：**任何一环失败都不让整次交互白费**。翻译失败仍会显示原文，
合成失败仍会显示译文——设备端照常显示即可。

## 模拟客户端

`tools/sim_client.py` 扮演设备，是当前最有用的调试工具：

```bash
# 生成仿真语音（含音节包络，比纯正弦更接近真实语音）
python tools/sim_client.py --synth --seconds 3 --from zh --to en

# 用真实录音
python tools/sim_client.py --wav my_voice.wav --from zh --to en

# 连开发板所在的局域网地址
python tools/sim_client.py --url ws://192.168.1.10:8000/ws --synth

# 不加实时速率限制，尽快灌完（测吞吐）
python tools/sim_client.py --synth --fast
```

输出示例：

```
音频输入: 3.00 s, 144000 字节
握手: {'t': 'hello_ok', 'ver': 1, 'sid': 's-a2eb9b78', 'au': {...}}
--------------------------------------------------------
[asr] 你好，今天天气不错。  lang=zh  +1204ms
[mt ] Hello, the weather is nice today.  zh->en  +1893ms
[tts] 开始接收音频  +1902ms
[tts] 完成 92160 字节  +2245ms
--------------------------------------------------------
延迟分解:
  upload_ms          3002 ms
  asr_ms             1204 ms      ← 含上传时间，实际 ASR 约 200ms
  mt_ms              1893 ms
  tts_first_ms       2010 ms
  tts_end_ms         2245 ms
输出音频: 1.92 s
已保存: reply.wav
```

脚本会**清掉 `http_proxy` 等环境变量**：连本机/局域网服务走代理必然失败（实测 502），
真实设备当然也没有代理。

## 测试

```bash
python tests/test_core.py            # 标准库 unittest，零额外依赖
python -m unittest discover -s tests -v
```

25 个用例覆盖协议解析、音频处理、流水线时序与各类失败降级。
全部不依赖网络，无 Key 也能跑。

## 目录结构

```
geeko_server/
├── app/
│   ├── main.py                 FastAPI 入口（/ws、/health）
│   ├── config.py               配置（.env）
│   ├── gateway/
│   │   ├── protocol.py         消息定义与校验
│   │   └── session.py          单设备会话状态机
│   ├── audio/wavutil.py        重采样/WAV/静音检测/归一化
│   ├── pipeline/orchestrator.py 流水线编排与计时
│   ├── providers/
│   │   ├── base.py             抽象接口
│   │   ├── asr/                siliconflow.py, mock.py
│   │   ├── mt/                 deepseek.py, mock.py
│   │   └── tts/                edge.py, mock.py
│   └── observability/logging.py 控制台 + JSON 文件日志
├── tools/sim_client.py         桌面模拟设备
├── tests/test_core.py          单元测试
└── .env.example                配置模板
```

## 已知限制

- **未做 TLS / 鉴权**：当前是 `ws://`，仅适合局域网。上公网需加 `wss://` 和设备 token。
- **批量识别而非流式**：按住说话本来就有明确起止，批量够用。协议里 `asr` 已带
  `final` 字段，将来加流式不用改协议。
- **Edge TTS 的流式是伪流式**：它输出 MP3 分片，逐片解码会有接缝，所以退化为
  整段合成后按 20ms 切块下发。合成本身很快，首字节延迟差别不大。
- **Edge TTS 依赖 mp3 解码**：需要 ffmpeg 或 miniaudio，否则该供应商不可用。
- 单机部署，没有做水平扩展与限流。

## 后续可能的方向

- 流式 ASR（边说边出字）
- 多轮对话上下文
- TTS 结果缓存（相同文本不重复合成）
- `wss://` + token 鉴权
- 用本地 whisper.cpp / 本地 TTS 做离线降级
