"""token 数量估算。

上游正常返回 `usage` 时不用这个；只有两种情况需要它：
1. 上游没给 usage（部分兼容实现、或者流式没开 include_usage）——成本总不能记 0
2. 假上游要造出像样的 usage，好让配额和成本链路能被离线自测

估法：中日韩字符约 1 字 = 1 token，其余字符约 4 字符 = 1 token。
这是各家 tokenizer 在混合中英文上的经验值，误差 ±30%，够做成本量级判断，不够做精确计费——
所以估算出来的记录一律打 `tokens_estimated=1`，汇总时能单独看出来。
"""

import math
import re

# CJK 统一表意文字 + 扩展 A + 兼容表意 + 中日韩标点 + 全角字符
_CJK = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk_chars = len(_CJK.findall(text))
    other_chars = len(text) - cjk_chars
    return cjk_chars + math.ceil(other_chars / 4)


def estimate_message_tokens(messages: list[dict]) -> int:
    """估一段 messages 的 prompt token。每条消息另加 4 个 token 的角色/分隔符开销。"""
    total = 0
    for message in messages:
        total += 4
        for value in message.values():
            if isinstance(value, str):
                total += estimate_tokens(value)
    return total
