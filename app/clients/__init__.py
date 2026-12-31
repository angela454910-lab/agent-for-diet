"""上游客户端工厂。

`build_upstream` 是三条路里「换掉上游」这件事的唯一入口：
路由、中间件、记账逻辑都不知道自己面对的是真模型还是假模型。
"""

from ..config import Settings
from .base import LLMError, UpstreamClient
from .fake import FakeLLMClient
from .openai_compatible import OpenAICompatibleClient


def build_upstream(settings: Settings) -> UpstreamClient:
    """按配置决定用真上游还是假上游。LLM_FAKE=1 时不联网、不花 token。"""
    return FakeLLMClient() if settings.llm_fake else OpenAICompatibleClient(settings)


__all__ = ["LLMError", "UpstreamClient", "FakeLLMClient", "OpenAICompatibleClient", "build_upstream"]
