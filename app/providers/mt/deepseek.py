"""DeepSeek 翻译适配器（OpenAI 兼容接口）。

注意：DeepSeek 没有专门的翻译模型，翻译由对话模型 + 严格 prompt 完成。
因此必须处理模型的两个常见毛病：
1. 加上「译文：」「Translation:」之类前缀
2. 把原文也回显出来

对策：prompt 强约束 + 后处理清洗 + 结果校验，任一环节判断异常都降级到原文，
保证设备端不会显示奇怪内容。

模型名：deepseek-chat / deepseek-reasoner 已于 2026-07-24 弃用，
      改用 deepseek-v4-flash（非思考模式，快且便宜，适合翻译）。
"""
from __future__ import annotations

import re
import time

import httpx

from ..base import MtResult, ProviderError

_SYSTEM_PROMPT = """You are a professional simultaneous interpreter.

Rules:
1. Output ONLY the translation. No explanation, no notes, no original text.
2. Never add prefixes like "Translation:", "译文：", "英文：".
3. Keep the original punctuation style, but use the target language's conventions.
4. Preserve names, numbers, units and technical terms accurately.
5. If the input is already in the target language, return it unchanged.
6. Spoken language: translate naturally and conversationally, not word-by-word.
7. If the input is empty or unintelligible, output exactly: <EMPTY>"""

_LANG_NAMES = {
    "zh": "Simplified Chinese",
    "en": "English",
    "ja": "Japanese",
    "auto": "the detected language",
}

# 常见前缀，出现在行首时剥掉
_PREFIX_RE = re.compile(
    r"^\s*(?:译文|翻译|英文|中文|translation|translated text|english|chinese)\s*[:：]\s*",
    re.IGNORECASE,
)


class DeepSeekMt:
    name = "deepseek"

    def __init__(self, api_key: str, base: str = "https://api.deepseek.com",
                 model: str = "deepseek-flash", temperature: float = 0.3,
                 timeout: float = 15.0):
        if not api_key:
            raise ProviderError("deepseek: missing api key")
        self._key = api_key
        self._url = f"{base.rstrip('/')}/chat/completions"
        self._model = model
        self._temperature = temperature
        self._timeout = timeout
        self._client = httpx.AsyncClient(timeout=timeout, http2=False)

    async def close(self) -> None:
        await self._client.aclose()

    async def translate(self, text: str, src: str, dst: str) -> MtResult:
        text = (text or "").strip()
        if not text:
            raise ProviderError("deepseek: empty input")

        src_name = _LANG_NAMES.get(src, src)
        dst_name = _LANG_NAMES.get(dst, dst)
        user_prompt = (
            f"Translate from {src_name} to {dst_name}.\n"
            f"Input: {text}"
        )

        body = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": self._temperature,
            "max_tokens": 512,
            "stream": False,
            # deepseek-flash 默认开启 thinking 模式，会把整段推理塞进
            # reasoning_content、把 content 留空（实测过：翻译任务返回空文本）。
            # 翻译是纯转换，不需要思考链，显式关掉：
            #   1) 拿得到 content
            #   2) 省掉几秒思考时间和对应 token 费用
            "thinking": {"type": "disabled"},
        }
        headers = {
            "Authorization": f"Bearer {self._key}",
            "Content-Type": "application/json",
        }

        t0 = time.perf_counter()
        try:
            resp = await self._client.post(self._url, json=body, headers=headers)
        except httpx.HTTPError as e:
            raise ProviderError(f"deepseek: network error: {e}") from e

        if resp.status_code != 200:
            raise ProviderError(f"deepseek: http {resp.status_code}: {resp.text[:200]}")

        try:
            payload = resp.json()
            raw = payload["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError) as e:
            raise ProviderError(f"deepseek: bad response: {e}") from e

        out = _clean(raw, original=text, dst=dst)
        elapsed = time.perf_counter() - t0

        if not out:
            raise ProviderError("deepseek: empty translation after cleaning")

        return MtResult(text=out, src_lang=src, dst_lang=dst)


def _clean(raw: str, original: str, dst: str) -> str:
    """清洗模型输出。任何可疑情况都宁可返回空让上层降级。"""
    s = (raw or "").strip()

    # 模型按约定表示"没听清"
    if "<EMPTY>" in s:
        return ""

    # 去掉 markdown 代码块包裹
    if s.startswith("```") and s.endswith("```"):
        s = s.strip("`").strip()
        if "\n" in s:
            s = s.split("\n", 1)[1].strip()

    # 去掉引号包裹
    if len(s) >= 2 and s[0] in "\"“'" and s[-1] in "\"”'":
        s = s[1:-1].strip()

    # 剥掉行首前缀（可能多行都有）
    lines = [_PREFIX_RE.sub("", ln).strip() for ln in s.splitlines()]
    s = " ".join(ln for ln in lines if ln).strip()

    # 模型把原文也回显了：形如「原文\译文」或两行重复
    if original and original in s and len(s) > len(original) * 1.2:
        parts = [p.strip() for p in re.split(r"[\n/|]+", s) if p.strip()]
        parts = [p for p in parts if p != original]
        if parts:
            s = parts[0]

    # 目标语言是英文却完全没有拉丁字母 → 多半不对。
    #
    # 但要注意例外：纯数字/纯符号的内容（"1, 2, 3, 4"、"2026"、"—"）本来
    # 就没有可翻译的字母，模型原样返回是**正确**行为，不该判为失败。
    # 实测过：说"1,2,3,4"时模型返回 "1, 2, 3, 4"，被这条规则清成空串，
    # 上层误报 mt_fail。
    if dst == "en" and s and not re.search(r"[A-Za-z]", s):
        if not _has_translatable(s):
            return s.strip()      # 纯数字/符号：原样保留
        return ""
    # 目标语言是中文却完全没有汉字 → 同样要放过纯数字/符号
    if dst == "zh" and s and not re.search(r"[\u4e00-\u9fff]", s):
        if not _has_translatable(s):
            return s.strip()
        return ""

    return s.strip()


def _has_translatable(s: str) -> bool:
    """判断文本里有没有"应该被翻译"的成分。

    只有数字、空白和标点（含中文标点）的内容不构成待翻译文本，
    例如 "1, 2, 3, 4"、"2026-12-12"、"—"、"..."。
    这类内容模型会原样返回，必须放行，否则会被误判成翻译失败。
    """
    return re.search(r"[^\d\s\W_]", s, re.UNICODE) is not None
