"""路由层共用的小工具。

路由层只做三件事：拿到 Principal、把依赖组装成 ChatContext、决定用哪种响应形态返回。
业务逻辑一律不写在这里——所以网关路由和直连路由能共用同一个 `execute_chat`。
"""

import json
from typing import Any

from fastapi import Request, Response
from fastapi.responses import StreamingResponse

from ..errors import AuthError
from ..schemas import ChatCompletionRequest
from ..services.auth import Principal
from ..services.chat import ChatCall, build_context

# 关闭代理缓冲，分块才能实时到达；X-Accel-Buffering 是给 nginx 看的
STREAM_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def require_principal(request: Request) -> Principal:
    """从 scope state 里取认证中间件放进去的 Principal。

    取不到就拒绝——**fail closed**。走到这个分支说明中间件没装上、或者路径前缀配错了，
    这时候静默放行等于开了个不鉴权的后门，而且不会有任何报错提示你。
    """
    principal = getattr(request.state, "principal", None)
    if principal is None:
        raise AuthError("网关认证未生效，已拒绝请求（检查 AuthMiddleware 是否装配、路径前缀是否匹配）")
    return principal


async def execute_chat(body: ChatCompletionRequest, request: Request, response: Response, *, principal: Principal):
    """一次对话补全的完整执行流程。三条路里的前两条都走这里。

    顺序不能换：
      ChatCall(...)  解析模型 → 不在白名单立刻 400，此时还没占配额、没碰上游
      await admit()  配额判定 → 超了立刻 429，此时响应头还没发，能返回标准 JSON
      run_*()        真正调用；流式一旦开始，后面的错误只能塞进流里
    """
    ctx = build_context(request, principal=principal, route=request.url.path)
    call = ChatCall(body, ctx)
    await call.admit()

    if not body.stream:
        payload: dict[str, Any] = await call.run_complete()
        # 成本信息走响应头而不是塞进 body：body 必须和上游原样一致，
        # 否则严格的 OpenAI SDK 会因为多了字段而解析失败。ensure_ascii 保证头里全是 ASCII。
        response.headers["X-Gateway-Usage"] = json.dumps(call.snapshot(), separators=(",", ":"))
        return payload

    return StreamingResponse(call.run_stream(), media_type="text/event-stream", headers=STREAM_HEADERS)
