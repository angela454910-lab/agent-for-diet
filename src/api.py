import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from .config import Settings
from .middleware import error_body
from .schemas import ChatCompletionRequest
from .services.llm import LLMClient, LLMError

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/config/status")
async def config_status(request: Request) -> dict[str, Any]:
    settings: Settings = request.app.state.settings
    # 只回报“有没有配”，不回传密钥本身
    return {
        "llm_api_key_configured": bool(settings.llm_api_key),
        "llm_fake": settings.llm_fake,
        "llm_default_model": settings.llm_model or None,
        "llm_timeout_seconds": settings.llm_timeout_seconds,
    }


async def _sse(chunks: AsyncIterator[dict]) -> AsyncIterator[str]:
    """把 chunk 字典逐个包成 SSE 帧，最后补 [DONE]。"""
    async for chunk in chunks:
        payload = json.dumps(chunk, ensure_ascii=False)
        yield f"data: {payload}\n\n"
    yield "data: [DONE]\n\n"


@router.post("/v1/chat/completions")
async def chat_completions(body: ChatCompletionRequest, request: Request):
    upstream: LLMClient = request.app.state.upstream       # app.state 是整个服务共用的一个储物柜，启动时放进去的东西每个请求都能取

    if not body.stream:
        return await upstream.complete(body)               # 抛 LLMError 就交给全局 handler，这里不用再 try

    pending = upstream.stream(body)
    first = await anext(pending, None)                     # 先建连拿首块：上游报错同样由全局 handler 返回标准 JSON

    async def chunks() -> AsyncIterator[dict]:
        if first is not None:
            yield first
        try:
            async for chunk in pending:
                yield chunk
        except LLMError as exc:
            # 响应头已经发出去了，改不了状态码，只能把错误当成一个分块发给前端
            logger.error("流式中途失败：%s", exc)
            yield error_body("llm_error", str(exc))
        except asyncio.CancelledError:
            logger.info("客户端断开，停止转发上游流")        # 前端 abort：async with 会顺带释放上游连接
            raise
        except Exception:
            # 兜住代码 bug 之类的意外：不然后端只是把连接掐断，前端会永远停在「正在输入」
            logger.exception("流式中途未捕获异常")
            yield error_body("internal_error", "服务内部错误，详见 outputs/app.log")

    return StreamingResponse(
        _sse(chunks()),
        media_type="text/event-stream",
        headers={
            # 关闭代理缓冲，分块才能实时到达
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
