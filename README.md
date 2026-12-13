# geeko_server —— 语音处理网关

给 [geeko_esp32](../geeko_esp32) 设备用的服务端。

**设备只负责采集和播放，具体做什么处理由服务端按 `utt_start.mode` 决定。**

```
设备长按说话 ──PCM──▶ 网关 ──▶ ASR ──▶ 按 mode 分派 ──▶ TTS
                                        │
                          translate ────┼─▶ 翻译
                          chat ─────────┴─▶ AI 对话
                                        ▼
              ◀──文本先上屏，音频随后流式下发──
```

## 架构：三段式流水线

`pipeline/orchestrator.py` 把流程拆成三段，**中间那段是唯一扩展点**：

```
① 音频 → ASR → 文本          所有模式共用
② 文本 → 回复文本             handler 注册表，按 mode 分派
③ 回复文本 → TTS → 音频       所有模式共用
```

第②段做成 **handler 注册表**（`_HANDLERS`）。新增一种功能模式：

1. 写一个 `async def _handle_xxx(pipeline, text, src, dst, asr_lang, session_id)`
2. 注册进 `_HANDLERS`
3. 设备端 `ws_mode_t` 加一项、`k_modes[]` 加一行

**主流程一行都不用改。** 这是这次架构调整的核心目的。

已实现的能力：

| 环节 | 供应商 | 状态 |
| ---- | ---- | ---- |
| 语音识别 | DeepSeek `/v1/tools/asr` | ✅ 已接入 |
| 翻译 | DeepSeek `deepseek-flash` | ✅ 已接入 |
| AI 聊天 | DeepSeek `deepseek-flash`（带上下文） | ✅ 已接入 |
| 语音合成 | DeepSeek `/v1/tools/tts` | ✅ 已接入 |
| 备选 ASR | 硅基流动 SenseVoiceSmall | ✅ 已接入 |
| 备选 TTS | Edge TTS（免费，需 ffmpeg） | ✅ 已接入 |
| 全链路 | mock 适配器 | ✅ 无需任何 Key 即可跑通 |

> **一把 DeepSeek Key 就能覆盖 ASR + 翻译 + 聊天 + TTS。**
> 默认配置已经是 `deepseek`，`.env` 里只需一行 `DEEPSEEK_API_KEY`。

## 快速开始

```bash
# 1. 依赖
pip install -r requirements.txt
#    默认三家都用 DeepSeek，不需要 edge-tts / ffmpeg。
#    只有切到 TTS_PROVIDER=edge 时才需要：
#      pip install edge-tts
#      ffmpeg（加入 PATH）或 pip install miniaudio

# 2. 配置
cp .env.example .env          # 只需填入 DEEPSEEK_API_KEY

# 3. 启动
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --ws websockets-sansio

# 4. 验证（不需要设备）
curl http://127.0.0.1:8000/health
# {"ok":true,"asr":"deepseek","mt":"deepseek","tts":"deepseek"}
```

`--ws websockets-sansio` 不能省：uvicorn 0.54 起旧的 websockets 实现已弃用，
不指定会有警告，将来直接失效。

### 最小配置（一把 Key 全覆盖）

```env
DEEPSEEK_API_KEY=sk-xxx         # https://platform.deepseek.com/api_keys
```

**这就够了。** `ASR_PROVIDER` / `MT_PROVIDER` / `TTS_PROVIDER` / `CHAT_PROVIDER`
的默认值都是 `deepseek`，`.env` 里可以完全省略。

启动后 `/health` 会回报实际加载的供应商，包括 `chat` 是否启用。

### 先用 mock 跑通

不填任何 Key，把供应商都设成 `mock`：

```env
ASR_PROVIDER=mock
MT_PROVIDER=mock
TTS_PROVIDER=mock
```

此时识别返回固定文本、翻译加语言前缀、合成生成 1000Hz 正弦波——
**完整链路照样走通**，用来验证协议、时序、播放体验，不花一分钱。

> 听不到人声是正常的，mock TTS 输出的是纯正弦波。

### 切到备选供应商

三家可以混用（比如 ASR 用真实、TTS 用 mock），便于逐个排查：

```env
ASR_PROVIDER=siliconflow
SILICONFLOW_API_KEY=sk-xxx      # https://cloud.siliconflow.cn/account/ak

TTS_PROVIDER=edge
TTS_VOICE=zh-CN-XiaoxiaoNeural
```

