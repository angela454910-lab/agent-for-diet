"""SQLite 存储层：连接管理 + 建表。

为什么用 SQLite 而不是内存字典：S1 的验收要求「用量记录重启后仍可查、能按密钥/日期汇总」。
单机学习项目不值得为此拉起 Postgres/Redis，标准库的 sqlite3 就够，而且事务能直接用来做配额的原子判定。

线程模型：sqlite3 的连接默认不能跨线程用，而 FastAPI 跑在事件循环里，同步 IO 会阻塞整个 loop。
所以这里的约定是——**所有 DB 调用都通过 `asyncio.to_thread` 放到线程池**，每次调用开一条短连接。
连接不复用听起来浪费，但 SQLite 打开一个本地文件的成本是几十微秒，换来的是完全没有跨线程共享状态的问题。
"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    key_id          TEXT PRIMARY KEY,             -- 可展示的短 id，如 sk-a1b2c3d4，日志和账单里用它
    key_hash        TEXT NOT NULL UNIQUE,         -- sha256(明文)，库里永不存明文
    label           TEXT NOT NULL DEFAULT '',     -- 备注：这是给谁用的
    owner           TEXT NOT NULL DEFAULT 'anonymous',
    quota_requests  INTEGER,                      -- 每天请求数上限，NULL = 不限
    quota_tokens    INTEGER,                      -- 每天 token 上限，NULL = 不限
    rate_per_minute REAL    NOT NULL DEFAULT 60,
    max_concurrency INTEGER NOT NULL DEFAULT 4,
    allowed_models  TEXT    NOT NULL DEFAULT '',  -- 逗号分隔；空 = 整个模型目录都可用
    status          TEXT    NOT NULL DEFAULT 'active',  -- active / revoked
    created_at      TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS usage_records (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    day               TEXT    NOT NULL,           -- YYYY-MM-DD，配额按天汇总，专门冗余出来建索引
    ts                TEXT    NOT NULL,           -- ISO8601，精确到毫秒
    request_id        TEXT    NOT NULL DEFAULT '-',
    key_id            TEXT    NOT NULL,
    owner             TEXT    NOT NULL DEFAULT 'anonymous',
    route             TEXT    NOT NULL DEFAULT '',
    model             TEXT    NOT NULL DEFAULT '',
    stream            INTEGER NOT NULL DEFAULT 0,
    status            TEXT    NOT NULL DEFAULT 'reserved',  -- reserved / ok / error / rejected
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens      INTEGER NOT NULL DEFAULT 0,
    tokens_estimated  INTEGER NOT NULL DEFAULT 0,           -- 上游没给 usage，是本地估的
    cost              REAL    NOT NULL DEFAULT 0,
    currency          TEXT    NOT NULL DEFAULT 'CNY',
    latency_ms        REAL,
    first_token_ms    REAL,
    error             TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_usage_key_day ON usage_records (key_id, day);
CREATE INDEX IF NOT EXISTS idx_usage_day     ON usage_records (day);

CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


@contextmanager
def connect(db_file: Path) -> Iterator[sqlite3.Connection]:
    """开一条短连接。调用方负责用 asyncio.to_thread 把它放到线程里跑。"""
    conn = sqlite3.connect(db_file, timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        # WAL：读写不互相阻塞，一个请求在写用量时另一个还能查配额
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=10000")  # 撞上写锁时等 10 秒而不是立刻抛 database is locked
        yield conn
    finally:
        conn.close()


def init_db(db_file: Path) -> None:
    """建表。幂等，启动时调一次。"""
    db_file.parent.mkdir(parents=True, exist_ok=True)
    with connect(db_file) as conn:
        conn.executescript(_SCHEMA)
        conn.execute(
            "INSERT INTO schema_meta (key, value) VALUES ('version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(SCHEMA_VERSION),),
        )
