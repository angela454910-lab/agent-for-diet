"""假上游客户端：不联网、不花 token，用来离线自测整条工程化链路。

它的价值不在「省 token」，而在**可控**：S1 要验证的是鉴权、限流、配额、模型切换、usage 提取、
成本计算这一整套网关逻辑，这些跟上游是谁毫无关系。真上游有三个致命缺点——
花钱、慢（一次几秒，跑一轮验收要几分钟）、行为不可控（没法让它「刚好在第 3 块之后断掉」）。
假上游把这三点全解决了，所以验收脚本默认跑在它上面，CI 里也能跑。

要做到「换掉上游而网关代码一行不改」，假客户端必须严格照 OpenAI 协议回话，包括：
- 非流式回 `usage`
- 流式在 `stream_options.include_usage` 打开时，于 `[DONE]` 前多发一个 `choices=[]` + `usage` 的末块
- 回显请求里的 `model`，这样「切换模型」这件事能被验证
"""

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any

from ..schemas import ChatCompletionRequest
from ..tokens import estimate_message_tokens, estimate_tokens
from .base import LLMError, stream_usage_requested

DEFAULT_REPLY = "（假上游）你好，这条回复不联网、不花 token。今天吃了什么可以告诉我。"


class FakeLLMClient:
    name = "fake"
    url = "fake://no-network"

    def __init__(
        self,
        reply: str = DEFAULT_REPLY,
        delay: float = 0.03,
        fail_after: int | None = None,
    ) -> None:
        """三个旋钮：
        reply       回复内容
        delay       每个分块之间停多少秒，让 curl -N 和前端看得出逐字效果
        fail_after  吐到第几块之后主动中断，用来测「流式中途失败」的降级，默认不失败
        """
        self.reply = reply
        self.delay = delay
        self.fail_after = fail_after
        self.closed = False
        self.calls = 0
        self.last_model = ""

    async def aclose(self) -> None:
        self.closed = True

    def _usage(self, body: ChatCompletionRequest) -> dict[str, int]:
        prompt = estimate_message_tokens([message.model_dump() for message in body.messages])
        completion = estimate_tokens(self.reply)
        return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}

    async def complete(self, body: ChatCompletionRequest, *, model: str) -> dict[str, Any]:
        self.calls += 1
        self.last_model = model
        if self.delay:
            await asyncio.sleep(self.delay)
        return {
            "id": f"chatcmpl-fake-{self.calls}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": self.reply},
                    "finish_reason": "stop",
                }
            ],
            "usage": self._usage(body),
        }

    async def stream(self, body: ChatCompletionRequest, *, model: str) -> AsyncIterator[dict[str, Any]]:
        self.calls += 1
        self.last_model = model
        created = int(time.time())
        completion_id = f"chatcmpl-fake-{self.calls}"
        usage = self._usage(body)
        include_usage = stream_usage_requested(body)

        yield self._chunk(completion_id, created, model, {"role": "assistant", "content": ""})
        for index, token in enumerate(_split(self.reply), start=1):
            if self.fail_after is not None and index > self.fail_after:
                raise LLMError(f"假客户端按 fail_after={self.fail_after} 主动中断", 502)
            if self.delay:
                await asyncio.sleep(self.delay)
            yield self._chunk(completion_id, created, model, {"content": token})
        yield self._chunk(completion_id, created, model, {}, finish="stop")
        if include_usage:
            # 真实上游的 usage 末块长这样：choices 是空数组，只有 usage 有值
            yield {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [],
                "usage": usage,
            }

    def _chunk(
        self, completion_id: str, created: int, model: str, delta: dict, finish: str | None = None
    ) -> dict[str, Any]:
        return {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }


def _split(text: str, size: int = 2) -> list[str]:
    """按 2 个字一块切开，模拟模型逐 token 吐字。"""
    return [text[i : i + size] for i in range(0, len(text), size)] or [""]