> **模型名注意**：`deepseek-chat` / `deepseek-reasoner` 已弃用，
> 也用 `deepseek-v4-flash`。当前用 **`deepseek-flash`**（注意不是 v4 前缀）。

### 部署

```bash
# 后台常驻
nohup python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 \
      --ws websockets-sansio > server.log 2>&1 &

# 或用 systemd / screen
```

设备端切换服务器只需改 `APP_WS_HOST`。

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
| 文本 | `{"t":"hello","ver":1,"dev":"esp32-geeko","au":{"rate":24000,"ch":1,"bits":16}}` |
| 文本 | `{"t":"utt_start","id":7,"mode":"translate","from":"auto","to":"en","voice":"stella"}` |
| 二进制 | 多个 PCM 帧，每帧 960 字节 |
| 文本 | `{"t":"utt_end","id":7}` |
| 文本 | `{"t":"abort","id":7}` — 取消本轮 |
| 文本 | `{"t":"ping"}` |

**`mode` 是本协议的核心字段**，决定第②段用哪个 handler：

| 值 | 处理 | 结果 |
| -- | ---- | ---- |
| `translate` | 识别 → **翻译** → 合成 | 译文 + 译文语音 |
| `chat` | 识别 → **AI 对话**（带上下文） → 合成 | 回复 + 回复语音 |

- **`mode` 缺省为 `translate`**，兼容还没升级的老固件
- `from` 可为 `auto`（自动检测）、`zh`、`en`
- `to` 为 `zh` 或 `en`；**聊天模式不强制用 `to`**，回复语言跟随 ASR 判定
- `voice` 可选，不传用服务端默认音色（DeepSeek 只有 `stella`/`tide`）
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
# 翻译模式（默认）
python tools/sim_client.py --wav my_voice.wav --mode translate --from zh --to en

# AI 聊天模式
python tools/sim_client.py --wav question.wav --mode chat

# 生成仿真语音（含音节包络，比纯正弦更接近真实语音）
python tools/sim_client.py --synth --seconds 3 --fast

# 不加实时速率限制，尽快灌完（测吞吐）
python tools/sim_client.py --wav a.wav --fast
```

> `--synth` 生成的是仿真音节，**真实 ASR 识别不出内容**（会返回 `asr_empty`）。
> 要测真实链路必须用 `--wav` 传真人语音。

输出示例（聊天模式）：

```
音频输入: 2.82 s, 135360 字节
握手: {'t': 'hello_ok', 'ver': 1, 'sid': 's-df98bce6', 'au': {...}}
--------------------------------------------------------
[asr] 你好，请介绍一下你自己。  lang=unknown  +720ms
[mt ] 你好，我是你的语音助手，可以陪你聊天、回答问题。  zh->zh  +1273ms
[tts] 开始接收音频  +1276ms
[tts] 完成 374400 字节  +11571ms
--------------------------------------------------------
延迟分解:
  asr_ms              720 ms
  mt_ms               1273 ms   ← 聊天模式下这一项实际是"对话"耗时
  tts_total_ms       11571 ms
  audio_in_s          2.82
  audio_out_s         7.80
输出音频: 7.80 s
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
│   │   ├── protocol.py         消息定义与校验（含 ServiceMode）
│   │   └── session.py          单设备会话状态机
│   ├── audio/wavutil.py        重采样/WAV/静音检测/归一化
│   ├── pipeline/orchestrator.py 三段式流水线 + 模式 handler 注册表
│   ├── providers/
│   │   ├── base.py             抽象接口（ASR / MT / TTS）
│   │   ├── asr/                deepseek.py, siliconflow.py, mock.py
│   │   ├── mt/                 deepseek.py, mock.py
│   │   ├── tts/                deepseek.py, edge.py, mock.py
│   │   └── chat/               base.py, deepseek.py   ← 2026-12-13 新增
│   └── observability/logging.py 控制台 + JSON 文件日志
├── tools/sim_client.py         桌面模拟设备（支持 --mode）
├── tests/test_core.py          单元测试
└── .env.example                配置模板
```

## 新增一个功能模式

以加「文本摘要」为例，只改两处：

```python
# 1) gateway/protocol.py
class ServiceMode(str, Enum):
    TRANSLATE = "translate"
    CHAT = "chat"
    SUMMARY = "summary"        # ← 加这一行

