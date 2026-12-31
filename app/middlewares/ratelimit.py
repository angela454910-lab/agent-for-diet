"""限流中间件：令牌桶（速率）+ 计数闸门（并发）。

单机版，全在进程内存里。这是刻意的取舍——
分布式限流要引 Redis（slowapi / fastapi-limiter 都是这么做的），但这个项目跑单进程，
引 Redis 只会让「理解限流原理」这件事被部署细节淹没。
换成分布式要改的只有 `BucketRegistry` 和 `ConcurrencyGate` 两个类的内部实现，
中间件的调用方式（acquire / release 语义）完全不变，所以后面要升级也不用动业务代码。

两件事必须分开做，因为它们防的是不同的东西：
- **速率**（每分钟多少次）防的是「长时间平均压力」，用令牌桶，允许攒着突发
- **并发**（同时有多少个在跑）防的是「资源被长请求占死」，对流式接口尤其关键：
  一个流式请求可能挂 30 秒，速率限制完全管不住它，10 个这样的请求就能把上游连接池抽干
"""

import logging
import time
from collections import OrderedDict

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..errors import RateLimitedError
from ..services.auth import Principal
from .errors import respond_with_error

limiter_logger = logging.getLogger("app.ratelimit")


class TokenBucket:
    """令牌桶：以固定速率往里滴令牌，取到令牌才放行，取不到就限流。

    和「固定窗口计数」相比的好处：窗口计数在边界处会漏——限 60/分钟时，
    在 0:59 发 60 个、1:01 再发 60 个，两秒内实际通过了 120 个。
    令牌桶没有边界，稳态速率永远是 refill_per_second。
    """

    __slots__ = ("capacity", "refill_per_second", "tokens", "updated_at")

    def __init__(self, capacity: float, refill_per_second: float) -> None:
        self.capacity = float(capacity)
        self.refill_per_second = float(refill_per_second)
        self.tokens = float(capacity)  # 初始是满的：新密钥不该一上来就被限
        self.updated_at = time.monotonic()

    def reconfigure(self, capacity: float, refill_per_second: float) -> None:
        """管理员改了速率配置，已有的桶要跟着变，不然要等重启才生效。"""
        self.capacity = float(capacity)
        self.refill_per_second = float(refill_per_second)
        self.tokens = min(self.tokens, self.capacity)

    def try_acquire(self, amount: float = 1.0) -> tuple[bool, float]:
        """返回 (是否放行, 若被拒需要等多少秒)。

        用 monotonic 而不是 time.time()：系统时钟被 NTP 往回拨时，
        time() 会算出负的流逝时间，桶里的令牌会凭空变少甚至变成负数。
        """
        now = time.monotonic()
        elapsed = max(0.0, now - self.updated_at)
        self.updated_at = now
        self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_per_second)

        if self.tokens >= amount:
            self.tokens -= amount
            return True, 0.0
        deficit = amount - self.tokens
        retry_after = deficit / self.refill_per_second if self.refill_per_second > 0 else 60.0
        return False, retry_after


class BucketRegistry:
    """按 key_id 缓存令牌桶，带 LRU 淘汰。

    必须淘汰：密钥是能被不断创建的，一个不淘汰的 dict 就是一块缓慢增长的内存，
    也就是一个不需要认证就能触发的 OOM。
    """

    def __init__(self, max_keys: int = 4096) -> None:
        self._buckets: OrderedDict[str, TokenBucket] = OrderedDict()
        self._max_keys = max_keys

    def acquire(self, key: str, rate_per_minute: float) -> tuple[bool, float, float]:
        """返回 (是否放行, retry_after 秒, 剩余令牌)。rate_per_minute <= 0 表示不限速。"""
        if rate_per_minute <= 0:
            return True, 0.0, float("inf")

        bucket = self._buckets.get(key)
        if bucket is None:
            # 容量 = 每分钟速率：攒满一分钟不用，就能在一瞬间突发一整分钟的量。
            # 想让突发更收敛就把容量调小（比如 rate/6），那是「平滑度」和「容忍突发」之间的取舍。
            bucket = TokenBucket(capacity=rate_per_minute, refill_per_second=rate_per_minute / 60.0)
            self._buckets[key] = bucket
            while len(self._buckets) > self._max_keys:
                self._buckets.popitem(last=False)  # 淘汰最久没用的
        else:
            self._buckets.move_to_end(key)
            if bucket.capacity != rate_per_minute:
                bucket.reconfigure(rate_per_minute, rate_per_minute / 60.0)

        allowed, retry_after = bucket.try_acquire()
        return allowed, retry_after, bucket.tokens


