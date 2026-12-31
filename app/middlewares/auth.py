"""认证中间件：把 `Authorization` 头翻译成一个 `Principal`，挂到 `scope["state"]` 上。

为什么用中间件而不是 FastAPI 的 `Depends`：
认证失败要在**进入路由之前**就被拦住，而且限流中间件需要拿到 Principal 才知道按谁的额度算。
依赖注入的执行时机比中间件晚，且每个路由都得记得挂——挂漏一个就是一个不鉴权的后门。
用「路径前缀白名单」的方式，默认是**保护**，例外要显式声明，方向上更安全。

三层密钥在这里只处理前两层：
- 项目层 `sk-...`     → 查库比对 SHA-256 哈希
- 用户层 `at1....`    → HMAC 验签 + 过期校验（无状态，不查库；但会回查签发它的那把密钥是否还有效）
- 上游层 `LLM_API_KEY` → 完全不经过这里，只有 clients/openai_compatible.py 会用到它
"""

import asyncio
import logging
from dataclasses import replace

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from ..config import Settings
from ..errors import AuthError, GatewayError
from ..services.auth import KEY_PREFIX, Principal, parse_authorization, verify_access_token
from ..services.keystore import KeyStore
from .errors import respond_with_error

logger = logging.getLogger(__name__)
auth_logger = logging.getLogger("app.auth")

# 受保护的路径前缀。/health、/config/status、/internal、/docs 都在这个列表之外，直接放行
PROTECTED_PREFIXES = ("/v1/",)


def is_protected(path: str, prefixes: tuple[str, ...] = PROTECTED_PREFIXES) -> bool:
    return path.startswith(prefixes)


def _mask(credential: str) -> str:
    """记日志用：只留前 6 位，够判断「是哪一类凭证」，不足以拿去重放。"""
    return f"{credential[:6]}…(len={len(credential)})" if credential else "<empty>"


class AuthMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        keystore: KeyStore,
        settings: Settings,
        prefixes: tuple[str, ...] = PROTECTED_PREFIXES,
    ) -> None:
        self.app = app
        self.keystore = keystore
        self.settings = settings
        self.prefixes = prefixes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not is_protected(scope.get("path", ""), self.prefixes):
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        try:
            principal = await self.authenticate(Headers(scope=scope))
        except GatewayError as exc:
            auth_logger.warning("认证失败 path=%s type=%s reason=%s", path, exc.error_type, exc.message)
            await respond_with_error(exc, scope, receive, send)
            return
        except Exception:
            # 密钥库读不出来（磁盘满、库被锁）不是调用方的错，返 503 而不是 500，让他知道该重试
            logger.exception("认证过程内部错误 path=%s", path)
            await respond_with_error(AuthError("认证服务暂时不可用，请稍后重试"), scope, receive, send)
            return

        # scope["state"] 会被 Starlette 的 Request.state 复用，路由里 request.state.principal 直接能取到
        scope.setdefault("state", {})["principal"] = principal
        auth_logger.info(
            "认证通过 path=%s kind=%s key=%s owner=%s", path, principal.kind, principal.key_id, principal.owner
        )
        await self.app(scope, receive, send)

    async def authenticate(self, headers: Headers) -> Principal:
        _, credential = parse_authorization(headers.get("Authorization"))

        if credential.startswith(KEY_PREFIX):
            return await self._authenticate_api_key(credential)
        return await self._authenticate_access_token(credential)

    async def _authenticate_api_key(self, credential: str):
        """项目层：拿明文算哈希去库里查。库里没有明文，所以这一步不可能泄露它。"""
        # 查库是同步阻塞 IO，必须丢到线程里，否则一次磁盘读会卡住事件循环上的所有请求
        record = await asyncio.to_thread(self.keystore.find_by_plain, credential)
        if record is None:
            raise AuthError(f"密钥无效：不在密钥库里（{_mask(credential)}）")
        if not record.active:
            raise AuthError(f"密钥已吊销：{record.key_id}")
        return record.to_principal()

    async def _authenticate_access_token(self, credential: str):
        """用户层：验签 + 验过期是无状态的，但还要回查签发它的那把项目层密钥。

        多这一步的原因：token 有 TTL，签发它的密钥被吊销后，token 在过期前仍然是有效签名。
        不回查就等于「吊销密钥」这个操作在 TTL 内完全失效——这是无状态 token 最经典的坑。
        """
        payload = verify_access_token(self.settings.auth_token_secret, credential)
        key_id = payload["kid"]
        record = await asyncio.to_thread(self.keystore.find, key_id)
        if record is None or not record.active:
            raise AuthError(f"签发该 access_token 的密钥（{key_id}）已失效，请重新获取 token")
        # 配额、限流、记账都沿用签发密钥的配置，但 owner 换成 token 里的用户，
        # 这样同一把密钥下不同用户的用量能分开统计，额度却是共享的
        return replace(record.to_principal(), kind="access_token", owner=payload["sub"])
