from pydantic import BaseModel, ConfigDict, Field


class ChatMessage(BaseModel):
    role: str
    content: str


class ChatCompletionRequest(BaseModel):
    # extra="allow"：tools、top_p、stream_options 这类新参数原样透传给上游，不用每次改 schema
    model_config = ConfigDict(extra="allow")

    model: str | None = None                                # 不传就用 .env 里的 LLM_MODEL
    messages: list[ChatMessage] = Field(min_length=1)       # 空数组直接 422
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=1)
    stream: bool = False


class TokenRequest(BaseModel):
    """用项目层 sk- 密钥换一个用户层 access_token。"""

    user_id: str = Field(min_length=1, max_length=64)
    ttl_seconds: int | None = Field(default=None, ge=60, le=86400)  # 不传用服务端默认值


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    expires_at: int
    expires_in: int
    key_id: str          # 签发它的密钥，配额和限流都沿用这把
    user_id: str
