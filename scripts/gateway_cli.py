#!/usr/bin/env python3
"""网关命令行：管密钥、查用量。

    python scripts/gateway_cli.py keys create --label demo --owner luqi --quota-requests 5
    python scripts/gateway_cli.py keys list
    python scripts/gateway_cli.py keys policy sk-xxxxxxxx --rate 30 --concurrency 2
    python scripts/gateway_cli.py keys revoke sk-xxxxxxxx
    python scripts/gateway_cli.py usage --day 2026-12-30
    python scripts/gateway_cli.py records --limit 10

密钥明文只在 create 时打印一次，库里存的是 SHA-256 哈希，之后再也拿不回来。
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings  # noqa: E402
from app.services.keystore import KeyStore  # noqa: E402
from app.services.usage import UsageStore  # noqa: E402
from app.storage import init_db  # noqa: E402


def _stores() -> tuple[Settings, KeyStore, UsageStore]:
    settings = Settings.from_env()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    init_db(settings.db_file)
    return settings, KeyStore(settings.db_file), UsageStore(settings.db_file)


def _print_table(rows: list[dict], columns: list[tuple[str, str]]) -> None:
    if not rows:
        print("（空）")
        return
    widths = {key: len(title) for key, title in columns}
    rendered = []
    for row in rows:
        cells = {}
        for key, _ in columns:
            text = "-" if row.get(key) is None else str(row.get(key))
            cells[key] = text
            widths[key] = max(widths[key], len(text))
        rendered.append(cells)
    print("  ".join(title.ljust(widths[key]) for key, title in columns))
    print("  ".join("-" * widths[key] for key, _ in columns))
    for cells in rendered:
        print("  ".join(cells[key].ljust(widths[key]) for key, _ in columns))


def cmd_keys_create(args: argparse.Namespace) -> int:
    _, keystore, _ = _stores()
    record, plain = keystore.create(
        label=args.label,
        owner=args.owner,
        quota_requests=args.quota_requests,
        quota_tokens=args.quota_tokens,
        rate_per_minute=args.rate,
        max_concurrency=args.concurrency,
        allowed_models=args.models,
    )
    print(f"key_id      {record.key_id}")
    print(f"owner       {record.owner}")
    print(f"label       {record.label or '-'}")
    print(f"配额        请求/天={record.quota_requests or '不限'}  token/天={record.quota_tokens or '不限'}")
    print(f"限流        {record.rate_per_minute:g} 次/分钟  并发 {record.max_concurrency}")
    print(f"模型        {','.join(sorted(record.allowed_models)) if record.allowed_models else '整个白名单'}")
    print()
    print("明文密钥（只显示这一次，库里只存哈希，丢了只能吊销重发）：")
    print(f"  {plain}")
    return 0


def cmd_keys_list(args: argparse.Namespace) -> int:
    _, keystore, _ = _stores()
    records = keystore.list()
    if args.status:
        records = [r for r in records if r.status == args.status]
    _print_table(
        [
            {
                "key_id": r.key_id,
                "owner": r.owner,
                "label": r.label,
                "status": r.status,
                "quota_req": r.quota_requests if r.quota_requests is not None else "不限",
                "quota_tok": r.quota_tokens if r.quota_tokens is not None else "不限",
                "rate": f"{r.rate_per_minute:g}",
                "conc": r.max_concurrency,
                "models": ",".join(sorted(r.allowed_models)) if r.allowed_models else "全部",
            }
            for r in records
        ],
        [
            ("key_id", "KEY_ID"),
            ("owner", "OWNER"),
            ("label", "LABEL"),
            ("status", "STATUS"),
            ("quota_req", "请求/天"),
            ("quota_tok", "TOKEN/天"),
            ("rate", "次/分"),
            ("conc", "并发"),
            ("models", "模型"),
        ],
    )
    return 0


def cmd_keys_revoke(args: argparse.Namespace) -> int:
    _, keystore, _ = _stores()
    ok = keystore.revoke(args.key_id)
    print(f"{args.key_id} {'已吊销' if ok else '不存在'}")
    return 0 if ok else 1


def cmd_keys_policy(args: argparse.Namespace) -> int:
    _, keystore, _ = _stores()
    ok = keystore.update_policy(
        args.key_id,
        quota_requests=args.quota_requests,
        quota_tokens=args.quota_tokens,
        rate_per_minute=args.rate,
        max_concurrency=args.concurrency,
        allowed_models=args.models,
    )
    if not ok:
        print(f"{args.key_id} 不存在，或没有指定任何要改的字段")
        return 1
    record = keystore.find(args.key_id)
    print(f"已更新 {args.key_id}：请求/天={record.quota_requests or '不限'} "
          f"token/天={record.quota_tokens or '不限'} {record.rate_per_minute:g} 次/分 "
          f"并发 {record.max_concurrency}")
    return 0


def cmd_usage(args: argparse.Namespace) -> int:
    settings, _, usage = _stores()
    summary = usage.summary(key_id=args.key, day=args.day)
    totals = summary["totals"]
    scope = f"key_id={args.key or '全部'}  day={args.day or '全部'}"
    print(f"用量汇总（{scope}）")
    print(
        f"  调用 {totals.get('calls', 0)} 次"
        f"（ok {totals.get('ok_calls') or 0} / error {totals.get('error_calls') or 0}"
        f" / rejected {totals.get('rejected_calls') or 0}）"
    )
    print(
        f"  tokens 输入 {totals.get('prompt_tokens', 0)} 输出 {totals.get('completion_tokens', 0)}"
        f" 合计 {totals.get('total_tokens', 0)}（其中估算 {totals.get('estimated_calls') or 0} 次）"
    )
    print(
        f"  成本 {totals.get('cost', 0):.6f} {settings.cost_currency}"
        f"  平均耗时 {totals.get('avg_latency_ms', 0):.0f} ms"
        f"  平均首 token {totals.get('avg_first_token_ms', 0):.0f} ms"
    )
    print("\n按模型：")
    _print_table(
        summary["by_model"],
        [("model", "MODEL"), ("calls", "次数"), ("total_tokens", "TOKENS"), ("cost", f"成本({settings.cost_currency})")],
    )
    print("\n按日期：")
    _print_table(
        summary["by_day"],
        [("day", "DAY"), ("calls", "次数"), ("total_tokens", "TOKENS"), ("cost", f"成本({settings.cost_currency})")],
    )
    return 0


def cmd_records(args: argparse.Namespace) -> int:
    _, _, usage = _stores()
    rows = usage.recent(args.limit, key_id=args.key)
    for row in rows:
        for column in ("latency_ms", "cost"):
            if isinstance(row.get(column), float):
                row[column] = round(row[column], 6 if column == "cost" else 1)
    _print_table(
        rows,
        [
            ("ts", "时间"),
            ("key_id", "KEY_ID"),
            ("owner", "OWNER"),
            ("route", "路由"),
            ("model", "模型"),
            ("status", "状态"),
            ("prompt_tokens", "输入"),
            ("completion_tokens", "输出"),
            ("cost", "成本"),
            ("latency_ms", "耗时ms"),
        ],
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="网关密钥与用量管理")
    sub = parser.add_subparsers(dest="command", required=True)

    keys = sub.add_parser("keys", help="密钥管理").add_subparsers(dest="action", required=True)

    create = keys.add_parser("create", help="创建一把新密钥")
    create.add_argument("--label", default="")
    create.add_argument("--owner", default="anonymous")
    create.add_argument("--quota-requests", type=int, default=None, help="每天请求数上限，不填=不限")
    create.add_argument("--quota-tokens", type=int, default=None, help="每天 token 上限，不填=不限")
    create.add_argument("--rate", type=float, default=60.0, help="每分钟请求数，0=不限")
    create.add_argument("--concurrency", type=int, default=4, help="最大并发，0=不限")
    create.add_argument("--models", default=None, help="允许调用的模型，逗号分隔，不填=整个白名单")
    create.set_defaults(func=cmd_keys_create)

    list_parser = keys.add_parser("list", help="列出所有密钥")
    list_parser.add_argument("--status", choices=["active", "revoked"], default=None, help="只看某一状态")
    list_parser.set_defaults(func=cmd_keys_list)

    revoke = keys.add_parser("revoke", help="吊销密钥")
    revoke.add_argument("key_id")
    revoke.set_defaults(func=cmd_keys_revoke)

    policy = keys.add_parser("policy", help="改额度（只改传了的字段；配额传 0 表示取消上限）")
    policy.add_argument("key_id")
    policy.add_argument("--quota-requests", type=int, default=None)
    policy.add_argument("--quota-tokens", type=int, default=None)
    policy.add_argument("--rate", type=float, default=None)
    policy.add_argument("--concurrency", type=int, default=None)
    policy.add_argument("--models", default=None)
    policy.set_defaults(func=cmd_keys_policy)

    usage = sub.add_parser("usage", help="按密钥/日期汇总用量")
    usage.add_argument("--key", default=None)
    usage.add_argument("--day", default=None, help="YYYY-MM-DD")
    usage.set_defaults(func=cmd_usage)

    records = sub.add_parser("records", help="最近的调用明细")
    records.add_argument("--limit", type=int, default=20)
    records.add_argument("--key", default=None)
    records.set_defaults(func=cmd_records)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
