#!/usr/bin/env python
"""Q1 端到端验收：章程规则 → 角色/资金簿注入 → 工单角色路由。

前置：运行时已用最新 build 启动（重启用 backend.agent_runtime.cli）。
用法：
    C:\\Python314\\python.exe scripts/quant_company_q1_e2e.py --port 3082

流程：
  1) 确认 setup/ready
  2) PUT settings/eval auto、executor.rolePresets、company(books/departments/ruleRoles)、
     policy(规则+接受表)、source:market-clock(2 分钟后的时段)
  3) 等 Trigger → Decision accept → Ticket
  4) 断言：ticket.mandate.scope 是 {text, role:'researcher', book:'alpha'}；
     ticket.environment 含 DSH_QUANT_ROLE=researcher / DSH_QUANT_BOOK=alpha
退出码：0 通过；1 失败；2 运行时不可达。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

HEADER = {"x-orchestrator-request": "1", "content-type": "application/json"}
SHANGHAI = timezone(timedelta(hours=8))
RULE_ID = "market-session-review"
BOOK_ID = "alpha"
ROLE = "researcher"


def now_shanghai() -> datetime:
    return datetime.now(tz=SHANGHAI)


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
        except urllib.error.HTTPError as error:
            raise ApiError(error.code, error.read().decode("utf-8", "replace")) from error

    def get(self, path: str) -> object:
        return self.request("GET", path)

    def put(self, path: str, body: object) -> object:
        return self.request("PUT", path, body)


class Checks:
    def __init__(self) -> None:
        self.results: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.results.append((name, ok, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
        return ok

    def report(self) -> int:
        failed = [name for name, ok, _ in self.results if not ok]
        print(f"\n== {len(self.results) - len(failed)}/{len(self.results)} 通过 ==")
        if failed:
            print("失败项：", ", ".join(failed))
            return 1
        return 0


def wait_until(poll, timeout: float, interval: float = 3.0):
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
    parser.add_argument("--timeout", type=float, default=420.0)
    parser.add_argument("--lead-minutes", type=int, default=2)
    parser.add_argument("--phase", default="close",
                        help="时段（pre_open/close/weekly/monthly）；同日同 phase 只发一次，重跑要换一个")
    parser.add_argument("--verify-latest", action="store_true",
                        help="不触发新事件，直接验收最近一张工单（快速回归用）")
    parser.add_argument("--state-dir", default=r"D:\小光工作区\quant-company-dev\state",
                        help="运行时 stateDir（只读读取 orchestrator.sqlite 验证结构化 mandate）")
    args = parser.parse_args(argv)

    client = Client(args.host, args.port)
    checks = Checks()
    try:
        state = client.get("/state")
    except (ApiError, OSError) as error:
        print(f"运行时不可达：{error}", file=sys.stderr)
        return 2

    setup = state.get("setup") or {}
    checks.check("setup 无问题", setup.get("problem") is None,
                 json.dumps(setup.get("problem"), ensure_ascii=False)[:160])
    checks.check("运行时 ready", ((state.get("health") or {}).get("runtime") or {}).get("state") == "ready")

    settings = client.get("/settings")
    blocks = settings.get("blocks") or {}
    eval_block, policy_block = blocks.get("eval") or {}, blocks.get("policy") or {}
    executor_block, company_block = blocks.get("executor") or {}, blocks.get("company") or {}
    clock = next((item for item in settings.get("sources") or [] if item.get("id") == "market-clock"), None)

    # 1) eval auto
    if (eval_block.get("value") or {}).get("mode") != "auto":
        client.put("/settings/eval", {"value": {**(eval_block.get("value") or {}), "mode": "auto"},
                                      "revision": eval_block.get("revision", 0)})
    checks.check("eval.mode=auto", True)

    # 2) 角色 preset
    executor = dict(executor_block.get("value") or {})
    executor["rolePresets"] = {**executor.get("rolePresets", {}), ROLE: "quant-researcher"}
    client.put("/settings/executor", {"value": executor, "revision": executor_block.get("revision", 0)})
    checks.check("executor.rolePresets 写入", executor["rolePresets"].get(ROLE) == "quant-researcher")

    # 3) 公司设置：一个 study book + 研究部 + 规则映射
    company = {
        "books": [{"id": BOOK_ID, "name": "Alpha 研究簿", "strategies": [], "capital": 1_000_000,
                   "state": "research",
                   "limits": {"maxDrawdown": 0.2, "maxExposure": 0.95,
                              "maxSingleWeight": 0.1, "maxDailyTurnover": 1}}],
        "departments": [{"id": "research", "name": "研究部", "roles": [ROLE]}],
        "cadence": [],
        "ruleRoles": {RULE_ID: {"role": ROLE, "book": BOOK_ID}},
    }
    client.put("/settings/company", {"value": company, "revision": company_block.get("revision", 0)})
    saved = (client.get("/settings").get("blocks") or {}).get("company") or {}
    saved_rule = ((saved.get("value") or {}).get("ruleRoles") or {}).get(RULE_ID) or {}
    checks.check("company.ruleRoles 回读", saved_rule.get("role") == ROLE and saved_rule.get("book") == BOOK_ID,
                 json.dumps(saved_rule, ensure_ascii=False))

    # 4) policy 规则 + 接受表
    policy = dict(policy_block.get("value") or {})
    rules = [rule for rule in policy.get("rules") or [] if rule.get("id") != RULE_ID]
    rules.append({"id": RULE_ID, "name": "行情时段复核", "enabled": True,
                  "instruction": "盘中或收盘时段产生的行情时钟事件；接受它并说明当日时段与需要复核的内容，不需要改代码或 PR。"})
    sources = dict(policy.get("sources") or {})
    sources["market-clock"] = {"allowed": [], "admission": {"clock": {"unlistedUnaddressed": "inferred"}}}
    client.put("/settings/policy", {"value": {"rules": rules, "sources": sources},
                                    "revision": policy_block.get("revision", 0)})
    checks.check("policy 规则+接受表写入", True)

    # 5) 行情时钟：2 分钟后产生一个时段
    due = (now_shanghai() + timedelta(minutes=args.lead_minutes)).strftime("%H:%M")
    if clock:
        client.put("/settings/source:market-clock", {"value": {"enabled": True, "config": {
            "timezone": "Asia/Shanghai", "phases": [{"phase": args.phase, "at": due}],
            "pollSeconds": 15, "failuresBeforeError": 3}}, "revision": clock.get("revision", 0)})
        checks.check("行情时钟时段配置", True, f"{args.phase} @ {due}")

    print(f"\n-- 等待 Trigger → accept → Ticket（最长 {args.timeout:.0f}s）--")

    def _ticket():
        items = client.get("/tickets?state=open").get("items") or []
        return items[0] if items else None

    ticket = None
    if args.verify_latest:
        items = (client.get("/tickets?state=open").get("items")
                 or client.get("/tickets?state=ended").get("items") or [])
        ticket = items[0] if items else None
    else:
        ticket = wait_until(_ticket, args.timeout)
    checks.check("产生工单", ticket is not None, str((ticket or {}).get("title")))
    if not ticket:
        overview = client.get("/overview")
        print("  诊断 overview.flow =", json.dumps(overview.get("flow"), ensure_ascii=False))
        decisions = client.get("/decisions?limit=10").get("items") or []
        print("  诊断 decisions =", json.dumps(
            [{"kind": d.get("kind"),
              "matched": [r.get("id") for r in (d.get("rules") or []) if r.get("matched")]}
             for d in decisions], ensure_ascii=False)[:600])
        return checks.report()

    detail = client.get(f"/tickets/{ticket['id']}")
    # 面板视图把结构化 scope 投影成文本（scopeText），所以先用 API 文本断言，
    # 再读真相源（运行时 DB，只读）验证结构化 scope。
    view_scope = (detail.get("mandate") or {}).get("scope") if isinstance(detail.get("mandate"), dict) else detail.get("scope")
    checks.check("API 视图 scope 可读（文本投影）", isinstance(view_scope, str), str(view_scope)[:60])

    raw_mandate: dict = {}
    db_path = Path(args.state_dir) / "orchestrator.sqlite"
    if db_path.is_file():
        import sqlite3

        connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = connection.execute("select value from ticket where id = ?", (ticket["id"],)).fetchone()
        finally:
            connection.close()
        raw_mandate = (json.loads(row[0]) if row else {}).get("mandate") or {}
    scope = raw_mandate.get("scope")
    checks.check("Mandate.scope 是结构化对象（DB 真相源）", isinstance(scope, dict),
                 json.dumps(scope, ensure_ascii=False))
    if isinstance(scope, dict):
        checks.check("scope.role 由章程注入", scope.get("role") == ROLE, str(scope.get("role")))
        checks.check("scope.book 由章程注入", scope.get("book") == BOOK_ID, str(scope.get("book")))
        checks.check("scope.text 保留模型原文", bool(scope.get("text")), str(scope.get("text"))[:80])

    # environment 是 [{key,value,description,owner}] 列表。
    environment = detail.get("environment") or []
    by_key = {item.get("key"): item.get("value") for item in environment if isinstance(item, dict)}
    checks.check("DSH_QUANT_ROLE 注入", by_key.get("DSH_QUANT_ROLE") == ROLE, str(by_key.get("DSH_QUANT_ROLE")))
    checks.check("DSH_QUANT_BOOK 注入", by_key.get("DSH_QUANT_BOOK") == BOOK_ID, str(by_key.get("DSH_QUANT_BOOK")))

    return checks.report()


if __name__ == "__main__":
    sys.exit(main())
