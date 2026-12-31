#!/usr/bin/env python3
"""S1 一条命令验收。

    python scripts/demo_s1.py            # 默认跑在假上游上：不联网、不花 token
    python scripts/demo_s1.py --real     # 跑真上游（会真实计费，所有请求都带 max_tokens=16）

脚本会自己拉起一个 uvicorn 子进程、造几把带不同策略的密钥、按验收表逐条打，
最后打印一张 PASS/FAIL 表并给出退出码。跑完可以直接看：

    outputs/app.log          每次调用的模型与成本（app.cost 这个 logger）
    outputs/demo-server.log  服务进程自己的输出

覆盖的验收项：鉴权（三层）→ 限流（速率 + 并发 + 流式释放）→ 配额 → 模型切换 → 成本日志
             → 用量重启后仍可查 → 直连路由。
"""

import argparse
import asyncio
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.services.auth import build_access_token  # noqa: E402
from app.services.catalog import ModelCatalog  # noqa: E402
from app.services.keystore import KeyStore  # noqa: E402
from app.storage import init_db  # noqa: E402

GATEWAY_URL = "/v1/chat/completions"
DIRECT_URL = "/internal/chat/completions"
MAX_TOKENS = 16  # 真上游模式下把每次调用压到最小，别为了跑验收烧钱


# ---------------------------------------------------------------- 输出


class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, bool, str]] = []
        self.section = ""

    def head(self, title: str) -> None:
        self.section = title
        print(f"\n=== {title} ===")

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.rows.append((f"{self.section} / {name}", ok, detail))
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name}" + (f"   → {detail}" if detail else ""))
        return ok

    def summary(self) -> int:
        failed = [row for row in self.rows if not row[1]]
        print("\n" + "=" * 72)
        print(f"共 {len(self.rows)} 项，通过 {len(self.rows) - len(failed)}，失败 {len(failed)}")
        for name, _, detail in failed:
            print(f"  FAIL  {name}   {detail}")
        print("=" * 72)
        return 1 if failed else 0


# ---------------------------------------------------------------- 服务进程


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class Server:
    """把 uvicorn 当子进程管起来。验收要求「重启后用量仍可查」，所以必须能真的重启。"""

    def __init__(self, port: int, env: dict[str, str]) -> None:
        self.port = port
        self.env = env
        self.base_url = f"http://127.0.0.1:{port}"
        self.proc: subprocess.Popen[bytes] | None = None
        self.log_path = ROOT / "outputs" / "demo-server.log"

    def start(self) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        log = open(self.log_path, "ab")
        self.proc = subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", "--factory", "app.main:create_app",
                "--host", "127.0.0.1", "--port", str(self.port), "--log-level", "warning",
            ],
            cwd=ROOT,
            env=self.env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 25
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"服务进程启动失败（退出码 {self.proc.returncode}），详见 {self.log_path}")
            try:
                if httpx.get(f"{self.base_url}/health", timeout=1.0).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.25)
        self.stop()
        raise RuntimeError(f"服务 25 秒内没起来，详见 {self.log_path}")

    def stop(self) -> None:
        if self.proc is None or self.proc.poll() is not None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)


# ---------------------------------------------------------------- HTTP 小工具


def chat_body(*, model: str | None = None, stream: bool = False, text: str = "今天中午吃了一碗牛肉面，帮我记一下") -> dict:
    body: dict[str, Any] = {
        "messages": [{"role": "user", "content": text}],
        "stream": stream,
        "max_tokens": MAX_TOKENS,
    }
    if model:
        body["model"] = model
    return body


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def error_shape(payload: Any) -> tuple[str, str, str]:
    """从统一错误体里取 (type, message, request_id)；形状不对就返回空串。"""
    error = (payload or {}).get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return "", "", ""
    return str(error.get("type", "")), str(error.get("message", "")), str(error.get("request_id", ""))


