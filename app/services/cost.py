"""成本日志。

用量记录进 SQLite 是为了「可查询、可汇总、重启不丢」；成本日志进 app.log 是为了「一眼能扫」。
两者内容重叠但用途不同，所以都留：排查一次具体调用看日志，做月度成本统计查库。

单独开一个 `app.cost` logger 而不是混在业务日志里，是为了将来能给它挂独立的 handler
（比如单独写一个 cost.log，或者直接推到监控系统），不影响其它日志。
"""

import logging
from dataclasses import dataclass

cost_logger = logging.getLogger("app.cost")


@dataclass(frozen=True)
class CostEntry:
    """一次调用的完整账单。所有字段都已经在别处算好了，这里只负责格式化输出。"""

    request_id: str
    key_id: str
    owner: str
    route: str
    model: str
    stream: bool
    status: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    prompt_price_per_1m: float
    completion_price_per_1m: float
    cost: float
    currency: str
    latency_ms: float | None = None
    first_token_ms: float | None = None
    estimated: bool = False
    error: str = ""


def log_cost(entry: CostEntry) -> None:
    level = logging.INFO if entry.status == "ok" else logging.WARNING
    cost_logger.log(
        level,
        "model=%s key=%s owner=%s route=%s stream=%d status=%s "
        "tokens=%d/%d/%d price=%.4g/%.4g cost=%.6f %s "
        "latency=%s ms first_token=%s ms estimated=%d%s",
        entry.model,
        entry.key_id,
        entry.owner,
        entry.route,
        int(entry.stream),
        entry.status,
        entry.prompt_tokens,
        entry.completion_tokens,
        entry.total_tokens,
        entry.prompt_price_per_1m,
        entry.completion_price_per_1m,
        entry.cost,
        entry.currency,
        f"{entry.latency_ms:.0f}" if entry.latency_ms is not None else "-",
        f"{entry.first_token_ms:.0f}" if entry.first_token_ms is not None else "-",
        int(entry.estimated),
        f" error={entry.error}" if entry.error else "",
    )
