import asyncio
import time
from collections.abc import AsyncIterator

from ..schemas import ChatCompletionRequest
from .llm import LLMError

DEFAULT_REPLY = "（假客户端）你好，这条回复不联网、不花 token。今天吃了什么可以告诉我。"


class FakeLLMClient:
    """假上游客户端：和 LLMClient 一样的接口（complete / stream / aclose），但不联网。

    三个旋钮，够覆盖后面的学习和单测：
      reply       回复内容
      delay       每个分块之间停多少秒，让 curl -N 和前端看得出逐字效果
      fail_after  吐到第几块之后主动中断，用来测「流式中途失败」的降级，默认不失败
    """

    url = "fake://no-network"
    model = "fake-model"

    def __init__(self, reply: str = DEFAULT_REPLY, delay: float = 0.05, fail_after: int | None = None) -> None:
        self.reply = reply
        self.delay = delay
        self.fail_after = fail_after
        self.closed = False
        self.calls = 0

    async def complete(self, body: ChatCompletionRequest) -> dict:
        self.calls += 1
        return {
            "id": f"chatcmpl-fake-{self.calls}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": self.model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": self.reply},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }

    async def stream(self, body: ChatCompletionRequest) -> AsyncIterator[dict]:
        self.calls += 1
        created = int(time.time())
        yield self._chunk(created, {"role": "assistant", "content": ""})
        for index, token in enumerate(_split(self.reply), start=1):
            if self.fail_after is not None and index > self.fail_after:
                raise LLMError(f"假客户端按 fail_after={self.fail_after} 主动中断", 502)
            if self.delay:
                await asyncio.sleep(self.delay)
            yield self._chunk(created, {"content": token})
        yield self._chunk(created, {}, finish="stop")

    async def aclose(self) -> None:
        self.closed = True

    def _chunk(self, created: int, delta: dict, finish: str | None = None) -> dict:
        return {
            "id": f"chatcmpl-fake-{self.calls}",
            "object": "chat.completion.chunk",
            "created": created,
            "model": self.model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }


def _split(text: str, size: int = 2) -> list[str]:
    """按 2 个字一块切开，模拟模型逐 token 吐字。"""
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]
