"""用量记账 + 配额判定 + 汇总。

一次调用的生命周期分两步，中间隔着一整个上游请求：

    admit()  ── 进门前：查当日已用量，判定配额，同时插入一条 status='reserved' 的占位记录
       │        （检查和插入在同一个 BEGIN IMMEDIATE 事务里，见下方注释）
       ▼
    settle() ── 出门时：拿到真实 usage / 成本 / 耗时，把占位记录更新成 ok 或 error

为什么要「先占位再结算」而不是「结束后再写一条」：
配额判定读的是当日记录数，如果只在结束时写，那么并发打进来 10 个请求时，这 10 个在判定时看到的
已用量都是 0，配额会被集体击穿。占位记录让「我已经用掉一次」这件事在请求开始时就可见。
"""

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..errors import QuotaExceededError
from ..schemas import ChatCompletionRequest
from ..storage.db import connect
from ..tokens import estimate_message_tokens, estimate_tokens
from .auth import Principal

logger = logging.getLogger(__name__)

# 计入配额的记录状态。rejected 不算——被拒的请求没消耗上游资源，不该占额度
COUNTED_STATUSES = ("reserved", "ok", "error")


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    estimated: bool = False  # True 表示上游没给 usage，是本地按字符估的

    def as_dict(self) -> dict[str, int | bool]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "estimated": self.estimated,
        }


def extract_usage(payload: dict[str, Any]) -> Usage | None:
    """从上游响应里读 usage。非流式读整体，流式读带 usage 的那个末块（choices 为空）。"""
    raw = payload.get("usage")
    if not isinstance(raw, dict):
        return None
    prompt = _as_int(raw.get("prompt_tokens"))
    completion = _as_int(raw.get("completion_tokens"))
    if not prompt and not completion:
        return None
    return Usage(prompt, completion, _as_int(raw.get("total_tokens")) or prompt + completion)


def estimate_usage(body: ChatCompletionRequest, completion_text: str) -> Usage:
    """上游没给 usage 时的兜底估算。宁可标着「估算」记进去，也不要让成本账缺一笔。"""
    prompt = estimate_message_tokens([message.model_dump() for message in body.messages])
    completion = estimate_tokens(completion_text)
    return Usage(prompt, completion, prompt + completion, estimated=True)


def estimate_prompt(body: ChatCompletionRequest) -> Usage:
    """调用失败时只估输入部分：输出还没产生，记 0 比瞎估诚实。"""
    prompt = estimate_message_tokens([message.model_dump() for message in body.messages])
    return Usage(prompt, 0, prompt, estimated=True)


@dataclass(frozen=True)
class Reservation:
    """admit() 返回的占位凭证，settle() 时靠 record_id 找回那一行。"""

    record_id: int
    day: str
    used_requests: int
    used_tokens: int


def _today() -> str:
    """按本机时区切天。配额是「每天多少次」，用 UTC 切会让国内用户在早上 8 点被重置。"""
    return datetime.now().astimezone().date().isoformat()


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _seconds_until_next_day() -> int:
    now = datetime.now().astimezone()
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((midnight - now).total_seconds()))


def _as_int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


