"""统一错误形状 + 网关自己的业务异常。

全站只有一种错误体：

    {"error": {"type": "...", "message": "...", "request_id": "..."}}

不管是认证失败、限流、配额、模型不在白名单、上游挂了，还是流式响应中途炸了，前端都只认这一种结构。
`GatewayError` 的子类同时携带 HTTP 状态码、`type` 字段和需要补的响应头，
中间件和异常 handler 都只负责「把它翻译成一个 JSONResponse」，不各自决定语义。
"""

from typing import Any

from .context import current_request_id


def error_body(error_type: str, message: str, **extra: Any) -> dict[str, Any]:
    """全站统一的错误形状。流式响应里的 error 帧也用它。"""
    return {
        "error": {"type": error_type, "message": message, "request_id": current_request_id(), **extra}
    }


class GatewayError(Exception):
    """网关策略类错误的基类。status_code / error_type 直接决定响应。"""

    status_code: int = 400
    error_type: str = "invalid_request"

    def __init__(self, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.message = message
        self.extra = extra

    def headers(self) -> dict[str, str]:
        """需要附加的响应头，默认没有。"""
        return {}

    def body(self) -> dict[str, Any]:
        return error_body(self.error_type, self.message, **self.extra)


class AuthError(GatewayError):
    """凭证缺失 / 格式不对 / 无效 / 过期 / 已吊销。统一 401，不把原因细分给调用方猜。"""

    status_code = 401
    error_type = "unauthorized"

    def headers(self) -> dict[str, str]:
        return {"WWW-Authenticate": "Bearer"}


class ForbiddenError(GatewayError):
    status_code = 403
    error_type = "forbidden"


class ModelNotAllowedError(GatewayError):
    """请求的模型不在白名单，或这把密钥没被授权用这个模型。"""

    status_code = 400
    error_type = "invalid_model"


class RateLimitedError(GatewayError):
    """速率（令牌桶）或并发超限。"""

    status_code = 429
    error_type = "rate_limited"

    def __init__(self, message: str, retry_after: float = 1.0, **extra: Any) -> None:
        super().__init__(message, **extra)
        self.retry_after = max(1, int(retry_after + 0.999))  # 向上取整，Retry-After 只接受整秒

    def headers(self) -> dict[str, str]:
        return {"Retry-After": str(self.retry_after)}


class QuotaExceededError(GatewayError):
    """当日配额（请求数或 token 数）用尽。语义上比限流更重：等一秒没用，得等明天或加额度。"""

    status_code = 429
    error_type = "quota_exceeded"

    def __init__(self, message: str, retry_after: float | None = None, **extra: Any) -> None:
        super().__init__(message, **extra)
        self.retry_after = int(retry_after) if retry_after else None

    def headers(self) -> dict[str, str]:
        if self.retry_after is None:
            return {}
        return {"Retry-After": str(max(1, self.retry_after))}


class UpstreamNotConfiguredError(GatewayError):
    """没配上游密钥。503 而不是 500：这是配置问题，不是服务崩了。"""

    status_code = 503
    error_type = "upstream_not_configured"
