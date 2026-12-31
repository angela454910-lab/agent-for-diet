"""上游客户端的公共契约与错误翻译。

客户端只干一件事：把请求送到上游、把响应取回来。它不认识配额、限流、成本——
那些是网关的事。这条边界划清了，才能在不动任何网关代码的前提下换掉整个上游实现（真 / 假 / 换服务商）。
"""

from collections.abc import AsyncIterator
from typing import Any, Protocol, runtime_checkable

import httpx

from ..errors import UpstreamNotConfiguredError
from ..schemas import ChatCompletionRequest


class LLMError(Exception):
    """上游调用失败：message 是一句能看懂的人话，status_code 由接口层直接用作 HTTP 状态码。"""

    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@runtime_checkable
class UpstreamClient(Protocol):
    """真上游与假上游都实现这三个方法，签名必须一致。

    `model` 由调用方显式传进来（网关已经过完白名单），客户端不再自己决定用哪个模型。
    """

    name: str
    url: str

    async def complete(self, body: ChatCompletionRequest, *, model: str) -> dict[str, Any]: ...

    def stream(self, body: ChatCompletionRequest, *, model: str) -> AsyncIterator[dict[str, Any]]: ...

    async def aclose(self) -> None: ...


def require_api_key(api_key: str) -> None:
    if not api_key:
        raise UpstreamNotConfiguredError("还没配上游密钥：在 .env 里填 LLM_API_KEY 后重启服务")


def stream_usage_requested(body: ChatCompletionRequest) -> bool:
    """流式请求要不要在末尾回 usage。

    网关一律要——没有 usage 就只能按字符估成本。真客户端用它决定往 payload 里写什么，
    假客户端用它决定要不要发 usage 末块，两边共用同一个函数，
    避免「真的给、假的不给」导致自测和线上行为不一致。
    """
    options = getattr(body, "stream_options", None)
    if not isinstance(options, dict):
        return True
    return bool(options.get("include_usage", True))


def transport_error(exc: httpx.HTTPError, *, base_url: str, timeout_seconds: float) -> LLMError:
    """把 httpx 的异常翻译成「知道该改哪里」的提示。三类错误的排查方向完全不同，不能混成一句。"""
    if isinstance(exc, httpx.TimeoutException):
        return LLMError(
            f"调用模型超时（>{timeout_seconds:g} 秒）：可重试，或调大 LLM_TIMEOUT_SECONDS",
            504,
        )
    if isinstance(exc, httpx.ConnectError):
        return LLMError(f"连不上上游 {base_url}：检查网络与 LLM_BASE_URL 是否写对（{exc}）")
    # 连接已经建好之后才断的：上游崩了、返回体不完整、被代理掐了，改 base_url 没用
    return LLMError(f"与上游 {base_url} 的连接中断：{type(exc).__name__}: {exc}")


def upstream_error(status_code: int, raw_body: str) -> LLMError:
    """把上游状态码翻译成人话，并附原文方便定位。"""
    hints = {
        400: "上游认为请求参数不合法（常见原因：模型名写错、messages 为空、参数越界）",
        401: "上游密钥无效或已过期：确认 .env 里的 LLM_API_KEY 属于这家服务商",
        403: "上游密钥没有访问该模型的权限",
        404: "地址或模型名不对：LLM_BASE_URL 一般要以 /v1 结尾，model 要用服务商支持的名字",
        429: "上游限流或额度用尽，稍后再试",
    }
    hint = hints.get(status_code, f"上游服务异常（HTTP {status_code}）")
    # 上游原文里可能回显我们发过去的 Authorization，截断之外还要靠日志脱敏 filter 兜底
    detail = raw_body.strip()[:200]
    return LLMError(f"{hint}；上游原文：{detail}" if detail else hint, status_code)
