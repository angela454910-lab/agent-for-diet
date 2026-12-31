"""统一异常处理：把所有失败都收敛成同一种 JSON 形状。

有两类调用点，用的是同一套翻译逻辑：
1. 路由 / 服务层抛出的异常 → FastAPI 的 exception_handler 接住（本文件的 register_error_handlers）
2. 中间件里直接判定失败（认证、限流）→ 那时候还没进 FastAPI 的路由，
   exception_handler 管不到，只能自己造一个 JSONResponse（respond_with_error）

两条路都必须产出完全一样的错误体，否则前端就得写两套解析。
"""

import logging

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Receive, Scope, Send

from ..clients.base import LLMError
from ..errors import GatewayError, error_body

logger = logging.getLogger(__name__)

# HTTP 状态码 → 统一错误体里的 type 字段。没有专门异常类的错误也要有稳定的 type，前端才能分支处理
_STATUS_TYPES = {
    400: "invalid_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    422: "invalid_request",
    429: "rate_limited",
    503: "service_unavailable",
}


def build_error_response(exc: GatewayError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.body(), headers=exc.headers())


async def respond_with_error(exc: GatewayError, scope: Scope, receive: Receive, send: Send) -> None:
    """中间件里直接返回错误响应。JSONResponse 本身就是个 ASGI 应用，调用一次就把响应发完了。"""
    await build_error_response(exc)(scope, receive, send)


def register_error_handlers(app: FastAPI) -> None:
    """注册路由层的异常翻译。未捕获的意外异常不在这里——由 RequestContextMiddleware 兜，
    因为它需要拿到 request_id 和真实状态码，而这两样在 ServerErrorMiddleware 那层已经丢了。"""

    @app.exception_handler(GatewayError)
    async def on_gateway_error(request: Request, exc: GatewayError) -> JSONResponse:
        # 认证/限流/配额失败是「预期内的拒绝」，记 warning 就够，不要污染 error 级别
        logger.warning("网关拒绝：%s %s → %s %s", request.method, request.url.path, exc.status_code, exc.message)
        return build_error_response(exc)

    @app.exception_handler(LLMError)
    async def on_llm_error(request: Request, exc: LLMError) -> JSONResponse:
        logger.warning("上游调用失败：%s", exc)
        return JSONResponse(status_code=exc.status_code, content=error_body("llm_error", str(exc)))

    @app.exception_handler(StarletteHTTPException)
    async def on_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        # 404 / 405 这类框架自己抛的错也统一形状，不然「打错路径」和「业务失败」返回两种结构
        error_type = _STATUS_TYPES.get(exc.status_code, "http_error")
        return JSONResponse(
            status_code=exc.status_code,
            content=error_body(error_type, str(exc.detail)),
            headers=dict(exc.headers or {}),
        )

    @app.exception_handler(RequestValidationError)
    async def on_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        details = jsonable_encoder(exc.errors())
        first = details[0] if details else {}
        where = ".".join(str(part) for part in first.get("loc", ()) if part != "body")
        message = f"参数校验失败：{where or '请求体'} → {first.get('msg', '格式不对')}"
        return JSONResponse(status_code=422, content=error_body("invalid_request", message, details=details))
