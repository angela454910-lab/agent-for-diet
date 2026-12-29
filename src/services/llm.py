import json
import logging
import time
from collections.abc import AsyncIterator

import httpx

from ..config import Settings
from ..schemas import ChatCompletionRequest

logger = logging.getLogger(__name__)


class LLMError(Exception):
    """上游调用失败：message 是一句能看懂的人话，status_code 由接口层直接用作 HTTP 状态码。"""

    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


class LLMClient:
    """OpenAI 兼容协议客户端：换服务商只改 .env，代码不动。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.llm_timeout_seconds, connect=10.0),
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
        )

    @property
    def url(self) -> str:
        return f"{self.settings.llm_base_url}/chat/completions"

    @property
    def model(self) -> str:
        return self.settings.llm_model

    async def aclose(self) -> None:
        await self.http.aclose()

    def _payload(self, body: ChatCompletionRequest, stream: bool) -> dict:
        if not self.settings.llm_api_key:
            raise LLMError("还没配密钥：在 .env 里填 LLM_API_KEY 后重启服务", 503)
        model = (body.model or self.settings.llm_model).strip()
        if not model:
            raise LLMError("没指定模型：请求体里传 model，或在 .env 里配 LLM_MODEL", 422)
        payload = body.model_dump(exclude_none=True, exclude={"model", "stream"})
        payload["model"] = model
        payload["stream"] = stream
        if not stream:
            payload.pop("stream_options", None)
        return payload

    def _transport_error(self, exc: httpx.HTTPError) -> LLMError:
        base_url = self.settings.llm_base_url
        if isinstance(exc, httpx.TimeoutException):
            return LLMError(
                f"调用模型超时（>{self.settings.llm_timeout_seconds:g} 秒）：可重试，或调大 LLM_TIMEOUT_SECONDS",
                504,
            )
        if isinstance(exc, httpx.ConnectError):
            return LLMError(f"连不上上游 {base_url}：检查网络与 LLM_BASE_URL 是否写对（{exc}）")
        # 连接已经建好之后才断的：上游崩了、返回体不完整、被代理掐了，改 base_url 没用
        return LLMError(f"与上游 {base_url} 的连接中断：{type(exc).__name__}: {exc}")

    async def complete(self, body: ChatCompletionRequest) -> dict:
        """非流式：等上游一次性返回完整 JSON。"""
        payload = self._payload(body, stream=False)
        started = time.perf_counter()
        try:
            response = await self.http.post(self.url, json=payload)
        except httpx.HTTPError as exc:
            raise self._transport_error(exc) from exc
        elapsed_ms = (time.perf_counter() - started) * 1000

        if response.status_code != 200:
            raise _upstream_error(response.status_code, response.text)
        logger.info("非流式调用完成：耗时 %.0f ms", elapsed_ms)
        return response.json()

    async def stream(self, body: ChatCompletionRequest) -> AsyncIterator[dict]:
        """流式：逐个产出上游分块字典，SSE 封帧由接口层负责。

        建连与鉴权失败发生在第一个 yield 之前，接口层据此仍能返回标准 JSON 错误。
        """
        payload = self._payload(body, stream=True)
        started = time.perf_counter()
        chunks = chars = 0
        first_chunk_ms = None
        first_token_ms = None
        try:
            async with self.http.stream("POST", self.url, json=payload) as response:
                if response.status_code != 200:
                    raw = (await response.aread()).decode("utf-8", "replace")
                    raise _upstream_error(response.status_code, raw)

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
                    text = "".join(
                        (c.get("delta") or {}).get("content") or ""
                        for c in piece.get("choices") or []
                    )
                    chunks += 1
                    chars += len(text)
                    # 首帧：上游第一个分块到达，证明流式链路是通的
                    if first_chunk_ms is None:
                        first_chunk_ms = (time.perf_counter() - started) * 1000
                        logger.info("首帧延迟 %.0f ms（流式链路，验收线 2000 ms）", first_chunk_ms)
                    # 首正文：用户看到第一个字。思考模型会先吐一串 reasoning_content，这段差值就是思考耗时
                    if first_token_ms is None and text:
                        first_token_ms = (time.perf_counter() - started) * 1000
                        logger.info("首个正文 token 延迟 %.0f ms", first_token_ms)
                    yield piece
        except httpx.HTTPError as exc:
            raise self._transport_error(exc) from exc
        finally:
            logger.info(
                "流式结束：分块=%d 正文字符=%d 首帧=%s ms 首正文=%s ms 总耗时=%.0f ms",
                chunks,
                chars,
                f"{first_chunk_ms:.0f}" if first_chunk_ms else "-",
                f"{first_token_ms:.0f}" if first_token_ms else "-",
                (time.perf_counter() - started) * 1000,
            )


def _upstream_error(status_code: int, raw_body: str) -> LLMError:
    """把上游状态码翻译成一句知道该改哪里的提示，并附原文方便定位。"""
    hints = {
        400: "上游认为请求参数不合法（常见原因：模型名写错、messages 为空、参数越界）",
        401: "密钥无效或已过期：确认 .env 里的 LLM_API_KEY 属于这家服务商",
        403: "密钥没有访问该模型的权限",
        404: "地址或模型名不对：LLM_BASE_URL 一般要以 /v1 结尾，model 要用服务商支持的名字",
        429: "上游限流或额度用尽，稍后再试",
    }
    hint = hints.get(status_code, f"上游服务异常（HTTP {status_code}）")
    detail = raw_body.strip()[:200]
    return LLMError(f"{hint}；上游原文：{detail}" if detail else hint, status_code)
