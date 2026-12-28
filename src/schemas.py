from pydantic import BaseModel, Field


class ChatMessage(BaseModel):

    role: str
    content: str


class ChatCompletionRequest(BaseModel):

    model: str = "qwen3.7-flash"                          # 有默认值 → 可不传
    messages: list[ChatMessage]                           # 没有默认值 → 必填；里面每一项还要再按 ChatMessage 校验
    temperature: float | None = Field(default=None, ge=0, le=2)   # 可选，但传了就要在 [0, 2] 之间
    max_tokens: int | None = None
    stream: bool = False


class ChatRequest(BaseModel):

    user_id: str = Field(min_length=1)      # 必填；min_length=1 → 空字符串直接 422
    message: str = Field(min_length=1)


class ChatResponse(BaseModel):

    reply: str = Field(default="")
