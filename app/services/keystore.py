"""项目层密钥库：`api_keys` 表的读写。

关键约束：**库里永远不存明文**。创建时返回一次明文，之后只能靠 `key_hash` 匹配。
明文丢了就只能吊销重发——这正是 GitHub / Stripe 这类平台的做法。

所有方法都是同步的（sqlite3 是同步 API），调用方必须用 `asyncio.to_thread` 包一层，
否则一次磁盘写入会卡住整个事件循环里的所有请求。
"""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..storage.db import connect
from .auth import Principal, generate_api_key, hash_key, key_id_of


@dataclass(frozen=True)
class ApiKeyRecord:
    key_id: str
    label: str
    owner: str
    quota_requests: int | None
    quota_tokens: int | None
    rate_per_minute: float
    max_concurrency: int
    allowed_models: frozenset[str] | None
    status: str
    created_at: str

    @property
    def active(self) -> bool:
        return self.status == "active"

    def to_principal(self) -> Principal:
        return Principal(
            kind="api_key",
            key_id=self.key_id,
            owner=self.owner,
            label=self.label,
            quota_requests=self.quota_requests,
            quota_tokens=self.quota_tokens,
            rate_per_minute=self.rate_per_minute,
            max_concurrency=self.max_concurrency,
            allowed_models=self.allowed_models,
        )


def _split_models(raw: str | None) -> frozenset[str] | None:
    """空串 = 不限制，整个模型目录都能调。"""
    names = frozenset(item.strip() for item in (raw or "").split(",") if item.strip())
    return names or None


def _row_to_record(row: sqlite3.Row) -> ApiKeyRecord:
    return ApiKeyRecord(
        key_id=row["key_id"],
        label=row["label"],
        owner=row["owner"],
        quota_requests=row["quota_requests"],
        quota_tokens=row["quota_tokens"],
        rate_per_minute=row["rate_per_minute"],
        max_concurrency=row["max_concurrency"],
        allowed_models=_split_models(row["allowed_models"]),
        status=row["status"],
        created_at=row["created_at"],
    )


class KeyStore:
    def __init__(self, db_file: Path) -> None:
        self.db_file = db_file

    def create(
        self,
        *,
        label: str = "",
        owner: str = "anonymous",
        quota_requests: int | None = None,
        quota_tokens: int | None = None,
        rate_per_minute: float = 60.0,
        max_concurrency: int = 4,
        allowed_models: str | None = None,
        plain_key: str | None = None,
    ) -> tuple[ApiKeyRecord, str]:
        """建一把密钥，返回 (记录, 明文)。明文只有这一次机会能拿到。

        `plain_key` 只在 bootstrap（用环境变量预置一把固定密钥）时传，正常创建一律随机生成。
        """
        plain = plain_key or generate_api_key()
        record = ApiKeyRecord(
            key_id=key_id_of(plain),
            label=label,
            owner=owner,
            quota_requests=quota_requests,
            quota_tokens=quota_tokens,
            rate_per_minute=rate_per_minute,
            max_concurrency=max_concurrency,
            allowed_models=_split_models(allowed_models),
            status="active",
            created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        with connect(self.db_file) as conn:
            conn.execute(
                """
                INSERT INTO api_keys (key_id, key_hash, label, owner, quota_requests, quota_tokens,
                                      rate_per_minute, max_concurrency, allowed_models, status, created_at)
                VALUES (:key_id, :key_hash, :label, :owner, :quota_requests, :quota_tokens,
                        :rate_per_minute, :max_concurrency, :allowed_models, :status, :created_at)
                ON CONFLICT(key_hash) DO UPDATE SET
                    label=excluded.label, owner=excluded.owner,
                    quota_requests=excluded.quota_requests, quota_tokens=excluded.quota_tokens,
                    rate_per_minute=excluded.rate_per_minute, max_concurrency=excluded.max_concurrency,
                    allowed_models=excluded.allowed_models, status='active'
                """,
                {
                    "key_id": record.key_id,
                    "key_hash": hash_key(plain),
                    "label": record.label,
                    "owner": record.owner,
                    "quota_requests": record.quota_requests,
                    "quota_tokens": record.quota_tokens,
                    "rate_per_minute": record.rate_per_minute,
                    "max_concurrency": record.max_concurrency,
                    "allowed_models": ",".join(sorted(record.allowed_models)) if record.allowed_models else "",
                    "status": record.status,
                    "created_at": record.created_at,
                },
            )
        return record, plain

    def find_by_plain(self, plain: str) -> ApiKeyRecord | None:
        """认证入口：拿明文算哈希去查，永远不做「把库里所有密钥解密后比对」这种事。"""
        with connect(self.db_file) as conn:
            row = conn.execute("SELECT * FROM api_keys WHERE key_hash = ?", (hash_key(plain),)).fetchone()
        return _row_to_record(row) if row else None

    def find(self, key_id: str) -> ApiKeyRecord | None:
        with connect(self.db_file) as conn:
            row = conn.execute("SELECT * FROM api_keys WHERE key_id = ?", (key_id,)).fetchone()
        return _row_to_record(row) if row else None

    def list(self) -> list[ApiKeyRecord]:
        with connect(self.db_file) as conn:
            rows = conn.execute("SELECT * FROM api_keys ORDER BY created_at").fetchall()
        return [_row_to_record(row) for row in rows]

    def revoke(self, key_id: str) -> bool:
        """吊销而不是删除：历史用量记录还要靠 key_id 对得上账。"""
        with connect(self.db_file) as conn:
            cursor = conn.execute("UPDATE api_keys SET status='revoked' WHERE key_id = ?", (key_id,))
        return cursor.rowcount > 0

    def update_policy(
        self,
        key_id: str,
        *,
        quota_requests: int | None = None,
        quota_tokens: int | None = None,
        rate_per_minute: float | None = None,
        max_concurrency: int | None = None,
        allowed_models: str | None = None,
    ) -> bool:
        """改额度。传 None 表示这一项不动——想「取消限制」要显式传 0，语义上分开。"""
        fields: list[str] = []
        params: dict[str, object] = {"key_id": key_id}
        mapping = {
            "quota_requests": quota_requests,
            "quota_tokens": quota_tokens,
            "rate_per_minute": rate_per_minute,
            "max_concurrency": max_concurrency,
        }
        for column, value in mapping.items():
            if value is None:
                continue
            fields.append(f"{column} = :{column}")
            if column.startswith("quota"):
                params[column] = value or None  # 配额列存 NULL 表示不限，传 0 就是取消上限
            else:
                params[column] = value          # 速率/并发列 NOT NULL，0 本身就表示不限
        if allowed_models is not None:
            names = _split_models(allowed_models)
            fields.append("allowed_models = :allowed_models")
            params["allowed_models"] = ",".join(sorted(names)) if names else ""
        if not fields:
            return False
        with connect(self.db_file) as conn:
            cursor = conn.execute(
                f"UPDATE api_keys SET {', '.join(fields)} WHERE key_id = :key_id",  # noqa: S608 列名来自白名单
                params,
            )
        return cursor.rowcount > 0

    def bootstrap(self, plain_key: str, *, label: str = "bootstrap") -> ApiKeyRecord | None:
        """用环境变量预置一把固定密钥，方便 curl 手测。

        幂等：已存在且有效就直接返回；被吊销过就靠 create 里的 upsert 重新激活。
        """
        if not plain_key:
            return None
        existing = self.find_by_plain(plain_key)
        if existing is not None and existing.active:
            return existing
        record, _ = self.create(label=label, owner="bootstrap", plain_key=plain_key)
        return record