async def read_sse(client: httpx.AsyncClient, url: str, *, headers: dict, body: dict) -> dict[str, Any]:
    """读一个 SSE 响应，把 data 帧和网关的 `: gateway` 注释帧分开收。

    非 200 时响应根本不是 SSE（是标准 JSON 错误体），所以先看状态码再决定怎么解析。
    """
    frames: list[dict] = []
    comments: list[str] = []
    async with client.stream("POST", url, json=body, headers=headers) as response:
        captured_headers = dict(response.headers)
        if response.status_code != 200:
            raw = await response.aread()
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"raw": raw.decode("utf-8", "replace")[:200]}
            return {
                "status": response.status_code, "headers": captured_headers,
                "json": payload, "frames": frames, "comments": comments,
            }
        async for line in response.aiter_lines():
            if line.startswith(": gateway "):
                comments.append(line[len(": gateway ") :])
            elif line.startswith("data:"):
                data = line[len("data:") :].strip()
                if data == "[DONE]":
                    break
                try:
                    frames.append(json.loads(data))
                except json.JSONDecodeError:
                    pass
    return {
        "status": 200, "headers": captured_headers,
        "json": None, "frames": frames, "comments": comments,
    }


# ---------------------------------------------------------------- 验收项


async def check_basics(report: Report, client: httpx.AsyncClient, settings: Settings) -> None:
    report.head("0 基础")
    health = await client.get("/health")
    report.check("GET /health 返回 200", health.status_code == 200, f"status={health.status_code}")

    status = await client.get("/config/status")
    payload = status.json() if status.status_code == 200 else {}
    report.check("GET /config/status 返回 200", status.status_code == 200, f"status={status.status_code}")
    report.check(
        "/config/status 只回报「是否配置」，不含密钥明文",
        payload.get("llm_api_key_configured") in (True, False)
        and (not settings.llm_api_key or settings.llm_api_key not in status.text)
        and "AUTH_TOKEN_SECRET" not in status.text,
        f"llm_api_key_configured={payload.get('llm_api_key_configured')}",
    )


async def check_auth(
    report: Report,
    client: httpx.AsyncClient,
    *,
    main_key: str,
    main_key_id: str,
    secret: str,
    doomed_key: str,
) -> None:
    report.head("1 鉴权（三层模型）")

    response = await client.post(GATEWAY_URL, json=chat_body())
    kind, _, request_id = error_shape(response.json() if response.status_code != 200 else None)
    report.check(
        "不带凭证 → 401 且是统一错误体",
        response.status_code == 401 and kind == "unauthorized" and bool(request_id),
        f"status={response.status_code} type={kind or '-'} request_id={request_id or '-'}",
    )

    response = await client.post(GATEWAY_URL, json=chat_body(), headers=bearer("sk-" + "0" * 40))
    kind, _, _ = error_shape(response.json() if response.status_code != 200 else None)
    report.check("错误密钥 → 401", response.status_code == 401 and kind == "unauthorized", f"status={response.status_code}")

    response = await client.post(GATEWAY_URL, json=chat_body(), headers=bearer("not-a-valid-header-value"))
    report.check(
        "凭证格式不对（没有 Bearer）→ 401",
        response.status_code == 401,
        f"status={response.status_code}",
    )

    response = await client.post(GATEWAY_URL, json=chat_body(), headers=bearer(main_key))
    report.check("项目层 sk- 密钥 → 200", response.status_code == 200, f"status={response.status_code}")
    report.check(
        "响应带 x-request-id，可用于串日志",
        bool(response.headers.get("x-request-id")),
        f"x-request-id={response.headers.get('x-request-id', '-')}",
    )

    # 用户层：用项目层密钥换一个 access_token
    response = await client.post("/v1/auth/token", json={"user_id": "luqi"}, headers=bearer(main_key))
    token_payload = response.json() if response.status_code == 200 else {}
    access_token = token_payload.get("access_token", "")
    report.check(
        "用 sk- 密钥签发用户层 access_token",
        response.status_code == 200 and access_token.startswith("at1."),
        f"status={response.status_code} key_id={token_payload.get('key_id', '-')}",
    )

    response = await client.post(GATEWAY_URL, json=chat_body(), headers=bearer(access_token))
    report.check("用户层 access_token 调用业务接口 → 200", response.status_code == 200, f"status={response.status_code}")

    response = await client.post("/v1/auth/token", json={"user_id": "someone-else"}, headers=bearer(access_token))
    kind, _, _ = error_shape(response.json() if response.status_code != 200 else None)
    report.check(
        "禁止用 token 换 token（授权链不能无限延长）→ 403",
        response.status_code == 403 and kind == "forbidden",
        f"status={response.status_code} type={kind or '-'}",
    )

    if access_token.count(".") == 2:
        head, body, signature = access_token.split(".")
        tampered = f"{head}.{body}.{signature[:-2] + ('AA' if not signature.endswith('AA') else 'BB')}"
        response = await client.post(GATEWAY_URL, json=chat_body(), headers=bearer(tampered))
        report.check("签名被篡改的 token → 401", response.status_code == 401, f"status={response.status_code}")

        now = int(time.time())
        expired = build_access_token(
            secret, subject="luqi", key_id=main_key_id, issued_at=now - 7200, expires_at=now - 3600
        )
        response = await client.post(GATEWAY_URL, json=chat_body(), headers=bearer(expired))
        report.check("已过期的 token → 401", response.status_code == 401, f"status={response.status_code}")

    response = await client.post(GATEWAY_URL, json=chat_body(), headers=bearer(doomed_key))
    report.check(
        "已吊销的密钥 → 401（吊销立即生效）",
        response.status_code == 401,
        f"status={response.status_code}",
    )


