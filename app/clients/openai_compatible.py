"""OpenAI 兼容协议的真上游客户端：换服务商只改 .env 的 LLM_BASE_URL，代码不动。"""

import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ..config import Settings
from ..schemas import ChatCompletionRequest
from .base import require_api_key, stream_usage_requested, transport_error, upstream_error

logger = logging.getLogger(__name__)


class OpenAICompatibleClient:
    name = "openai-compatible"

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        # 连接池跟着客户端走，整个进程复用一个：每次请求都新建 TCP + TLS 会白白多花一两百毫秒
        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.llm_timeout_seconds, connect=10.0),
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
        )

    @property
    def url(self) -> str:
        return f"{self.settings.llm_base_url}/chat/completions"

    async def aclose(self) -> None:
        await self.http.aclose()

    def _payload(self, body: ChatCompletionRequest, model: str, *, stream: bool) -> dict[str, Any]:
        require_api_key(self.settings.llm_api_key)
        payload = body.model_dump(exclude_none=True, exclude={"model", "stream"})
        payload["model"] = model
        payload["stream"] = stream
        if stream:
            # 流式默认不回 usage。开这个开关，上游会在 [DONE] 之前多发一个 choices 为空、
            # 只带 usage 的末块——这是流式请求也能算准成本的唯一办法，否则只能按字符估。
            options = dict(payload.get("stream_options") or {})
            options["include_usage"] = stream_usage_requested(body)
            payload["stream_options"] = options
        else:
            payload.pop("stream_options", None)
        return payload

    async def complete(self, body: ChatCompletionRequest, *, model: str) -> dict[str, Any]:
        """非流式：等上游一次性返回完整 JSON，usage 就在里面。"""
        payload = self._payload(body, model, stream=False)
        started = time.perf_counter()
        try:
            response = await self.http.post(self.url, json=payload)
        except httpx.HTTPError as exc:
            raise transport_error(
                exc, base_url=self.settings.llm_base_url, timeout_seconds=self.settings.llm_timeout_seconds
            ) from exc
        logger.info("非流式调用完成：model=%s 耗时 %.0f ms", model, (time.perf_counter() - started) * 1000)

        if response.status_code != 200:
            raise upstream_error(response.status_code, response.text)
        return response.json()

    async def stream(self, body: ChatCompletionRequest, *, model: str) -> AsyncIterator[dict[str, Any]]:
        """流式：逐个产出上游分块字典，SSE 封帧由上层负责。

        建连与鉴权失败发生在第一个 yield 之前——这样路由层还能返回标准 JSON 错误；
        一旦吐出了第一块，响应头就发出去了，状态码改不了，只能把错误塞进流里。
        """
        payload = self._payload(body, model, stream=True)
        started = time.perf_counter()
        chunks = chars = 0
        first_chunk_ms: float | None = None
        first_token_ms: float | None = None
        usage_seen = False
        try:
            async with self.http.stream("POST", self.url, json=payload) as response:
                if response.status_code != 200:
                    raw = (await response.aread()).decode("utf-8", "replace")
                    raise upstream_error(response.status_code, raw)

                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[len("data:") :].strip()
                    if data == "[DONE]":
                        break
                    try:
                        piece = json.loads(data)
                    except json.JSONDecodeError:
                        logger.warning("丢弃无法解析的上游分块：%s", data[:200])
                        continue

                    # 顺手统计与测延迟；分块原样产出，不改上游字段
                    if piece.get("usage"):
                        usage_seen = True
                    text = "".join((c.get("delta") or {}).get("content") or "" for c in piece.get("choices") or [])
                    chunks += 1
                    chars += len(text)
                    if first_chunk_ms is None:
                        first_chunk_ms = (time.perf_counter() - started) * 1000
                        logger.info("首帧延迟 %.0f ms（流式链路）", first_chunk_ms)
                    # 首正文：用户看到第一个字。思考模型会先吐一串 reasoning_content，这段差值就是思考耗时
                    if first_token_ms is None and text:
                        first_token_ms = (time.perf_counter() - started) * 1000
                        logger.info("首个正文 token 延迟 %.0f ms", first_token_ms)
                    yield piece
        except httpx.HTTPError as exc:
            raise transport_error(
                exc, base_url=self.settings.llm_base_url, timeout_seconds=self.settings.llm_timeout_seconds
            ) from exc
        finally:
            if not usage_seen:
                logger.warning("上游流式响应没有回 usage：这次成本按字符估算，检查是否支持 stream_options")
            logger.info(
                "流式结束：model=%s 分块=%d 正文字符=%d usage=%s 首帧=%s ms 首正文=%s ms 总耗时=%.0f ms",
                model,
                chunks,
                chars,
                "有" if usage_seen else "无",
                f"{first_chunk_ms:.0f}" if first_chunk_ms else "-",
                f"{first_token_ms:.0f}" if first_token_ms else "-",
                (time.perf_counter() - started) * 1000,
            )
