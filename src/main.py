import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .api import router
from .config import Settings
from .middleware import RequestContextMiddleware, RequestIdFilter, register_error_handlers
from .services.fake_llm import FakeLLMClient
from .services.llm import LLMClient


def _build_upstream(settings: Settings) -> LLMClient | FakeLLMClient:
    """按配置决定用真上游还是假上游。LLM_FAKE=1 时不联网、不花 token。"""
    return FakeLLMClient() if settings.llm_fake else LLMClient(settings)


def create_app(settings: Settings | None = None, llm: LLMClient | FakeLLMClient | None = None) -> FastAPI:
    """应用工厂。

    settings：全部配置。不传就 Settings.from_env() 从 .env 读一份。
    llm：直接注入上游客户端，优先级高于 settings.llm_fake；单测里塞自定义假客户端用这个。
    """
    settings = settings or Settings.from_env()

    # 有副作用的事全放在工厂里，import 本模块本身什么都不做
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    handlers = [logging.StreamHandler(), logging.FileHandler(settings.log_file, encoding="utf-8")]
    for handler in handlers:
        handler.addFilter(RequestIdFilter())  # 每条日志自动带上当前请求的 id
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s [%(request_id)s] %(name)s | %(message)s",
        # 日志同时进控制台和 outputs/app.log
        handlers=handlers,
    )
    logger = logging.getLogger(__name__)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # 上游客户端必须在事件循环里建（httpx 连接池绑 loop），所以放 lifespan 而不是工厂体里
        upstream = app.state.upstream = llm if llm is not None else _build_upstream(settings)
        logger.info(
            "上游客户端 %s → %s（默认模型 %s）｜日志 %s",
            type(upstream).__name__,
            upstream.url,
            upstream.model or "未配置",
            settings.log_file,
        )
        try:
            yield
        finally:
            await upstream.aclose()

    app = FastAPI(title="个性化减脂饮食规划 Agent", version="0.3.0", lifespan=lifespan)
    app.state.settings = settings  # 接口层要读配置时从这里拿，不再自己 os.getenv

    # 跨域：默认只放行本地 Vite 开发服务器，要改就用 .env 里的 CORS_ORIGINS
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # 后加的在外层：request_id 连 CORS 预检请求都能覆盖到
    app.add_middleware(RequestContextMiddleware)

    register_error_handlers(app)
    app.include_router(router)
    return app
