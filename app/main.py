"""FastAPI 入口：/ws 端点为设备提供 WebSocket 接入，/health 供运维探活。"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect

from .config import get_settings
from .gateway.session import Session
from .observability.logging import setup_logging
from .providers import build_all, build_chat_safe

log = logging.getLogger(__name__)

settings = get_settings()
setup_logging(settings.log_level)

# 三家供应商全局复用：连接池共享，避免每条连接重新握手
_asr, _mt, _tts = build_all(settings)
# 聊天能力单独构建：它可能为 None（未配置/初始化失败），
# 此时聊天模式会返回错误，但翻译模式完全不受影响。
_chat = build_chat_safe(settings)


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("gateway up: asr=%s mt=%s tts=%s chat=%s",
             _asr.name, _mt.name, _tts.name,
             _chat.name if _chat else "disabled")
    log.info("audio: 24000 Hz / 16 bit / mono")
    yield
    for p in (_asr, _mt, _tts):
        close = getattr(p, "close", None)
        if close:
            try:
                await close()
            except Exception:
                pass
    log.info("gateway down")


app = FastAPI(title="geeko voice gateway", version="0.1.0", lifespan=lifespan)


@app.get("/health")
async def health() -> dict:
    return {
        "ok": True,
        "asr": _asr.name,
        "mt": _mt.name,
        "tts": _tts.name,
    }


@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket) -> None:
    await websocket.accept()
    session = Session(websocket, settings, _asr, _mt, _tts, _chat)
    try:
        await session.run()
    except WebSocketDisconnect:
        pass
    except Exception:
        log.exception("websocket endpoint error")
