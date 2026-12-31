"""第一条路：完整工程化链路。

    认证中间件 → 限流中间件 → 模型白名单 → 配额占位 → 调上游 → 提取 usage → 记账 → 成本日志

`/v1/` 前缀下的所有端点都被 AuthMiddleware 保护，被 RateLimitMiddleware 限流。
"""

import asyncio
import time
from typing import Any

from fastapi import APIRouter, Query, Request, Response

from ..config import Settings
from ..errors import ForbiddenError
from ..schemas import ChatCompletionRequest, TokenRequest, TokenResponse
from ..services.auth import Principal, issue_access_token
from ..services.catalog import ModelCatalog
from ..services.usage import UsageStore
from .common import execute_chat, require_principal

router = APIRouter(prefix="/v1", tags=["gateway"])


@router.post("/chat/completions")
async def chat_completions(
    body: ChatCompletionRequest,
    request: Request,
    response: Response,
) -> Any:
    """网关主入口：协议和 OpenAI 完全一致，差别全在「进门之前过了几道关」。"""
    return await execute_chat(body, request, response, principal=require_principal(request))


@router.get("/models")
async def list_models(request: Request) -> dict[str, Any]:
    """当前凭证能调哪些模型、各自单价多少。

    返回的是「这把密钥被授权的子集」，不是整个目录——受限密钥不该看到它用不了的模型和价格。
    """
    principal = require_principal(request)
    catalog: ModelCatalog = request.app.state.catalog
    return {
        "object": "list",
        "default_model": catalog.default_model,
        "price_currency": catalog.currency,
        "data": catalog.describe(principal),
    }


@router.post("/auth/token", response_model=TokenResponse)
async def create_access_token(body: TokenRequest, request: Request) -> TokenResponse:
    """用户层 access_token 的签发口。

    必须用项目层 sk- 密钥来换，且**不允许用 token 换 token**：
    如果可以，一次泄露的短期 token 就能不断续期，TTL 形同虚设，吊销也无从下手。
    """
    principal: Principal = require_principal(request)
    if principal.kind != "api_key":
        raise ForbiddenError("只有项目层 sk- 密钥能签发 access_token；用 token 换 token 会让授权链无限延长")

    settings: Settings = request.app.state.settings
    ttl = body.ttl_seconds or settings.access_token_ttl_seconds
    token, expires_at = issue_access_token(
        settings.auth_token_secret,
        subject=body.user_id,
        key_id=principal.key_id,
        ttl_seconds=ttl,
    )
    return TokenResponse(
        access_token=token,
        expires_at=expires_at,
        expires_in=expires_at - int(time.time()),
        key_id=principal.key_id,
        user_id=body.user_id,
    )


@router.get("/usage")
async def usage_summary(
    request: Request,
    day: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="按天筛选，YYYY-MM-DD"),
    key_id: str | None = Query(default=None, description="只能查自己的 key_id"),
) -> dict[str, Any]:
    """用量汇总：按密钥 + 日期。验收要求的「能按密钥/日期汇总」就是这个端点。

    `key_id` 参数只允许等于自己的。别人的账单里含调用时间、模型、token 量，
    足够推断出对方在做什么，属于越权读取，不能因为「反正都在一张表里」就放开。
    """
    principal = require_principal(request)
    if key_id is not None and key_id != principal.key_id:
        raise ForbiddenError(f"只能查询自己（{principal.key_id}）的用量")

    store: UsageStore = request.app.state.usage_store
    return await asyncio.to_thread(store.summary, key_id=principal.key_id, day=day)


@router.get("/usage/records")
async def usage_records(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
) -> list[dict[str, Any]]:
    """最近若干条明细。排查「这次调用到底花了多少」时用它，不用去翻日志。"""
    principal = require_principal(request)
    store: UsageStore = request.app.state.usage_store
    return await asyncio.to_thread(store.recent, limit, key_id=principal.key_id)
