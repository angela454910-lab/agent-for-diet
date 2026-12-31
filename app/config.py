"""集中配置：从 .env 读一次，之后各层只认 Settings 对象，不再自己 os.getenv。

三层密钥模型（S1 的核心设计）在这里体现为三个字段，各自的作用域严格分开：

| 层 | 字段 | 谁持有 | 作用 |
|---|---|---|---|
| 用户层 | `auth_token_secret` | 后端签发，前端持有 token | 校验业务接口的 `access_token` |
| 项目层 | 库里只存哈希（`services/keystore.py`） | 调用方持有 `sk-` 明文 | 调用网关、绑定配额与限流 |
| 上游层 | `llm_api_key` | 只有后端 .env | 调真正的模型服务，绝不下发 |
"""

import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CORS_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")
TRUE_VALUES = {"1", "true", "yes", "on"}

# 内置兜底目录。单价是占位值（每 1M token），正式统计成本请在 .env 里用 LLM_MODELS 覆盖。
DEFAULT_MODEL_SPECS = "glm-5.3:2/8,glm-4.5-air:0.2/1,fake-model:0/0"


@dataclass(frozen=True)
class ModelSpec:
    """一个允许被调用的模型。名字本身就是白名单，单价用于成本估算。"""

    name: str
    prompt_price: float = 0.0      # 每 1M 输入 token
    completion_price: float = 0.0  # 每 1M 输出 token

    def cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        return (prompt_tokens * self.prompt_price + completion_tokens * self.completion_price) / 1_000_000


def parse_model_specs(raw: str) -> tuple[ModelSpec, ...]:
    """解析 `name:输入单价/输出单价,...`，单价单位是「每 1M token」。

    写错或缺失的部分按 0 处理：宁可成本记成 0 并留下告警，也不要因为一行配置起不来服务。
    """
    specs: list[ModelSpec] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        name, _, prices = item.partition(":")
        prompt_raw, _, completion_raw = prices.partition("/")
        specs.append(
            ModelSpec(
                name=name.strip(),
                prompt_price=_to_float(prompt_raw, 0.0),
                completion_price=_to_float(completion_raw, 0.0),
            )
        )
    return tuple(specs)


