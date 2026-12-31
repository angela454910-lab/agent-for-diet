"""系统路由：不鉴权、不计量，只回答「服务活着吗、配成什么样了」。

这两个端点必须留在保护范围之外，否则负载均衡的健康检查会因为没有凭证而全部失败。
"""

from typing import Any

from fastapi import APIRouter, Request

from ..config import Settings

router = APIRouter(tags=["system"])


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/config/status")
async def config_status(request: Request) -> dict[str, Any]:
    settings: Settings = request.app.state.settings
    # 只回报「有没有配、配成了什么」，绝不回传密钥本身。
    # 这个端点不鉴权，所以它是攻击者的第一站——能泄露一个字符都算失守。
    return settings.describe()
