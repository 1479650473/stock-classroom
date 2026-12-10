#!/usr/bin/env python
"""Q0 端到端验收：quant-company 运行时 → 触发 → 评估 → 工单 → 暂停/恢复。

用法：
    C:\\Python314\\python.exe scripts/quant_company_q0_e2e.py --port 3082

只依赖标准库。它通过运行时的管理 API（/orchestrator/api/*，需 x-orchestrator-request 头）
驱动和检查，不直接碰 SQLite（真相源只允许一个写入者）。

退出码：0 全通过；1 有检查失败；2 运行时不可达。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

# Asia/Shanghai 无夏令时，用固定偏移（Windows 上 zoneinfo 可能要额外 tzdata）。
SHANGHAI = timezone(timedelta(hours=8))


def SHANGHAI_NOW() -> datetime:
    return datetime.now(tz=SHANGHAI)

HEADER = {"x-orchestrator-request": "1", "content-type": "application/json"}

RULE = {
    "id": "market-session-review",
    "name": "行情时段复核",
    "enabled": True,
    "instruction": (
        "盘中或收盘时段产生的行情时钟事件。接受它并在 scope 写 market-session，"
        "理由里说明这是当日哪个时段、按公司规则需要复核什么；"
        "不需要改代码、不需要 PR。"
    ),
}


class ApiError(RuntimeError):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body[:400]}")
        self.status = status
        self.body = body


class Client:
    def __init__(self, host: str, port: int, timeout: float = 10.0) -> None:
        self.base = f"http://{host}:{port}/orchestrator/api"
        self.timeout = timeout

    def request(self, method: str, path: str, body: object | None = None) -> object:
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method)
        for key, value in HEADER.items():
            req.add_header(key, value)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:  # noqa: PERF203 - small script
            raise ApiError(error.code, error.read().decode("utf-8", "replace")) from error

    def get(self, path: str) -> object:
        return self.request("GET", path)

    def put(self, path: str, body: object) -> object:
        return self.request("PUT", path, body)

    def post(self, path: str, body: object) -> object:
        return self.request("POST", path, body)


class Checks:
    def __init__(self) -> None:
        self.results: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.results.append((name, ok, detail))
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
        return ok

    def report(self) -> int:
        failed = [name for name, ok, _ in self.results if not ok]
        print()
        print(f"== {len(self.results) - len(failed)}/{len(self.results)} 通过 ==")
        if failed:
            print("失败项：", ", ".join(failed))
            return 1
        return 0


def wait_until(poll, timeout: float, interval: float = 2.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = poll()
        if last:
            return last
        time.sleep(interval)
    return last


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3082)
    parser.add_argument("--timeout", type=float, default=300.0, help="等待触发/评估/工单的总秒数")
    parser.add_argument("--lead-minutes", type=int, default=2, help="把行情时钟时段设在当前时间后几分钟")
    parser.add_argument("--skip-policy", action="store_true", help="不改 eval mode / policy / 行情时钟（只观察）")
    args = parser.parse_args(argv)

    client = Client(args.host, args.port)
    checks = Checks()
    try:
        state = client.get("/state")
    except (ApiError, OSError) as error:
        print(f"运行时不可达：{error}", file=sys.stderr)
        return 2

    setup = state.get("setup") or {}
    health = (state.get("health") or {}).get("runtime") or {}
    checks.check("setup 无问题", setup.get("problem") is None, json.dumps(setup.get("problem"), ensure_ascii=False)[:200])
    checks.check("运行时 ready", health.get("state") == "ready", f"{health.get('state')} / {health.get('detail')}")
    checks.check("主 Session 存在", bool(state.get("masterId")), str(state.get("masterId")))

    if not args.skip_policy:
        settings = client.get("/settings")
        blocks = settings.get("blocks") or {}
        eval_block = blocks.get("eval") or {}
        policy_block = blocks.get("policy") or {}
        if (eval_block.get("value") or {}).get("mode") != "auto":
            revision = eval_block.get("revision", 0)
            client.put("/settings/eval", {"value": {**(eval_block.get("value") or {}), "mode": "auto"}, "revision": revision})
            checks.check("eval.mode 设为 auto", True, f"revision={revision}")
        else:
            checks.check("eval.mode 已为 auto", True)

        # 行情时钟：把第一个时段设到 2 分钟后，轮询 15s，保证本次验收能看到 Trigger。
        instant = SHANGHAI_NOW()
        due = (instant + timedelta(minutes=args.lead_minutes)).strftime("%H:%M")
        clock = next((item for item in settings.get("sources") or [] if item.get("id") == "market-clock"), None)
        if clock:
            client.put("/settings/source:market-clock", {"value": {"enabled": True, "config": {
                "timezone": "Asia/Shanghai", "phases": [{"phase": "pre_open", "at": due}],
                "pollSeconds": 15, "failuresBeforeError": 3}}, "revision": clock.get("revision", 0)})
            checks.check("行情时钟已配置时段", bool(due), f"pre_open @ {due} Asia/Shanghai (poll 15s)")

        # 机器事件要成为推断候选：接收表的 unlistedUnaddressed 必须是 inferred（默认 ignore）。
        sources = (policy_block.get("value") or {}).get("sources") or {}
        sources["market-clock"] = {"allowed": [], "admission": {"clock": {"unlistedUnaddressed": "inferred"}}}
        rules = (policy_block.get("value") or {}).get("rules") or []
        if not any(rule.get("id") == RULE["id"] for rule in rules):
            rules = [*rules, RULE]
        revision = policy_block.get("revision", 0)
        client.put("/settings/policy", {"value": {"rules": rules, "sources": sources}, "revision": revision})
        checks.check("policy 规则 + 接受表", True, f"revision={revision}")

    print("\n-- 等待行情时钟产生 Trigger（最长 %.0fs）--" % args.timeout)

    def _trigger_seen():
        overview = client.get("/overview")
        flow = overview.get("flow") or {}
        return flow if (flow.get("triggers") or 0) > 0 else None

    try:
        flow = wait_until(_trigger_seen, args.timeout)
    except ApiError as error:
        flow = None
        print(f"轮询 overview 失败：{error}")
    checks.check("Trigger 进入系统", bool(flow), json.dumps(flow or {}, ensure_ascii=False))

    def _decision(items):
        decisions = client.get("/decisions?limit=50").get("items") or []
        return [d for d in decisions if d.get("kind") in {"accept", "ignore", "would_accept", "unavailable"}] or None

    decision = wait_until(lambda: _decision(None), args.timeout) if flow else None
    checks.check("产生 Decision", bool(decision), json.dumps(decision[:2] if decision else [], ensure_ascii=False)[:300])

    def _ticket():
        items = client.get("/tickets").get("items") or []
        return items or None

    tickets = wait_until(_ticket, args.timeout) if decision else None
    checks.check("产生 Ticket", bool(tickets), json.dumps(tickets[:1] if tickets else [], ensure_ascii=False)[:300])

    if tickets:
        ticket_id = tickets[0].get("id")
        detail = wait_until(lambda: client.get(f"/tickets/{ticket_id}") if ticket_id else None, 120.0)
        checks.check("工单详情可读", bool(detail), str(detail.get("state") if detail else ""))

    print("\n-- 暂停 / 恢复 --")
    paused = client.post("/executor/pause", {"paused": True})
    checks.check("暂停成功", paused.get("paused") is True, str(paused))
    resumed = client.post("/executor/pause", {"paused": False})
    checks.check("恢复成功", resumed.get("paused") is False, str(resumed))

    return checks.report()


if __name__ == "__main__":
    sys.exit(main())
