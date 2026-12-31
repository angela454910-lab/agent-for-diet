"""第二条路：直连上游，不鉴权、不限流、不占配额。

存在的理由是**对照与调试**：
- 网关那套策略出问题时，需要一条「确定干净」的路来确认到底是策略拦住了还是上游挂了
- 本地写前端 / 跑 RAG 实验时，不想每次都先申请密钥、被配额打断
- 演示时能直观对比「同一段代码，加了网关策略和没加，行为差在哪」

但它仍然保留了两样东西，这是刻意的：
1. **模型白名单**——不然这条路就成了绕过白名单的洞，前面那条路的限制毫无意义
2. **用量记账与成本日志**——记在 `key_id="direct"` 名下。成本可追溯是 S1 的底线要求，
   「不鉴权」不等于「不计量」，这两件事经常被混为一谈

安全边界：`/internal/` 不在 AuthMiddleware 的保护前缀里，所以它**只能暴露在可信网络**。
上生产要么把 `INTERNAL_ROUTE_ENABLED=0` 关掉这个路由，要么在网关/防火墙层面把 `/internal/*` 挡在公网之外。
"""

from typing import Any

from fastapi import APIRouter, Request, Response

from ..schemas import ChatCompletionRequest
from ..services.auth import ANONYMOUS
from .common import execute_chat

router = APIRouter(prefix="/internal", tags=["direct"])


@router.post("/chat/completions")
async def direct_chat_completions(
    body: ChatCompletionRequest,
    request: Request,
    response: Response,
) -> Any:
    """和 `/v1/chat/completions` 走**完全相同**的编排代码，只是 Principal 换成了 ANONYMOUS。

    ANONYMOUS 的 rate_per_minute / max_concurrency / quota 全是「不限」，
    于是认证、限流、配额这三步会自然退化成空操作——不需要在业务代码里写任何 if 分支。
    这就是「策略与执行分离」带来的好处：加一条不受管的路，成本是零行特例代码。
    """
    return await execute_chat(body, request, response, principal=ANONYMOUS)
