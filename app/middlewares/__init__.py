"""横切关注点。装配顺序见 app/main.py，顺序错了会出很难查的问题：

    RequestContextMiddleware   最外层：request_id 要覆盖到 CORS 预检和所有拒绝响应
      └ CORSMiddleware         浏览器预检请求不带 Authorization，必须在认证之外被答掉
          └ AuthMiddleware     把凭证翻译成 Principal，放进 scope["state"]
              └ RateLimitMiddleware  按 Principal 限流；并发额度要到响应真正结束才释放
                  └ 路由
"""

from .auth import AuthMiddleware, is_protected
from .context import RequestContextMiddleware, SecretRedactionFilter, log_filters
from .errors import build_error_response, register_error_handlers, respond_with_error
from .ratelimit import BucketRegistry, ConcurrencyGate, Limiter, RateLimitMiddleware, TokenBucket

__all__ = [
    "AuthMiddleware",
    "BucketRegistry",
    "ConcurrencyGate",
    "Limiter",
    "RateLimitMiddleware",
    "RequestContextMiddleware",
    "SecretRedactionFilter",
    "TokenBucket",
    "build_error_response",
    "is_protected",
    "log_filters",
    "register_error_handlers",
    "respond_with_error",
]
