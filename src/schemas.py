from pydantic import BaseModel, ConfigDict, Field


class ChatMessage(BaseModel):

    role: str
    content: str


class ChatCompletionRequest(BaseModel):
    # extra="allow"：tools、top_p 这类新参数原样透传给上游，不用每次改 schema
    model_config = ConfigDict(extra="allow")

    model: str | None = None                                # 不传就用 .env 里的 LLM_MODEL
    messages: list[ChatMessage] = Field(min_length=1)       # 空数组直接 422
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=1)
    stream: bool = False
