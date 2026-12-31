"""请求上下文变量。

单独成一个叶子模块，是因为 `errors.py`、`middlewares/`、`routes/`、`services/` 都要用它，
放在任何一个包里都会制造循环依赖。
"""

from contextvars import ContextVar

# 当前请求的 id；没有请求上下文时（启动日志、离线脚本）是 "-"
request_id_var: ContextVar[str] = ContextVar("request_id", default="-")


def current_request_id() -> str:
    return request_id_var.get()
