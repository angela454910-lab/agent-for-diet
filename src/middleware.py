"""请求上下文与统一错误响应。

- RequestContextMiddleware：给每个请求分配 request_id，用 contextvars 让所有日志自动带上它，
  并在响应真正发完之后记一条访问日志（流式响应也能量到总耗时）。
- register_error_handlers：把上游失败、参数校验失败、未捕获异常统一成同一个 JSON 形状。
"""

import logging
import time
import uuid
from contextvars import ContextVar
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .services.llm import LLMError

logger = logging.getLogger(__name__)
access_logger = logging.getLogger("app.access")

# 当前请求的 id；没有请求上下文时（启动日志、脚本）是 "-"
request_id_var: ContextVar[str] = ContextVar("request_id", default="-")


class RequestIdFilter(logging.Filter):
    """要挂在 handler 上而不是 logger 上：挂在 logger 上时，子 logger 传播过来的记录不会经过它。"""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


def error_body(error_type: str, message: str, **extra: Any) -> dict[str, Any]:
    """全站统一的错误形状。流式响应里的 error 帧也用它，前端只需要认一种结构。"""
    return {
        "error": {"type": error_type, "message": message, "request_id": request_id_var.get(), **extra}
    }


class RequestContextMiddleware:
    """纯 ASGI 中间件。

    不用 BaseHTTPMiddleware 有两个原因：它的 call_next 在响应头发出时就返回了，量不到流式响应的总耗时；
    而且它把下游放在另一个 task 里跑，contextvars 传不过来。
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = Headers(scope=scope).get("X-Request-ID") or uuid.uuid4().hex[:12]
        token = request_id_var.set(request_id)
        started = time.perf_counter()
        status = 0
        response_started = False

        async def send_with_request_id(message: Message) -> None:
            nonlocal status, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status = message["status"]
                headers = list(message.get("headers") or [])
                headers.append((b"x-request-id", request_id.encode()))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception:
            # 异常穿透了整个应用才会走到这里。不交给 ServerErrorMiddleware：它在本中间件外层，
            # 等它接管时 request_id 已复位、状态码也拿不到，访问日志会记成 "→ -"。
            logger.exception("未捕获异常：%s %s", scope.get("method", "-"), scope.get("path", "-"))
            if not response_started:
                response = JSONResponse(
                    status_code=500,
                    content=error_body("internal_error", "服务内部错误，详见 outputs/app.log"),
                )
                await response(scope, receive, send_with_request_id)
            # 响应头已经发出去就改不了状态码了；流式那条路由 api.py 自己兜成 error 帧
        finally:
            # 客户端中途断开也会走到这里，状态码记成已经发出去的那个
            access_logger.info(
                "%s %s → %s %.0f ms",
                scope.get("method", "-"),
                scope.get("path", "-"),
                status or "-",
                (time.perf_counter() - started) * 1000,
            )
            request_id_var.reset(token)  # 一定要在访问日志之后复位，否则日志里的 id 全是 "-"


def register_error_handlers(app: FastAPI) -> None:
    """上游失败与参数校验失败走这里。未捕获的意外异常由 RequestContextMiddleware 兜，
    因为它需要拿到 request_id 和真实状态码，而这两样在 ServerErrorMiddleware 那层已经丢了。"""

    @app.exception_handler(LLMError)
    async def on_llm_error(request: Request, exc: LLMError) -> JSONResponse:
        logger.warning("上游调用失败：%s", exc)
        return JSONResponse(status_code=exc.status_code, content=error_body("llm_error", str(exc)))

    @app.exception_handler(RequestValidationError)
    async def on_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        details = jsonable_encoder(exc.errors())
        first = details[0] if details else {}
        where = ".".join(str(part) for part in first.get("loc", ()) if part != "body")
        message = f"参数校验失败：{where or '请求体'} → {first.get('msg', '格式不对')}"
        return JSONResponse(status_code=422, content=error_body("invalid_request", message, details=details))
