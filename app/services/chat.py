"""一次对话补全的执行与记账。

这是网关路由（`/v1/chat/completions`）和直连路由（`/internal/chat/completions`）**共用**的一段逻辑。
两条路的差别只在于「进来之前过了几道关」：网关路由被认证/限流中间件拦过，Principal 是真实身份；
直连路由没被拦，Principal 是 `ANONYMOUS`（额度全为无限）。进了 `ChatCall` 之后，两者的代码路径完全一样。

这么设计的好处是：直连路由不是一份「简化版拷贝」，而是同一套编排跑在不同策略下的退化情形。
将来加了新功能（比如按模型限流），两条路自动都有。

调用顺序有个硬约束：

    ChatCall(...)   → 解析模型，可能抛 ModelNotAllowedError（400）
    await admit()   → 配额判定，可能抛 QuotaExceededError（429）
    run_complete() / run_stream()

前两步必须发生在**响应头发出去之前**，这样错误还能是标准 JSON。
一旦开始流式输出，状态码就锁死了，之后出的任何错都只能塞进流里当成一个分块。
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from ..clients.base import LLMError, UpstreamClient
from ..config import Settings
from ..context import current_request_id
from ..errors import GatewayError, error_body
from ..schemas import ChatCompletionRequest
from .auth import Principal
from .catalog import ModelCatalog
from .cost import CostEntry, log_cost
from .usage import Usage, UsageStore, estimate_prompt, estimate_usage, extract_usage

logger = logging.getLogger(__name__)

_SSE_DONE = "data: [DONE]\n\n"


@dataclass(frozen=True)
class ChatContext:
    """一次调用需要的全部依赖。由路由层从 `app.state` 组装，服务层不自己去拿全局对象。"""

    settings: Settings
    upstream: UpstreamClient
    catalog: ModelCatalog
    usage_store: UsageStore
    principal: Principal
    route: str
    request_id: str


def _sse_frame(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _sse_comment(payload: dict[str, Any]) -> str:
    """SSE 注释帧：以冒号开头，规范的 EventSource 会直接忽略，但 curl -N 能看见。

    用它把网关自己算出来的成本塞进流式响应，既不破坏 OpenAI 协议兼容性
    （多出来的 `data:` 帧会让严格的客户端解析失败），又能在演示时直接看到这次花了多少钱。
    """
    return f": gateway {json.dumps(payload, ensure_ascii=False)}\n\n"


def _delta_text(chunk: dict[str, Any]) -> str:
    return "".join((choice.get("delta") or {}).get("content") or "" for choice in chunk.get("choices") or [])


def _message_text(payload: dict[str, Any]) -> str:
    return "".join((choice.get("message") or {}).get("content") or "" for choice in payload.get("choices") or [])


class ChatCall:
    """一次调用的状态机：模型已定、额度已占、usage 已收、账已结。"""

    def __init__(self, body: ChatCompletionRequest, ctx: ChatContext) -> None:
        self.body = body
        self.ctx = ctx
        # 白名单校验放在最前面：模型都不让用，就没必要占配额、更没必要打上游
        self.spec = ctx.catalog.resolve(body.model, ctx.principal)
        self.reservation = None
        self.started = time.perf_counter()
        self.first_token_ms: float | None = None
        self.usage: Usage | None = None
        self._parts: list[str] = []
        self._settled = False

    @property
    def model(self) -> str:
        return self.spec.name

    @property
    def completion_text(self) -> str:
        return "".join(self._parts)

    @property
    def latency_ms(self) -> float:
        return (time.perf_counter() - self.started) * 1000

    async def admit(self) -> None:
        """占配额。

        走 `asyncio.to_thread`：admit 里是一个 `BEGIN IMMEDIATE` 事务，撞上别的写锁时最长要等 10 秒，
        同步执行会把整个事件循环冻住，所有并发请求一起卡死。
        """
        self.reservation = await asyncio.to_thread(
            self.ctx.usage_store.admit,
            self.ctx.principal,
            request_id=self.ctx.request_id,
            route=self.ctx.route,
            model=self.model,
            stream=self.body.stream,
        )

    def effective_usage(self) -> Usage:
        """优先用上游给的 usage；拿不到就按字符估，并且标出来是估的。"""
        if self.usage is not None:
            return self.usage
        text = self.completion_text
        return estimate_usage(self.body, text) if text else estimate_prompt(self.body)

    def snapshot(self) -> dict[str, Any]:
        """网关自己的元信息。非流式塞进响应头，流式塞进 SSE 注释帧。"""
        usage = self.effective_usage()
        cost = self.spec.cost(usage.prompt_tokens, usage.completion_tokens)
        reservation = self.reservation
        return {
            "model": self.model,
            "key_id": self.ctx.principal.key_id,
            "owner": self.ctx.principal.owner,
            "upstream": self.ctx.upstream.name,
            "usage": usage.as_dict(),
            "cost": round(cost, 6),
            "currency": self.ctx.catalog.currency,
            "quota": {
                "requests_used_today": (reservation.used_requests + 1) if reservation else None,
                "requests_limit": self.ctx.principal.quota_requests,
                "tokens_used_today": (reservation.used_tokens + usage.total_tokens) if reservation else None,
                "tokens_limit": self.ctx.principal.quota_tokens,
            }
            if reservation
            else None,
            "latency_ms": round(self.latency_ms, 1),
            "first_token_ms": round(self.first_token_ms, 1) if self.first_token_ms is not None else None,
        }

    def settle(self, *, status: str, error: str = "") -> None:
        """结账。幂等——正常结束、异常、取消三条路都会调，只有第一次生效。

        这里刻意用**同步**写库，没有走 to_thread：
        客户端断开时任务正在被取消，取消路径里的 `await` 会立刻再抛一次 CancelledError，
        异步写库根本执行不完，这笔账就丢了。而结算只是一条 UPDATE，本地 SQLite 上是几十微秒，
        阻塞事件循环的代价可以忽略。「被中断的调用也要记账」比「不阻塞」更重要。
        """
        if self._settled:
            return
        self._settled = True

        usage = self.effective_usage()
        cost = self.spec.cost(usage.prompt_tokens, usage.completion_tokens)
        entry = CostEntry(
            request_id=self.ctx.request_id,
            key_id=self.ctx.principal.key_id,
            owner=self.ctx.principal.owner,
            route=self.ctx.route,
            model=self.model,
            stream=self.body.stream,
            status=status,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            total_tokens=usage.total_tokens,
            prompt_price_per_1m=self.spec.prompt_price,
            completion_price_per_1m=self.spec.completion_price,
            cost=cost,
            currency=self.ctx.catalog.currency,
            latency_ms=self.latency_ms,
            first_token_ms=self.first_token_ms,
            estimated=usage.estimated,
            error=error,
        )
        log_cost(entry)

        if self.reservation is not None:
            self.ctx.usage_store.settle(
                self.reservation,
                status=status,
                usage=usage,
                cost=cost,
                currency=entry.currency,
                latency_ms=entry.latency_ms,
                first_token_ms=entry.first_token_ms,
                error=error,
            )

    def _observe(self, chunk: dict[str, Any]) -> None:
        """每收到一个分块就更新统计：usage 末块、正文累积、首 token 延迟。"""
        usage = extract_usage(chunk)
        if usage is not None:
            self.usage = usage
        text = _delta_text(chunk)
        if not text:
            return
        self._parts.append(text)
        if self.first_token_ms is None:
            self.first_token_ms = (time.perf_counter() - self.started) * 1000

    # ---------- 两种响应形态 ----------

    async def run_complete(self) -> dict[str, Any]:
        """非流式：上游一次性返回完整 JSON。"""
        try:
            payload = await self.ctx.upstream.complete(self.body, model=self.model)
        except LLMError as exc:
            self.settle(status="error", error=str(exc))
            raise
        except GatewayError as exc:
            self.settle(status="error", error=exc.message)
            raise
        except Exception as exc:
            self.settle(status="error", error=f"{type(exc).__name__}: {exc}")
            raise

        self.usage = extract_usage(payload)
        text = _message_text(payload)
        if text:
            self._parts.append(text)
        if self.usage is None:
            logger.warning("上游没返回 usage，本次成本按字符估算")
        self.settle(status="ok")
        return payload

    async def run_stream(self) -> AsyncIterator[str]:
        """流式：逐个产出 SSE 帧字符串。

        进来时响应头还没发（StreamingResponse 在第一次拉取生成器时才发），
        但第一帧之后就锁死了，所以这里所有错误都只能降级成流里的一个 error 帧。
        """
        status, error = "error", "流未正常结束"
        pending = self.ctx.upstream.stream(self.body, model=self.model)
        try:
            async for chunk in pending:
                self._observe(chunk)
                yield _sse_frame(chunk)
            # 上游流正常走完（含 usage 末块）。先把状态标成 ok 再发 [DONE]：
            # 客户端可能在 [DONE] 之后立刻断开，那时生成器不再被推进，但这次调用确实成功了。
            status, error = "ok", ""
            yield _sse_comment(self.snapshot())
            yield _SSE_DONE
        except LLMError as exc:
            status, error = "error", str(exc)
            logger.error("流式中途失败：%s", exc)
            yield _sse_frame(error_body("llm_error", str(exc)))
        except asyncio.CancelledError:
            status, error = "error", "客户端断开，流被取消"
            logger.info("客户端断开，停止转发上游流")  # async with 会顺带释放上游连接
            raise
        except Exception as exc:
            # 兜住代码 bug：不然只是把连接掐断，前端会永远停在「正在输入」
            status, error = "error", f"{type(exc).__name__}: {exc}"
            logger.exception("流式中途未捕获异常")
            yield _sse_frame(error_body("internal_error", "服务内部错误，详见 outputs/app.log"))
        finally:
            self.settle(status=status, error=error)


def build_context(request: Any, *, principal: Principal, route: str) -> ChatContext:
    """从 `app.state` 组装一次调用的上下文。两条路由都走这里，避免各自拼一遍拼漏。"""
    app = request.app
    return ChatContext(
        settings=app.state.settings,
        upstream=app.state.upstream,
        catalog=app.state.catalog,
        usage_store=app.state.usage_store,
        principal=principal,
        route=route,
        request_id=current_request_id(),
    )
