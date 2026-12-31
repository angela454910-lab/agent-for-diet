"""应用工厂。

启动命令：

    uvicorn --factory app.main:create_app --reload --port 8000

import 本模块本身什么都不做，所有副作用（读 .env、建表、配日志、建连接池）都在 `create_app` 里。
这样单测和离线脚本可以反复构造互不干扰的应用实例，也能直接注入假上游。
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .clients import UpstreamClient, build_upstream
from .config import Settings
from .middlewares import (
    AuthMiddleware,
    Limiter,
    RateLimitMiddleware,
    RequestContextMiddleware,
    log_filters,
    register_error_handlers,
)
from .routes import build_router
from .services.catalog import ModelCatalog
from .services.keystore import KeyStore
from .services.usage import UsageStore
from .storage import init_db

logger = logging.getLogger(__name__)

APP_TITLE = "个性化减脂饮食规划 Agent"
APP_VERSION = "0.4.0"


def _configure_logging(settings: Settings) -> None:
    """日志同时进控制台和 outputs/app.log，每条自动带 request_id，密钥明文一律脱敏。"""
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    handlers = [logging.StreamHandler(), logging.FileHandler(settings.log_file, encoding="utf-8")]
    for handler in handlers:
        for log_filter in log_filters(settings.secrets):
            handler.addFilter(log_filter)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s [%(request_id)s] %(name)s | %(message)s",
        # force：重复 create_app（跑脚本、跑测试）时也要重配，否则新的脱敏规则挂不上去
        handlers=handlers,
        force=True,
    )


def create_app(
    settings: Settings | None = None,
    upstream: UpstreamClient | None = None,
) -> FastAPI:
    """应用工厂。

    settings：全部配置。不传就 `Settings.from_env()` 从 .env 读一份。
    upstream：直接注入上游客户端，优先级高于 `settings.llm_fake`；单测里塞自定义假客户端用这个。
    """
    settings = settings or Settings.from_env()
    _configure_logging(settings)

    # 建表和密钥库都是启动期的同步 IO，放在工厂里做一次；请求路径上不再建表
    init_db(settings.db_file)
    keystore = KeyStore(settings.db_file)
    usage_store = UsageStore(settings.db_file)
    catalog = ModelCatalog.from_settings(settings)
    limiter = Limiter()

    if settings.bootstrap_api_key:
        record = keystore.bootstrap(settings.bootstrap_api_key)
        logger.info("已预置项目层密钥 %s（label=%s）", record.key_id if record else "-", record.label if record else "-")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # 上游客户端必须在事件循环里建：httpx 的连接池绑定 loop，在工厂体里建会绑到错误的循环上
        client = app.state.upstream = upstream if upstream is not None else build_upstream(settings)
        logger.info(
            "上游客户端 %s → %s｜默认模型 %s｜白名单 %s｜日志 %s｜库 %s",
            client.name,
            client.url,
            catalog.default_model or "未配置",
            ",".join(catalog.names()) or "空",
            settings.log_file,
            settings.db_file,
        )
        if not settings.llm_api_key and not settings.llm_fake:
            logger.warning("LLM_API_KEY 未配置：调用会返回 503 提示，其它功能（鉴权/限流/配额）照常可用")
        if settings.internal_route_enabled:
            logger.warning("直连路由 /internal/chat/completions 已开启：不鉴权、不限流，只应暴露在可信网络")
        if not settings.auth_token_secret:
            logger.warning("AUTH_TOKEN_SECRET 未配置：用户层 access_token 已关闭，只能用项目层 sk- 密钥调用")
        try:
            yield
        finally:
            await client.aclose()

    app = FastAPI(title=APP_TITLE, version=APP_VERSION, lifespan=lifespan)

    # 接口层要读配置时从 app.state 拿，不再自己 os.getenv
    app.state.settings = settings
    app.state.catalog = catalog
    app.state.keystore = keystore
    app.state.usage_store = usage_store
    app.state.limiter = limiter

    # 中间件装配顺序：add_middleware 后加的在外层，所以下面这段要**倒着**读——
    # 实际执行顺序是 RequestContext → CORS → Auth → RateLimit → 路由。
    #
    # 为什么 CORS 必须在 Auth 外面：浏览器发的预检 OPTIONS 请求按规范不带 Authorization 头，
    # 认证在外层的话预检会先被 401 掉，前端看到的是「跨域失败」而不是「没带密钥」，非常难查。
    # 为什么 RateLimit 必须在 Auth 里面：限流要按 key_id 分桶，拿不到 Principal 就无从限起。
    # 为什么 RequestContext 在最外面：request_id 要能覆盖到 CORS 预检和被拒绝的请求，
    # 否则那些响应既没有 x-request-id 头，访问日志里也查不到。
    app.add_middleware(RateLimitMiddleware, limiter=limiter)
    app.add_middleware(AuthMiddleware, keystore=keystore, settings=settings)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        # 前端要能读到网关自己加的成本头，必须显式暴露，否则浏览器里 JS 拿不到
        expose_headers=["X-Request-ID", "X-Gateway-Usage", "X-RateLimit-Limit", "X-RateLimit-Remaining",
                        "X-Concurrency-Inflight", "Retry-After"],
    )
    app.add_middleware(RequestContextMiddleware)

    register_error_handlers(app)
    app.include_router(build_router(settings))
    return app
