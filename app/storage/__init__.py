"""存储层：只管连接与表结构，业务语义在 app/services 里。"""

from .db import connect, init_db

__all__ = ["connect", "init_db"]