class ConcurrencyGate:
    """并发闸门：一个计数器，进来 +1，响应真正结束 -1。

    没有加锁，因为整段「读当前值 → 判断 → 写回」之间没有任何 await。
    asyncio 是单线程协作式调度，没有 await 就不会被切走，所以这段天然是原子的。
    这也是为什么它必须写成同步方法——一旦中间插进一个 await，原子性就没了。
    """

    def __init__(self) -> None:
        self._inflight: dict[str, int] = {}

    def try_acquire(self, key: str, limit: int) -> bool:
        if limit <= 0:
            return True
        current = self._inflight.get(key, 0)
        if current >= limit:
            return False
        self._inflight[key] = current + 1
        return True

    def release(self, key: str) -> None:
        current = self._inflight.get(key, 0)
        if current <= 1:
            self._inflight.pop(key, None)  # 归零就把 key 删掉，别留下无限增长的字典
        else:
            self._inflight[key] = current - 1

    def inflight(self, key: str) -> int:
        return self._inflight.get(key, 0)


class Limiter:
    """把两种限流器打包成一个对象，挂在 app.state 上，中间件和路由都从这里取。"""

    def __init__(self, max_keys: int = 4096) -> None:
        self.buckets = BucketRegistry(max_keys)
        self.concurrency = ConcurrencyGate()


class RateLimitMiddleware:
    def __init__(self, app: ASGIApp, *, limiter: Limiter) -> None:
        self.app = app
        self.limiter = limiter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Principal 由外层的 AuthMiddleware 放进 scope["state"]。
        # 取不到就说明这条路径不在保护范围内（/health、/internal 等），不限流。
        state = scope.get("state") or {}
        principal: Principal | None = state.get("principal")
        if principal is None or principal.unlimited:
            await self.app(scope, receive, send)
            return

        key = principal.key_id
        path = scope.get("path", "")

        # 先查速率：这是纯内存计算，比后面的配额查库便宜得多，便宜的检查放前面
        allowed, retry_after, remaining = self.limiter.buckets.acquire(key, principal.rate_per_minute)
        if not allowed:
            await respond_with_error(
                RateLimitedError(
                    f"请求过于频繁：{principal.key_id} 的限速是 {principal.rate_per_minute:g} 次/分钟，"
                    f"请 {retry_after:.0f} 秒后重试",
                    retry_after=retry_after,
                    limit={"rate_per_minute": principal.rate_per_minute, "scope": "rate"},
                ),
                scope,
                receive,
                send,
            )
            return

        if not self.limiter.concurrency.try_acquire(key, principal.max_concurrency):
            await respond_with_error(
                RateLimitedError(
                    f"并发已达上限：{principal.key_id} 同时最多 {principal.max_concurrency} 个请求，"
                    f"当前 {self.limiter.concurrency.inflight(key)} 个在跑（流式请求要等流结束才释放）",
                    retry_after=1.0,
                    limit={"max_concurrency": principal.max_concurrency, "scope": "concurrency"},
                ),
                scope,
                receive,
                send,
            )
            return

        released = False

        async def send_wrapper(message: Message) -> None:
            """在**最后一个 body 分块**发出时才释放并发额度。

            这是整个限流里最容易做错的一点。路由函数 `return StreamingResponse(...)` 的那一刻，
            流才刚开始发；如果在那里释放（比如用 `Depends` 的 yield 收尾），
            并发限制就完全形同虚设——100 个流式请求会「同时都只占用了一瞬间」。
            只有 ASGI 这一层能看到 `more_body=False`，也就是响应真正结束的时刻。
            """
            nonlocal released
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                headers.append((b"x-ratelimit-limit", str(int(principal.rate_per_minute)).encode()))
                headers.append((b"x-ratelimit-remaining", str(int(remaining) if remaining != float("inf") else -1).encode()))
                headers.append((b"x-concurrency-inflight", str(self.limiter.concurrency.inflight(key)).encode()))
                message = {**message, "headers": headers}
            elif message["type"] == "http.response.body" and not message.get("more_body", False):
                if not released:
                    released = True
                    self.limiter.concurrency.release(key)
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            if not released:
                # 客户端中途断开或异常穿透时，最后一块 body 永远不会发出来。
                # 不在这里兜底，这把密钥的并发额度就被永久占掉一格——多断几次就彻底卡死，
                # 而且现象是「莫名 429」，极难排查。这类「额度泄漏」是限流实现里最常见的 bug。
                released = True
                self.limiter.concurrency.release(key)
                limiter_logger.warning("并发额度兜底释放 path=%s key=%s", path, key)