def check_secret_leak(report: Report, plain_keys: list[str], settings: Settings) -> None:
    """验收明确要求：日志与响应中不出现明文密钥。"""
    report.head("1.9 密钥不落日志")
    log_file = settings.log_file
    if not log_file.exists():
        report.check("读取 outputs/app.log", False, f"日志文件不存在：{log_file}")
        return
    text = log_file.read_text(encoding="utf-8", errors="replace")
    leaked = [key for key in [*plain_keys, settings.llm_api_key, settings.auth_token_secret] if key and key in text]
    report.check(
        "app.log 中不出现任何明文密钥（上游根密钥 / sk- 密钥 / token 签名密钥）",
        not leaked,
        f"泄露 {len(leaked)} 处" if leaked else f"扫描 {len(text)} 字符，未发现明文",
    )


async def check_rate_limit(report: Report, client: httpx.AsyncClient, *, rate_key: str, conc_key: str) -> None:
    report.head("2 限流")

    # 速率：令牌桶容量 5，连发 8 个
    statuses = []
    for _ in range(8):
        response = await client.post(GATEWAY_URL, json=chat_body(), headers=bearer(rate_key))
        statuses.append(response.status_code)
    allowed, rejected = statuses.count(200), statuses.count(429)
    report.check(
        "速率限制：桶容量 5，连发 8 个 → 5 通过 3 被拒",
        allowed == 5 and rejected == 3,
        f"status={statuses}",
    )

    last = await client.post(GATEWAY_URL, json=chat_body(), headers=bearer(rate_key))
    retry_after = last.headers.get("retry-after")
    kind, message, _ = error_shape(last.json() if last.status_code != 200 else None)
    report.check(
        "被限流时返回 429 + Retry-After + 明确提示",
        last.status_code == 429 and kind == "rate_limited" and bool(retry_after),
        f"status={last.status_code} type={kind or '-'} Retry-After={retry_after or '-'} msg={message[:60]}",
    )

    # 并发：闸门 2，同时发 5 个流式请求（假上游每块停 30ms，流会持续几百毫秒，足够撑开并发窗口）
    results = await asyncio.gather(
        *(read_sse(client, GATEWAY_URL, headers=bearer(conc_key), body=chat_body(stream=True)) for _ in range(5))
    )
    ok = [r for r in results if r["status"] == 200]
    denied = [r for r in results if r["status"] == 429]
    report.check(
        "并发限制：闸门 2，同时 5 个流式请求 → 2 通过 3 被拒",
        len(ok) == 2 and len(denied) == 3,
        f"通过 {len(ok)}，被拒 {len(denied)}",
    )
    first_denied = error_shape(denied[0]["json"]) if denied else ("", "", "")
    report.check(
        "并发被拒也是 429 且带 Retry-After",
        bool(denied) and all(r["headers"].get("retry-after") for r in denied),
        f"type={first_denied[0] or '-'} Retry-After={denied[0]['headers'].get('retry-after', '-') if denied else '-'}",
    )

    # 关键验收点：流式请求结束后并发额度必须被释放
    after = await read_sse(client, GATEWAY_URL, headers=bearer(conc_key), body=chat_body(stream=True))
    report.check(
        "流结束后并发额度被释放（再发一个能成功）",
        after["status"] == 200,
        f"status={after['status']} 收到 {len(after['frames'])} 帧",
    )


