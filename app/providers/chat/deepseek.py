"""DeepSeek 对话能力（AI 聊天模式）。

复用与翻译相同的 API Key 和 base_url，只是 prompt 与参数不同。

与翻译适配器的关键差异：
1. **保留上下文**：按 session 维护最近若干轮对话。
   设备端连续说几句，应该能接着上文，而不是每句都从零开始。
2. **关闭 thinking**：对话要的是自然回复，思考链会让延迟翻几倍。
   （与翻译同理，实测 deepseek-flash 默认开 thinking 时 content 会空）
3. **输出长度放宽**：翻译只需一句话，聊天可能要几句话。
"""
from __future__ import annotations

import asyncio
import time
from collections import OrderedDict

import httpx

from ..base import ProviderError
from .base import ChatResult

# 每个会话保留的对话轮数（一问一答算一轮）。
# 太多会让 prompt 变长、延迟上升；太少则"记不住"上文。
MAX_TURNS = 6

# 最多保留多少个并发会话（不同设备）。
# 阿里云那台机器内存有限，超出时按最久未用淘汰。
MAX_SESSIONS = 16

DEFAULT_SYSTEM = (
    "你是一个简洁友好的语音助手。用户是通过语音和你交流的，"
    "你的回答也会被转成语音朗读出来。\n"
    "要求：\n"
    "1. 口语化、简短，一般不超过三句话\n"
    "2. 不要使用 Markdown、列表、代码块、表情符号\n"
    "3. 不要输出括号里的动作描述\n"
    "4. 直接回答，不要重复用户的问题"
)


class _Session:
    """一个会话的历史。用 list 存 messages，超出上限时丢最早的。"""

    __slots__ = ("messages", "last_used")

    def __init__(self) -> None:
        self.messages: list[dict[str, str]] = []
        self.last_used: float = time.monotonic()

    def add_user(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})
        # 保留 MAX_TURNS 轮 = 2*MAX_TURNS 条消息
        if len(self.messages) > MAX_TURNS * 2:
            del self.messages[: len(self.messages) - MAX_TURNS * 2]

    def add_assistant(self, text: str) -> None:
        self.messages.append({"role": "assistant", "content": text})


class DeepSeekChat:
    name = "deepseek"

    def __init__(self, api_key: str, base: str = "https://api.deepseek.com",
                 model: str = "deepseek-flash", temperature: float = 0.7,
                 max_tokens: int = 400, timeout: float = 20.0):
        if not api_key:
            raise ProviderError("deepseek-chat: missing api key")
        self._key = api_key
        self._url = f"{base.rstrip('/')}/chat/completions"
        self._model = model
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._timeout = timeout
        self._client = httpx.AsyncClient(timeout=timeout, http2=False)
        # OrderedDict 当 LRU 用：move_to_end + popitem(last=False)
        self._sessions: OrderedDict[str, _Session] = OrderedDict()
        self._lock = asyncio.Lock()

    async def close(self) -> None:
        await self._client.aclose()

    def reset(self, session_id: str = "") -> None:
        if not session_id:
            self._sessions.clear()
            return
        self._sessions.pop(session_id, None)

    async def _get_session(self, sid: str) -> _Session:
        async with self._lock:
            sess = self._sessions.get(sid)
            if sess is None:
                sess = _Session()
                self._sessions[sid] = sess
                # 超出上限时淘汰最久未用的
                while len(self._sessions) > MAX_SESSIONS:
                    self._sessions.popitem(last=False)
            else:
                self._sessions.move_to_end(sid)
            sess.last_used = time.monotonic()
            return sess

    async def reply(self, text: str, session_id: str = "",
                    system: str | None = None) -> ChatResult:
        text = (text or "").strip()
        if not text:
            raise ProviderError("deepseek-chat: empty input")

        sys_prompt = system or DEFAULT_SYSTEM

        # 空 session_id 表示单轮问答，不保留历史
        if session_id:
            sess = await self._get_session(session_id)
            sess.add_user(text)
            history = list(sess.messages)
        else:
            history = [{"role": "user", "content": text}]

        body = {
            "model": self._model,
            "messages": [{"role": "system", "content": sys_prompt}] + history,
            "temperature": self._temperature,
            "max_tokens": self._max_tokens,
            "stream": False,
            # 与翻译同理：deepseek-flash 默认开 thinking 会把内容写进
            # reasoning_content 而让 content 为空，且思考耗时不可接受。
            "thinking": {"type": "disabled"},
        }
        headers = {
            "Authorization": f"Bearer {self._key}",
            "Content-Type": "application/json",
        }

        try:
            resp = await self._client.post(self._url, json=body, headers=headers)
        except httpx.HTTPError as e:
            # 网络失败要把刚才那条 user 消息撤回，否则历史里留下一条孤立的问句
            if session_id:
                sess = self._sessions.get(session_id)
                if sess and sess.messages and sess.messages[-1]["role"] == "user":
                    sess.messages.pop()
            raise ProviderError(f"deepseek-chat: network error: {e}") from e

        if resp.status_code != 200:
            if session_id:
                sess = self._sessions.get(session_id)
                if sess and sess.messages and sess.messages[-1]["role"] == "user":
                    sess.messages.pop()
            raise ProviderError(
                f"deepseek-chat: http {resp.status_code}: {resp.text[:200]}"
            )

        try:
            payload = resp.json()
            content = payload["choices"][0]["message"].get("content") or ""
        except (ValueError, KeyError, IndexError) as e:
            raise ProviderError(f"deepseek-chat: bad response: {e}") from e

        content = content.strip()
        if not content:
            raise ProviderError("deepseek-chat: empty reply")

        if session_id:
            sess = self._sessions.get(session_id)
            if sess is not None:
                sess.add_assistant(content)

        return ChatResult(text=content)
