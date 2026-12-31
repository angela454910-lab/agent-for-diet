"""三层凭证模型里的前两层：项目层 `sk-` 密钥 与 用户层 `access_token`。

第三层（上游根密钥 `LLM_API_KEY`）不在这里——它只存在 `Settings` 里，只有 `clients/openai_compatible.py`
会把它拼进 Authorization 头，任何响应体和日志都不该出现它（`middlewares/context.py` 有脱敏 filter 兜底）。

两层凭证最终都被归一成同一个 `Principal`，下游的限流、配额、记账只认 Principal，
不关心调用方到底拿的是哪种凭证——这是「认证」和「授权/计量」解耦的关键。
"""

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any, Literal

from ..errors import AuthError

KEY_PREFIX = "sk-"
TOKEN_VERSION = "at1"  # 用户层 token 的版本前缀，将来换签名算法时可以并存


@dataclass(frozen=True)
class Principal:
    """一次调用的「身份 + 授权 + 计量口径」。

    kind:
      api_key      项目层 sk- 密钥
      access_token 用户层 token（由某个 sk- 密钥签发，配额沿用那把密钥）
      anonymous    直连路由，不鉴权，所有额度不限
    allowed_models 为 None 表示整个模型目录都可用；否则只能调集合内的模型。
    """

    kind: Literal["api_key", "access_token", "anonymous"]
    key_id: str
    owner: str
    label: str = ""
    quota_requests: int | None = None
    quota_tokens: int | None = None
    rate_per_minute: float = 0.0       # 0 = 不限速
    max_concurrency: int = 0           # 0 = 不限并发
    allowed_models: frozenset[str] | None = None

    @property
    def unlimited(self) -> bool:
        return self.kind == "anonymous"

    def as_dict(self) -> dict[str, Any]:
        """给响应体/日志用。注意不含任何明文凭证。"""
        return {
            "kind": self.kind,
            "key_id": self.key_id,
            "owner": self.owner,
            "allowed_models": sorted(self.allowed_models) if self.allowed_models is not None else None,
        }


ANONYMOUS = Principal(kind="anonymous", key_id="direct", owner="anonymous", label="直连路由")


# ---------- 项目层：sk- 密钥 ----------


def generate_api_key(prefix: str = KEY_PREFIX) -> str:
    """20 字节随机数 = 160 bit 熵，够高，所以库里存 SHA-256 就够（不需要 bcrypt）。

    这点和密码不一样：密码是人选的、熵低、必须用慢哈希抗爆破；
    API key 是机器生成的、熵高，攻击者拿到哈希也没法离线撞出来，一次 SHA-256 反而查询更快。
    """
    return prefix + secrets.token_hex(20)


def hash_key(plain: str) -> str:
    return hashlib.sha256(plain.strip().encode("utf-8")).hexdigest()


def key_id_of(plain: str) -> str:
    """可展示的短 id：`sk-` + 密钥哈希的前 8 位。

    从哈希派生，而不是像很多平台那样直接截明文前缀，有两个好处：
    1. key_id 与 key_hash 一一对应，不会出现「两把不同密钥的前缀撞了」导致的主键冲突
    2. 不泄露明文的任何一位——截取明文前缀其实是把密钥的一部分写进了日志和账单
    """
    return "sk-" + hash_key(plain)[:8]


# ---------- 用户层：access_token ----------
# 手写的 HS256 JWT：payload 是 JSON，签名是 HMAC-SHA256，中间用 . 分隔，base64url 不加 padding。
# 不引 PyJWT 的原因：只用到「签名 + 过期」两件事，标准库二十行就够，少一个依赖少一份供应链风险。


def _b64_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def build_access_token(secret: str, *, subject: str, key_id: str, issued_at: int, expires_at: int) -> str:
    """按 HS256 拼一个 token。`issue_access_token` 是它的正常入口，
    把签名逻辑单独拆出来是为了能造「已过期」的 token 做验证测试——
    否则测过期只能真的等 TTL 走完。
    """
    if not secret:
        raise AuthError("服务端没配 AUTH_TOKEN_SECRET，用户层 access_token 已关闭")
    payload = {"sub": subject, "kid": key_id, "iat": issued_at, "exp": expires_at}
    body = _b64_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = _b64_encode(hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest())
    return f"{TOKEN_VERSION}.{body}.{signature}"


def issue_access_token(
    secret: str,
    *,
    subject: str,
    key_id: str,
    ttl_seconds: int,
) -> tuple[str, int]:
    """签发用户层 token。返回 (token, 过期时间戳)。

    `kid` 记的是签发它的那把项目层密钥，这样用 token 进来时，配额和限流能沿用同一套配置，
    用量也记到同一个 key_id 名下，账不会因为换了凭证就断掉。
    """
    issued_at = int(time.time())
    expires_at = issued_at + max(60, ttl_seconds)
    return build_access_token(
        secret, subject=subject, key_id=key_id, issued_at=issued_at, expires_at=expires_at
    ), expires_at


def verify_access_token(secret: str, token: str) -> dict[str, Any]:
    """验签 + 验过期。任何一步不过都抛 401，且**不告诉调用方具体是哪一步**——
    区分「签名错」和「已过期」等于给攻击者一个预言机。日志里可以记细，响应里不行。
    """
    if not secret:
        raise AuthError("服务端没配 AUTH_TOKEN_SECRET，用户层 access_token 已关闭")

    version, _, rest = token.partition(".")
    body, _, signature = rest.partition(".")
    if version != TOKEN_VERSION or not body or not signature:
        raise AuthError("凭证无效")

    expected = _b64_encode(hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(expected, signature):  # 常量时间比较，防时序攻击
        raise AuthError("凭证无效")

    try:
        payload = json.loads(_b64_decode(body))
    except (ValueError, json.JSONDecodeError) as exc:
        raise AuthError("凭证无效") from exc

    expires_at = payload.get("exp")
    if not isinstance(expires_at, int) or expires_at < int(time.time()):
        raise AuthError("凭证已过期，请重新获取")
    if not isinstance(payload.get("sub"), str) or not isinstance(payload.get("kid"), str):
        raise AuthError("凭证无效")
    return payload


def parse_authorization(header: str | None) -> tuple[str, str]:
    """拆 `Authorization: Bearer xxx`，返回 (方案, 凭证)。格式不对抛 401。"""
    if not header or not header.strip():
        raise AuthError("缺少凭证：请在 Authorization 头里带 Bearer <sk-密钥 或 access_token>")
    scheme, _, credential = header.partition(" ")
    if scheme.lower() != "bearer" or not credential.strip():
        raise AuthError("凭证格式不对：应该是 Authorization: Bearer <凭证>")
    return scheme, credential.strip()