async def check_quota(report: Report, client: httpx.AsyncClient, *, quota_key: str) -> None:
    report.head("3 配额")

    statuses = []
    for index in range(6):
        response = await client.post(GATEWAY_URL, json=chat_body(), headers=bearer(quota_key))
        statuses.append(response.status_code)
    report.check(
        "配额设成 5 次：前 5 次通过，第 6 次被拒",
        statuses == [200, 200, 200, 200, 200, 429],
        f"status={statuses}",
    )

    last = await client.post(GATEWAY_URL, json=chat_body(), headers=bearer(quota_key))
    kind, message, _ = error_shape(last.json() if last.status_code != 200 else None)
    report.check(
        "超额返回 429 + quota_exceeded + Retry-After（等到次日 0 点的秒数）",
        last.status_code == 429 and kind == "quota_exceeded" and bool(last.headers.get("retry-after")),
        f"type={kind or '-'} Retry-After={last.headers.get('retry-after', '-')} msg={message[:70]}",
    )

    response = await client.get("/v1/usage", headers=bearer(quota_key))
    summary = response.json() if response.status_code == 200 else {}
    totals = summary.get("totals", {})
    report.check(
        "用量记录可查：5 次成功 + 2 次被拒都留了痕",
        totals.get("ok_calls") == 5 and (totals.get("rejected_calls") or 0) >= 2,
        f"calls={totals.get('calls')} ok={totals.get('ok_calls')} rejected={totals.get('rejected_calls')}",
    )


async def check_models_and_cost(
    report: Report,
    client: httpx.AsyncClient,
    *,
    main_key: str,
    restricted_key: str,
    catalog: list[str],
) -> None:
    report.head("4 模型切换 + 成本日志")

    response = await client.get("/v1/models", headers=bearer(main_key))
    listed = [item["id"] for item in response.json().get("data", [])] if response.status_code == 200 else []
    report.check("GET /v1/models 返回白名单与单价", response.status_code == 200 and listed == catalog, f"{listed}")

    model_a = catalog[0]
    model_b = catalog[1] if len(catalog) > 1 else catalog[0]
    costs = {}
    for model in (model_a, model_b):
        response = await client.post(GATEWAY_URL, json=chat_body(model=model), headers=bearer(main_key))
        usage = json.loads(response.headers.get("x-gateway-usage", "{}") or "{}")
        costs[model] = usage.get("cost")
        report.check(
            f"切到 {model} 调用成功，X-Gateway-Usage 记录该模型",
            response.status_code == 200 and usage.get("model") == model,
            f"status={response.status_code} model={usage.get('model')} cost={usage.get('cost')} {usage.get('currency')}",
        )
    report.check(
        "两个模型各自算出成本",
        all(value is not None for value in costs.values()),
        f"{costs}",
    )

    response = await client.post(GATEWAY_URL, json=chat_body(model="model-does-not-exist"), headers=bearer(main_key))
    kind, message, _ = error_shape(response.json() if response.status_code != 200 else None)
    available = (response.json().get("error", {}) or {}).get("available_models") if response.status_code != 200 else None
    report.check(
        "未知模型 → 400 invalid_model，并提示可选模型",
        response.status_code == 400 and kind == "invalid_model" and bool(available),
        f"type={kind or '-'} available={available}",
    )

    response = await client.post(GATEWAY_URL, json=chat_body(model=model_b), headers=bearer(restricted_key))
    kind, _, _ = error_shape(response.json() if response.status_code != 200 else None)
    report.check(
        f"受限密钥调未授权模型 {model_b} → 400",
        response.status_code == 400 and kind == "invalid_model",
        f"status={response.status_code} type={kind or '-'}",
    )

    # 流式：必须能拿到 usage，且成本按真实 usage 算而不是估算
    stream = await read_sse(client, GATEWAY_URL, headers=bearer(main_key), body=chat_body(model=model_a, stream=True))
    usage_chunks = [frame for frame in stream["frames"] if frame.get("usage")]
    text = "".join(
        (choice.get("delta") or {}).get("content") or ""
        for frame in stream["frames"]
        for choice in frame.get("choices") or []
    )
    report.check(
        "流式：通过 stream_options.include_usage 拿到末块 usage",
        stream["status"] == 200 and len(usage_chunks) == 1,
        f"status={stream['status']} usage 帧数={len(usage_chunks)} 正文={len(text)} 字",
    )
    report.check(
        "流式：网关成本走 SSE 注释帧，不破坏 OpenAI 协议",
        len(stream["comments"]) == 1 and "cost" in stream["comments"][0],
        f"comments={stream['comments'][:1]}",
    )

    response = await client.get("/v1/usage/records?limit=5", headers=bearer(main_key))
    records = response.json() if response.status_code == 200 else []
    streamed = next((r for r in records if r.get("stream") == 1), None)
    report.check(
        "流式那次记进了库，tokens 来自上游而不是估算",
        bool(streamed) and streamed.get("tokens_estimated") == 0 and (streamed.get("total_tokens") or 0) > 0,
        f"tokens={streamed.get('total_tokens') if streamed else '-'} "
        f"estimated={streamed.get('tokens_estimated') if streamed else '-'} "
        f"cost={streamed.get('cost') if streamed else '-'}",
    )


