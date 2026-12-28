import os

from fastapi import APIRouter, Request

from .schemas import ChatCompletionRequest, ChatRequest, ChatResponse

router = APIRouter()


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/config/status")
async def config_status() -> dict[str, bool]:
    # 只回报“有没有配”，不回传密钥本身
    return {"llm_api_key_configured": bool(os.getenv("LLM_API_KEY"))}


@router.post("/chat", response_model=ChatResponse)
async def chat(body: ChatRequest) -> ChatResponse:
    # 第 2 天阶段：先返回固定假回复，接上 LLM 客户端后替换这里
    return ChatResponse(reply=f"（固定回复）已收到 {body.user_id} 的消息：{body.message}")


@router.post("/v1/chat/completions")
async def chat_completions(body: ChatCompletionRequest, request: Request):
    upstream = request.app.state.upstream       # app.state 是整个服务共用的一个储物柜，启动时放进去的东西每个请求都能取
    if body.stream:
        ...                                     # 流式：下一节
    return await upstream.complete(body)        # 等上游返回一个字典，FastAPI 发成 JSON