class UsageStore:
    def __init__(self, db_file: Path) -> None:
        self.db_file = db_file

    # ---------- 写入 ----------

    def admit(
        self,
        principal: Principal,
        *,
        request_id: str,
        route: str,
        model: str,
        stream: bool,
    ) -> Reservation:
        """配额判定 + 占位。超额抛 QuotaExceededError（429）。

        被拒的请求也会留下一条 `status='rejected'` 的审计记录，但它不计入配额——
        否则一个已经超额的客户端每重试一次就把自己往后推一天。
        """
        try:
            return self._admit(principal, request_id=request_id, route=route, model=model, stream=stream)
        except QuotaExceededError as exc:
            self.refuse(principal, request_id=request_id, route=route, model=model, reason=exc.message)
            raise

    def _admit(
        self,
        principal: Principal,
        *,
        request_id: str,
        route: str,
        model: str,
        stream: bool,
    ) -> Reservation:
        day = _today()
        with connect(self.db_file) as conn:
            # BEGIN IMMEDIATE 立刻抢写锁：并发的多个 admit 被数据库串行化，
            # 「查已用量」和「插占位」之间不可能被别人插进来，配额因此不会被并发击穿。
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    f"""
                    SELECT COUNT(*) AS requests, COALESCE(SUM(total_tokens), 0) AS tokens
                      FROM usage_records
                     WHERE key_id = ? AND day = ? AND status IN ({",".join("?" * len(COUNTED_STATUSES))})
                    """,
                    (principal.key_id, day, *COUNTED_STATUSES),
                ).fetchone()
                used_requests, used_tokens = row["requests"], row["tokens"]
                self._enforce_quota(principal, used_requests, used_tokens)

                cursor = conn.execute(
                    """
                    INSERT INTO usage_records
                        (day, ts, request_id, key_id, owner, route, model, stream, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'reserved')
                    """,
                    (day, _now(), request_id, principal.key_id, principal.owner, route, model, int(stream)),
                )
                record_id = cursor.lastrowid
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        return Reservation(record_id=int(record_id), day=day, used_requests=used_requests, used_tokens=used_tokens)

    def _enforce_quota(self, principal: Principal, used_requests: int, used_tokens: int) -> None:
        if principal.quota_requests and used_requests >= principal.quota_requests:
            raise QuotaExceededError(
                f"当日请求数配额已用尽（{used_requests}/{principal.quota_requests}），"
                f"次日 0 点重置，或联系管理员提高额度",
                retry_after=_seconds_until_next_day(),
                quota={"limit": principal.quota_requests, "used": used_requests, "unit": "requests_per_day"},
            )
        if principal.quota_tokens and used_tokens >= principal.quota_tokens:
            raise QuotaExceededError(
                f"当日 token 配额已用尽（{used_tokens}/{principal.quota_tokens}），"
                f"次日 0 点重置，或联系管理员提高额度",
                retry_after=_seconds_until_next_day(),
                quota={"limit": principal.quota_tokens, "used": used_tokens, "unit": "tokens_per_day"},
            )

    def settle(
        self,
        reservation: Reservation,
        *,
        status: str,
        usage: Usage,
        cost: float,
        currency: str,
        latency_ms: float | None = None,
        first_token_ms: float | None = None,
        error: str = "",
    ) -> None:
        """把占位记录结算掉。失败只记日志、不往外抛：用户已经拿到答案了，不该因为记账挂了就报错。"""
        try:
            with connect(self.db_file) as conn:
                conn.execute(
                    """
                    UPDATE usage_records
                       SET status = ?, prompt_tokens = ?, completion_tokens = ?, total_tokens = ?,
                           tokens_estimated = ?, cost = ?, currency = ?, latency_ms = ?,
                           first_token_ms = ?, error = ?
                     WHERE id = ?
                    """,
                    (
                        status,
                        usage.prompt_tokens,
                        usage.completion_tokens,
                        usage.total_tokens,
                        int(usage.estimated),
                        cost,
                        currency,
                        latency_ms,
                        first_token_ms,
                        error[:500],
                        reservation.record_id,
                    ),
                )
        except sqlite3.Error:
            logger.exception("用量记录结算失败：record_id=%s", reservation.record_id)

    def refuse(self, principal: Principal, *, request_id: str, route: str, model: str, reason: str) -> None:
        """被配额拦下的请求也留一条 status='rejected'，用于审计「谁在什么时候撞了墙」。不计入配额。"""
        try:
            with connect(self.db_file) as conn:
                conn.execute(
                    """
                    INSERT INTO usage_records
                        (day, ts, request_id, key_id, owner, route, model, stream, status, error)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'rejected', ?)
                    """,
                    (_today(), _now(), request_id, principal.key_id, principal.owner, route, model, reason[:500]),
                )
        except sqlite3.Error:
            logger.exception("拒绝记录写入失败：key_id=%s", principal.key_id)

    # ---------- 查询 ----------

    def summary(self, *, key_id: str | None = None, day: str | None = None) -> dict[str, Any]:
        """按密钥 + 日期汇总。验收要求的「能按密钥/日期汇总」就是这个。"""
        where, params = [], []
        if key_id:
            where.append("key_id = ?")
            params.append(key_id)
        if day:
            where.append("day = ?")
            params.append(day)
        clause = f"WHERE {' AND '.join(where)}" if where else ""

        with connect(self.db_file) as conn:
            totals = conn.execute(
                f"""
                SELECT COUNT(*) AS calls,
                       COALESCE(SUM(prompt_tokens), 0)     AS prompt_tokens,
                       COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                       COALESCE(SUM(total_tokens), 0)      AS total_tokens,
                       COALESCE(SUM(cost), 0)              AS cost,
                       COALESCE(AVG(latency_ms), 0)        AS avg_latency_ms,
                       COALESCE(AVG(first_token_ms), 0)    AS avg_first_token_ms,
                       SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END)        AS ok_calls,
                       SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END)     AS error_calls,
                       SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END)  AS rejected_calls,
                       SUM(CASE WHEN tokens_estimated = 1 THEN 1 ELSE 0 END) AS estimated_calls
                  FROM usage_records {clause}
                """,
                params,
            ).fetchone()

            by_model = conn.execute(
                f"""
                SELECT model, COUNT(*) AS calls, COALESCE(SUM(total_tokens), 0) AS total_tokens,
                       COALESCE(SUM(cost), 0) AS cost
                  FROM usage_records {clause}
                 GROUP BY model ORDER BY cost DESC
                """,
                params,
            ).fetchall()

            by_day = conn.execute(
                f"""
                SELECT day, COUNT(*) AS calls, COALESCE(SUM(total_tokens), 0) AS total_tokens,
                       COALESCE(SUM(cost), 0) AS cost
                  FROM usage_records {clause}
                 GROUP BY day ORDER BY day DESC LIMIT 30
                """,
                params,
            ).fetchall()

        return {
            "filter": {"key_id": key_id, "day": day},
            "totals": dict(totals) if totals else {},
            "by_model": [dict(row) for row in by_model],
            "by_day": [dict(row) for row in by_day],
        }

    def recent(self, limit: int = 20, *, key_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM usage_records"
        params: list[Any] = []
        if key_id:
            query += " WHERE key_id = ?"
            params.append(key_id)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(limit, 200)))
        with connect(self.db_file) as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]