@dataclass(frozen=True)
class Settings:
    """全部配置。密钥字段标了 `repr=False`，避免打印对象时把明文写进日志。"""

    # —— 上游（第三层：根密钥） ——
    llm_api_key: str = field(default="", repr=False)
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = "glm-5.3"
    llm_timeout_seconds: float = 60.0
    llm_fake: bool = False  # 开了就用假上游：不联网、不花 token，用来自测整条工程化链路

    # —— 模型白名单与单价 ——
    model_specs: tuple[ModelSpec, ...] = field(default_factory=lambda: parse_model_specs(DEFAULT_MODEL_SPECS))
    cost_currency: str = "CNY"

    # —— 用户层 access_token 的签名密钥；留空则关闭用户层，只认项目层 sk- ——
    auth_token_secret: str = field(default="", repr=False)
    access_token_ttl_seconds: int = 3600

    # —— 默认配额与限流（新建密钥、以及用 access_token 进来的主体都用这套） ——
    default_quota_requests: int | None = None  # 每天请求数上限，None = 不限
    default_quota_tokens: int | None = None    # 每天 token 上限，None = 不限
    default_rate_per_minute: float = 60.0      # 令牌桶速率
    default_max_concurrency: int = 4           # 同时在跑的请求数

    # —— 直连路由开关：关掉就等于没有那扇不鉴权的门 ——
    internal_route_enabled: bool = True

    # —— 启动时预置一把固定密钥，方便 curl 手测；留空则不预置 ——
    bootstrap_api_key: str = field(default="", repr=False)

    cors_origins: tuple[str, ...] = DEFAULT_CORS_ORIGINS
    data_dir: Path = PROJECT_ROOT / "outputs"

    @property
    def log_file(self) -> Path:
        return self.data_dir / "app.log"

    @property
    def db_file(self) -> Path:
        return self.data_dir / "gateway.db"

    @property
    def secrets(self) -> tuple[str, ...]:
        """需要在日志里脱敏的明文。交给 middlewares/context.py 的脱敏 filter。"""
        candidates = (self.llm_api_key, self.auth_token_secret, self.bootstrap_api_key)
        return tuple(value for value in candidates if len(value) >= 8)

    def describe(self) -> dict[str, Any]:
        """给 /config/status 用：只回报「配没配、配成什么样」，不回传任何密钥。"""
        return {
            "llm_api_key_configured": bool(self.llm_api_key),
            "llm_fake": self.llm_fake,
            "llm_base_url": self.llm_base_url,
            "llm_default_model": self.llm_model or None,
            "llm_timeout_seconds": self.llm_timeout_seconds,
            "models": [
                {"name": s.name, "prompt_price_per_1m": s.prompt_price, "completion_price_per_1m": s.completion_price}
                for s in self.model_specs
            ],
            "cost_currency": self.cost_currency,
            "auth_token_enabled": bool(self.auth_token_secret),
            "internal_route_enabled": self.internal_route_enabled,
            "bootstrap_key_configured": bool(self.bootstrap_api_key),
            "defaults": {
                "quota_requests_per_day": self.default_quota_requests,
                "quota_tokens_per_day": self.default_quota_tokens,
                "rate_per_minute": self.default_rate_per_minute,
                "max_concurrency": self.default_max_concurrency,
            },
        }

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()  # 不覆盖已有环境变量 → 测试里先设 os.environ 就能盖住 .env
        default_model = os.getenv("LLM_MODEL", "glm-5.3").strip()
        specs = parse_model_specs(os.getenv("LLM_MODELS", DEFAULT_MODEL_SPECS))
        return cls(
            llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
            llm_base_url=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/"),
            llm_model=default_model,
            llm_timeout_seconds=_to_float(os.getenv("LLM_TIMEOUT_SECONDS"), 60.0),
            llm_fake=os.getenv("LLM_FAKE", "").strip().lower() in TRUE_VALUES,
            model_specs=_ensure_default_model(specs, default_model),
            cost_currency=os.getenv("COST_CURRENCY", "CNY").strip() or "CNY",
            auth_token_secret=os.getenv("AUTH_TOKEN_SECRET", "").strip(),
            access_token_ttl_seconds=int(_to_float(os.getenv("ACCESS_TOKEN_TTL_SECONDS"), 3600.0)),
            default_quota_requests=_to_optional_int(os.getenv("DEFAULT_QUOTA_REQUESTS")),
            default_quota_tokens=_to_optional_int(os.getenv("DEFAULT_QUOTA_TOKENS")),
            default_rate_per_minute=_to_float(os.getenv("DEFAULT_RATE_PER_MINUTE"), 60.0),
            default_max_concurrency=int(_to_float(os.getenv("DEFAULT_MAX_CONCURRENCY"), 4.0)),
            internal_route_enabled=os.getenv("INTERNAL_ROUTE_ENABLED", "1").strip().lower() in TRUE_VALUES,
            bootstrap_api_key=os.getenv("GATEWAY_BOOTSTRAP_KEY", "").strip(),
            data_dir=_to_path(os.getenv("DATA_DIR"), PROJECT_ROOT / "outputs"),
            cors_origins=_to_origins(os.getenv("CORS_ORIGINS")),
        )


def _ensure_default_model(specs: Sequence[ModelSpec], default_model: str) -> tuple[ModelSpec, ...]:
    """默认模型必须在白名单里，否则服务一起来就自相矛盾。缺了就补一条零价的。"""
    if not default_model or any(spec.name == default_model for spec in specs):
        return tuple(specs)
    return (*specs, ModelSpec(name=default_model))


def _to_float(raw: str | None, default: float) -> float:
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _to_optional_int(raw: str | None) -> int | None:
    """空串 / 0 / 负数 / 写错都当成「不限」。"""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        value = int(text)
    except ValueError:
        return None
    return value if value > 0 else None


def _to_origins(raw: str | None) -> tuple[str, ...]:
    origins = tuple(item.strip() for item in (raw or "").split(",") if item.strip())
    return origins or DEFAULT_CORS_ORIGINS


def _to_path(raw: str | None, default: Path) -> Path:
    text = (raw or "").strip()
    if not text:
        return default
    path = Path(text).expanduser()
    return path if path.is_absolute() else PROJECT_ROOT / path