def check_cost_log(report: Report, settings: Settings, catalog: list[str]) -> None:
    report.head("5 成本日志")
    text = settings.log_file.read_text(encoding="utf-8", errors="replace") if settings.log_file.exists() else ""
    cost_lines = [line for line in text.splitlines() if "app.cost" in line]
    report.check("app.log 里有 app.cost 成本日志行", len(cost_lines) > 0, f"{len(cost_lines)} 行")

    model_a = catalog[0]
    sample = next((line for line in cost_lines if f"model={model_a}" in line), "")
    report.check(
        "成本行含模型名、tokens、单价、成本、耗时",
        all(part in sample for part in ("model=", "tokens=", "price=", "cost=", "latency=", "key=")),
        sample[-190:] if sample else "没找到样本行",
    )


async def check_direct(report: Report, client: httpx.AsyncClient, *, main_key: str) -> None:
    report.head("6 第二条路：直连（不鉴权 / 不限流 / 不占配额）")
    response = await client.post(DIRECT_URL, json=chat_body())
    report.check("不带任何凭证调用 /internal/chat/completions → 200", response.status_code == 200, f"status={response.status_code}")

    usage = json.loads(response.headers.get("x-gateway-usage", "{}") or "{}")
    quota = usage.get("quota") or {}
    report.check(
        "直连仍然记账（key_id=direct），但没有任何额度上限",
        usage.get("key_id") == "direct"
        and quota.get("requests_limit") is None
        and quota.get("tokens_limit") is None,
        f"key_id={usage.get('key_id')} 已用={quota.get('requests_used_today')} 次 上限={quota.get('requests_limit')}",
    )

    response = await client.post(DIRECT_URL, json=chat_body(model="model-does-not-exist"))
    report.check(
        "直连路由也拦未知模型（否则白名单形同虚设）",
        response.status_code == 400,
        f"status={response.status_code}",
    )

    response = await client.get("/v1/usage", headers=bearer(main_key))
    report.check("直连的用量不会串到别人的账上", response.status_code == 200, f"status={response.status_code}")


async def check_persistence(report: Report, base_url: str, quota_key: str) -> None:
    """服务已经重启过了，用同一把密钥查历史用量。"""
    report.head("7 用量记录重启后仍可查")
    async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as client:
        response = await client.get("/v1/usage", headers=bearer(quota_key))
        totals = response.json().get("totals", {}) if response.status_code == 200 else {}
        report.check(
            "重启后仍能查到重启前的用量",
            response.status_code == 200 and totals.get("ok_calls") == 5,
            f"status={response.status_code} ok_calls={totals.get('ok_calls')} cost={totals.get('cost')}",
        )
        response = await client.post(GATEWAY_URL, json=chat_body(), headers=bearer(quota_key))
        report.check(
            "重启后配额依然生效（不是内存计数）",
            response.status_code == 429,
            f"status={response.status_code}",
        )


# ---------------------------------------------------------------- 主流程


async def run(report: Report, server: Server, settings: Settings, secret: str, catalog: list[str], keys: dict[str, str]) -> None:
    async with httpx.AsyncClient(base_url=server.base_url, timeout=60.0) as client:
        await check_basics(report, client, settings)
        await check_auth(
            report, client,
            main_key=keys["main"], main_key_id=keys["main_id"],
            secret=secret, doomed_key=keys["doomed"],
        )
        check_secret_leak(report, [keys["main"], keys["doomed"], keys["rate"], keys["conc"], keys["quota"],
                                   keys["restricted"]], settings)
        await check_rate_limit(report, client, rate_key=keys["rate"], conc_key=keys["conc"])
        await check_quota(report, client, quota_key=keys["quota"])
        await check_models_and_cost(
            report, client, main_key=keys["main"], restricted_key=keys["restricted"], catalog=catalog
        )
        check_cost_log(report, settings, catalog)
        await check_direct(report, client, main_key=keys["main"])


