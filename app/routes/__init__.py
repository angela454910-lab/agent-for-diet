"""路由装配。直连路由按开关挂载，关掉了就根本不存在这条路（404），而不是「存在但拒绝」。"""

from fastapi import APIRouter

from ..config import Settings
from . import direct, gateway, system


def build_router(settings: Settings) -> APIRouter:
    router = APIRouter()
    router.include_router(system.router)
    router.include_router(gateway.router)
    if settings.internal_route_enabled:
        router.include_router(direct.router)
    return router


__all__ = ["build_router", "direct", "gateway", "system"]
