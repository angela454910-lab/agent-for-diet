"""请求上下文中间件：request_id、访问日志、密钥脱敏、未捕获异常兜底。

为什么是纯 ASGI 而不是 `BaseHTTPMiddleware`：
1. `BaseHTTPMiddleware.call_next` 在**响应头发出时**就返回了，量不到流式响应的总耗时；
2. 它把下游应用放在另一个 task 里跑，`contextvars` 传不过去，request_id 会全变成 "-"。

这两点在 S1 变得更要命：流式请求的成本、首 token 延迟、并发额度释放，全都依赖「知道流什么时候真的结束」。
"""

import logging
import time
import uuid
from collections.abc import Sequence

from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..context import request_id_var
from ..errors import error_body

logger = logging.getLogger(__name__)
access_logger = logging.getLogger("app.access")


class RequestIdFilter(logging.Filter):
    """给每条日志补上当前请求的 id。

    要挂在 **handler** 上而不是 logger 上：挂在 logger 上时，子 logger 传播过来的记录不会经过它。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


class SecretRedactionFilter(logging.Filter):
    """把已知明文密钥从日志消息里抹成 `***`。

    验收要求「日志与响应中不出现明文密钥」。防线有三层，这是最后一层：
    1. 代码里根本不打印凭证（认证失败只记类型和前几位）
    2. `Settings` 的密钥字段标了 `repr=False`，打印对象也不会带出来
    3. 本 filter 兜住「上游把 Authorization 回显在错误体里」这类防不住的情况

    局限要说清楚：它只处理 `record.getMessage()`，不处理 traceback 里的变量 dump；
    而且只能抹掉启动时已知的密钥。所以它是兜底，不是主防线。
    """

    def __init__(self, secrets: Sequence[str] = ()) -> None:
        self._secrets = tuple(secret for secret in secrets if len(secret) >= 8)

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - 格式化失败不该把日志整条吞掉
            return True
        for secret in self._secrets:
            if secret in message:
                message = message.replace(secret, "***")
        if message != record.msg:
            record.msg = message
            record.args = ()
        return True


def log_filters(settings_secrets: Sequence[str] = ()) -> list[logging.Filter]:
    return [RequestIdFilter(), SecretRedactionFilter(settings_secrets)]


class RequestContextMiddleware:
    """分配 request_id、注入到所有日志、在响应**真正发完之后**记一条访问日志。"""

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
            # 响应头已经发出去就改不了状态码了；流式那条路由自己兜成 error 帧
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