# 2) pipeline/orchestrator.py
async def _handle_summary(p, text, src, dst, asr_lang, session_id):
    out = await p.summarize(text)          # 你的处理逻辑
    return _ModeResult(text=out, shown=out, dst_lang=asr_lang)

_HANDLERS[ServiceMode.SUMMARY] = _handle_summary
```

设备端同步：`ws_mode_t` 加一项 + `k_modes[]` 加一行。**其余代码不动。**

## AI 聊天模式的设计

`providers/chat/deepseek.py`，与翻译共用同一把 Key，但有几处关键差异：

| 项 | 翻译 | 聊天 |
| -- | ---- | ---- |
| 上下文 | 无状态 | **按 `session_id` 保留最近 6 轮** |
| temperature | 0（确定性） | 0.7（更自然） |
| max_tokens | 较小 | 400 |
| 回复语言 | 强制转到 `to` | **跟随用户说的语言** |

- 会话按 `session_id` 分组（用 WebSocket 的 sid），**同一台设备连续说几句能接上文**，
  不同设备互不干扰
- 最多保留 16 个并发会话，超出按 LRU 淘汰
- 同样**必须关 thinking**（`"thinking":{"type":"disabled"}`），否则回应落在
  `reasoning_content` 里、`content` 为空，且延迟翻几倍
- 系统提示要求**口语化、简短、不用 Markdown**——因为回复要被 TTS 读出来
- 网络/HTTP 失败时会**撤回刚加入的 user 消息**，避免历史里留一条孤立的问句

## 已知限制

- **未做 TLS / 鉴权**：当前是 `ws://`，仅适合局域网或内网穿透。上公网需加
  `wss://` 和设备 token。
- **批量识别而非流式**：按住说话本来就有明确起止，批量够用。协议里 `asr` 已带
  `final` 字段，将来加流式不用改协议。
- **TTS 的流式是伪流式**：DeepSeek TTS 是整段返回后再按 20ms 切块下发。
  合成本身很快，首字节延迟差别不大。
- **Edge TTS 依赖 mp3 解码**：需要 ffmpeg 或 miniaudio，否则该供应商不可用。
- **聊天上下文只在内存里**：进程重启后历史清空。
- 单机部署，没有做水平扩展与限流。

## 必须知道的坑

### 1. TTS 结果清洗不能一刀切

`_clean()` 原本规定「目标语言是英文却没有拉丁字母就判失败」，
会把 `"1, 2, 3, 4"` 这类**合法的原样返回**清成空串 → 误报 `mt_fail`。
已加 `_has_translatable()`（正则 `[^\d\s\W_]`）放过纯数字/符号。

### 2. DeepSeek TTS 要求文本里有可发音字符

纯标点/空白/零宽字符（`'—' '...' '。' '?!' '\u200b'`）一律返回 400
`No readable text`；带数字或字母才行（`'1, 2, 3, 4'` 可以）。
已在 `tts/deepseek.py` 加 `is_readable()` 预判，不可读时返回空 PCM
降级成「只显示文本」，不报错。

### 3. `deepseek-flash` 默认开启 thinking

不关掉的话，翻译和聊天的 `content` 都是空的（内容全在 `reasoning_content`），
表现为"翻译失败"或"空回复"。**所有请求体都要加
`"thinking":{"type":"disabled"}`。**

### 4. 音频下发必须按实时节奏

`orchestrator` 早期只 `await asyncio.sleep(0)`（仅让出事件循环），
整段 TTS 音频几毫秒内全推进 TCP，堆在设备端接收缓冲里。
设备是"收一帧写一帧 I2S"，WiFi 一抖动 DMA 就断供，
`auto_clear` 把断供处填静音 → **听感是句子中间顿一下**。

现在按每块音频的真实时长 `await asyncio.sleep()`，使**下发速度 = 播放速度**。
落后太多时**重新对齐时间轴**而非追帧补发，避免瞬间灌爆设备缓冲。

## 后续可能的方向

- 流式 ASR（边说边出字）
- 聊天上下文持久化（Redis / SQLite）
- TTS 结果缓存（相同文本不重复合成）
- `wss://` + token 鉴权
- 用本地 whisper.cpp / 本地 TTS 做离线降级
- 更多模式：文本摘要、实时口译、语音备忘录
