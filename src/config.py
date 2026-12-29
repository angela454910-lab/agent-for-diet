import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CORS_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")
TRUE_VALUES = {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    """全部配置集中在这里：从 .env 读一次，之后各层只认这个对象，不再自己 os.getenv。

    密钥只从 .env 进来，源码里不出现任何真实值。
    """

    llm_api_key: str = ""
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = "glm-5.3"
    llm_timeout_seconds: float = 60.0
    llm_fake: bool = False  # 开了就用假上游：不联网、不花 token
    cors_origins: tuple[str, ...] = DEFAULT_CORS_ORIGINS
    log_dir: Path = PROJECT_ROOT / "outputs"

    @property
    def log_file(self) -> Path:
        return self.log_dir / "app.log"

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()  # 默认不覆盖已有环境变量 → 测试里先设 os.environ 就能盖住 .env
        return cls(
            llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
            llm_base_url=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/"),
            llm_model=os.getenv("LLM_MODEL", "glm-5.3").strip(),
            llm_timeout_seconds=_to_float(os.getenv("LLM_TIMEOUT_SECONDS"), 60.0),
            llm_fake=os.getenv("LLM_FAKE", "").strip().lower() in TRUE_VALUES,
            cors_origins=_to_origins(os.getenv("CORS_ORIGINS")),
        )


def _to_float(raw: str | None, default: float) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _to_origins(raw: str | None) -> tuple[str, ...]:
    origins = tuple(item.strip() for item in (raw or "").split(",") if item.strip())
    return origins or DEFAULT_CORS_ORIGINS