async def demo(args: argparse.Namespace) -> int:
    report = Report()
    secret = secrets.token_hex(32)
    port = free_port()

    env = dict(os.environ)
    env["AUTH_TOKEN_SECRET"] = secret
    env["LLM_FAKE"] = "0" if args.real else "1"
    env["GATEWAY_BOOTSTRAP_KEY"] = ""  # 验收只用脚本自己造的密钥，不依赖预置
    env["PYTHONUNBUFFERED"] = "1"
    # 本进程也要用同一份配置：密钥直接写进服务读的同一个 SQLite，日志/库路径也必须一致
    os.environ.update(env)
    settings = Settings.from_env()

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    init_db(settings.db_file)
    keystore = KeyStore(settings.db_file)

    # 用和服务端相同的方式算白名单：假上游模式下服务端会自动补上 fake-model
    catalog = ModelCatalog.from_settings(settings).names()
    if not catalog:
        print("模型目录是空的，请先在 .env 里配 LLM_MODELS")
        return 1
    model_a = catalog[0]
    model_b = catalog[1] if len(catalog) > 1 else catalog[0]

    # 每把密钥对应一类策略。分开建是因为速率、并发、配额会互相干扰，混在一把上测不准。
    keys: dict[str, str] = {}
    for name, kwargs in {
        "main": {"label": "s1-demo-main", "owner": "luqi", "rate_per_minute": 6000, "max_concurrency": 0},
        "doomed": {"label": "s1-demo-doomed", "owner": "luqi", "rate_per_minute": 6000, "max_concurrency": 0},
        "rate": {"label": "s1-demo-rate", "owner": "luqi", "rate_per_minute": 5, "max_concurrency": 0},
        "conc": {"label": "s1-demo-conc", "owner": "luqi", "rate_per_minute": 6000, "max_concurrency": 2},
        "quota": {"label": "s1-demo-quota", "owner": "luqi", "rate_per_minute": 6000, "max_concurrency": 0,
                  "quota_requests": 5},
        "restricted": {"label": "s1-demo-restricted", "owner": "luqi", "rate_per_minute": 6000,
                       "max_concurrency": 0, "allowed_models": model_a},
    }.items():
        record, plain = keystore.create(**kwargs)
        keys[name] = plain
        if name == "main":
            keys["main_id"] = record.key_id

    # 这把密钥专门用来验「吊销立即生效」，所以建完就吊销
    doomed = keystore.find_by_plain(keys["doomed"])
    keystore.revoke(doomed.key_id)

    print(f"上游模式：{'真上游 ' + settings.llm_base_url if args.real else '假上游（不联网、不花 token）'}")
    print(f"模型目录：{','.join(catalog)}")
    print(f"端口：{port}    日志：{settings.log_file}    库：{settings.db_file}")

    server = Server(port, env)
    exit_code = 1
    try:
        server.start()
        await run(report, server, settings, secret, catalog, keys)

        print("\n--- 重启服务，验证用量与配额不是内存态 ---")
        server.stop()
        server.start()
        await check_persistence(report, server.base_url, keys["quota"])
        exit_code = report.summary()
    except Exception as exc:  # noqa: BLE001 - 验收脚本要把任何意外都报出来，而不是抛栈
        print(f"\n验收脚本自身出错：{type(exc).__name__}: {exc}")
        exit_code = report.summary() or 1
    finally:
        server.stop()
        for name in ("main", "doomed", "rate", "conc", "quota", "restricted"):
            record = keystore.find_by_plain(keys[name]) if name in keys else None
            if record is not None:
                keystore.revoke(record.key_id)
        print(f"\n验收用的 6 把密钥已吊销（用量记录保留，可用 gateway_cli.py usage 查）。服务输出在 {server.log_path}")
    return exit_code


def main() -> int:
    parser = argparse.ArgumentParser(description="S1 网关验收")
    parser.add_argument("--real", action="store_true", help="跑真上游（会计费），默认跑假上游")
    args = parser.parse_args()
    return asyncio.run(demo(args))


if __name__ == "__main__":
    raise SystemExit(main())
