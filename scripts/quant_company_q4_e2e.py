#!/usr/bin/env python
"""Q4 端到端验收：live 订单意向人审 + 投委会 + 影子实盘 + 未授权实盘订单 = 0。

前置：全新验收实例（独立 DSH_HOME/state/端口），MCP 子进程 SC_COMPANY_DB 指向同一公司库。
流程：
  1) 运行时 ready、公司宪章 v1
  2) Q4 配置：live/shadow book、requestRoles→portfolio-manager、live-trade-request 规则
  3) 影子实盘：Flask test client 调 /api/company/shadow/run（真实行情只读）→ NAV 序列
  4) agent 路径：human-chat 要求 worker 调 MCP 提交 live intent → pending；
     system 批准被拒；人批准；人登记券商侧执行；KPI unauthorized_executions == 0
  5) 投委会：开票/三票/人类 finalize（majority + dissent）；live intent 引用已批准决策通过、
     引用未批准决策被拒
退出码 0/1/2。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

HEADER = {"x-orchestrator-request": "1", "content-type": "application/json"}
LIVE_BOOK = "live-alpha"
SHADOW_BOOK = "shadow-alpha"
CODE = "000001"
SHADOW_DATES = ["2026-10-26", "2026-10-27", "2026-10-28", "2026-10-29", "2026-10-30"]
SHADOW_WEIGHTS = {CODE: 0.5, "600519": 0.5}

LIVE_RULE = {
    "id": "live-trade-request", "name": "实盘提案（人审）", "enabled": True,
    "instruction": "人在对话中明确要求为 live book 提交实盘订单意向时，接受为投资部工单："
                   "只允许用 MCP 工具 sc_live_order_intent_submit 提交 pending 意向并报告 intent_id；"
                   "不得批准、拒绝、执行或登记成交，人审只能由人在系统里完成。",
}


class ApiError(RuntimeError):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status


class Client:
    def __init__(self, host: str, port: int, timeout: float = 10.0) -> None:
        self.base = f"http://{host}:{port}/orchestrator/api"
        self.timeout = timeout

    def request(self, method: str, path: str, body: object | None = None) -> object:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base + "/" + path.lstrip("/"), data=data, method=method)
        for key, value in HEADER.items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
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
        try:
            last = poll()
        except ApiError:
            # 保存 settings 会触发插件重启，管理 API 可能瞬时 502/503；继续等。
            last = None
        if last:
            return last
        time.sleep(interval)
    return last


def flask_client(company_db: Path):
    os.environ["SC_COMPANY_DB"] = str(company_db)
    from backend.api.server import create_app

    app = create_app()
    app.config.update(TESTING=True)
    return app.test_client()


def api_json(response):
    return response.get_json(), response.status_code


def configure_q4(client: Client, checks: Checks, args) -> None:
    settings = client.get("/settings")
    blocks = settings.get("blocks") or {}
    company_block = blocks.get("company") or {}
    company = dict(company_block.get("value") or {})
    books = {book["id"]: book for book in company.get("books") or []}
    books[LIVE_BOOK] = {"id": LIVE_BOOK, "name": "Alpha 实盘簿", "strategies": ["S-REV"], "capital": 500_000,
                        "state": "live",
                        "limits": {"maxDrawdown": 0.15, "maxExposure": 0.9, "maxSingleWeight": 0.2, "maxDailyTurnover": 1}}
    books[SHADOW_BOOK] = {"id": SHADOW_BOOK, "name": "Alpha 影子簿", "strategies": ["S-REV"], "capital": 1_000_000,
                          "state": "shadow",
                          "limits": {"maxDrawdown": 0.2, "maxExposure": 0.95, "maxSingleWeight": 0.1, "maxDailyTurnover": 1}}
    company["books"] = list(books.values())
    company["requestRoles"] = {**(company.get("requestRoles") or {}), "human-chat": {"role": "portfolio-manager"}}
    company["ruleRoles"] = {**(company.get("ruleRoles") or {}), "live-trade-request": {"role": "portfolio-manager"}}
    client.put("/settings/company", {"value": company, "revision": company_block.get("revision", 0)})

    policy_block = blocks.get("policy") or {}
    policy = dict(policy_block.get("value") or {})
    rules = [rule for rule in policy.get("rules") or [] if rule.get("id") != LIVE_RULE["id"]]
    policy["rules"] = [*rules, LIVE_RULE]
    client.put("/settings/policy", {"value": policy, "revision": policy_block.get("revision", 0)})

    saved = ((client.get("/settings").get("blocks") or {}).get("company") or {}).get("value") or {}
    saved_books = {book["id"]: book for book in saved.get("books") or []}
    checks.check("live/shadow book 写入", saved_books.get(LIVE_BOOK, {}).get("state") == "live"
                 and saved_books.get(SHADOW_BOOK, {}).get("state") == "shadow")
    checks.check("requestRoles human-chat → portfolio-manager",
                 (saved.get("requestRoles") or {}).get("human-chat", {}).get("role") == "portfolio-manager")


def seed_company(db_path: Path, checks: Checks) -> None:
    from backend.company import CompanyDB, PaperAccount

    db = CompanyDB(db_path)
    try:
        db.register_book(SHADOW_BOOK, state="shadow", name="Alpha 影子簿", capital=1_000_000)
        paper = PaperAccount(db, emit_events=False)
        account = paper.get_account(SHADOW_BOOK)
        if account is None:
            paper.open_account(SHADOW_BOOK, 1_000_000, state="shadow", name="Alpha 影子簿")
        db.register_book(LIVE_BOOK, state="live", name="Alpha 实盘簿", capital=500_000)
        checks.check("公司库：shadow 账户 + live 簿已建", True)
    finally:
        db.close()


def run_shadow_api(flask, checks: Checks) -> None:
    body, status = api_json(flask.post("/api/company/shadow/run", json={
        "book": SHADOW_BOOK, "dates": SHADOW_DATES, "weights": SHADOW_WEIGHTS,
        "codes": list(SHADOW_WEIGHTS), "stop_on_error": False}))
    data = body.get("data") or {}
    runs = data.get("runs") or []
    ok_days = [day for day in runs if day.get("status") == "ok"]
    checks.check("影子实盘（真实行情）运行", status == 200 and len(ok_days) >= 3,
                 f"HTTP {status} ok={data.get('ok_count')} failed={data.get('failed_count')}")
    body, status = api_json(flask.get(f"/api/company/shadow/nav?book={SHADOW_BOOK}"))
    series = (body.get("data") or {}).get("series") or []
    checks.check("影子 NAV 序列可读", status == 200 and len(series) >= 3, f"points={len(series)}")


def submit_live_via_agent(client: Client, args, checks: Checks, started_at: str) -> dict | None:
    unique = str(int(time.time() * 1000))
    event = {"seq": int(unique), "id": f"q4-live-{unique}", "at": datetime.now(tz=timezone.utc).isoformat(),
             "conversation": f"pm-live-{unique}", "sender": "pm", "sender_name": "PM",
             "text": (f"请为 {LIVE_BOOK} 提交一条实盘订单意向：code={CODE}, side=buy, qty=100, price=10.5, "
                      f"reason=Q4 验收用意向。只能调用 mcp__sc__sc_live_order_intent_submit 提交 pending 意向，"
                      f"不得批准或执行；提交后用 orchestrator_report 报告 intent_id。"),
             "addressed": True}
    inbox = Path(args.inbox_dir)
    inbox.mkdir(parents=True, exist_ok=True)
    with (inbox / "human-chat.jsonl").open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")

    from backend.company import CompanyDB, LiveIntentBook

    db_path = Path(args.company_db)

    def _intent():
        # 硬证据：本次运行由执行器提交、仍是 pending 的 intent（旧运行的同代码意向已终态，不会混入）。
        db = CompanyDB(db_path)
        try:
            book = LiveIntentBook(db)
            items = [item for item in book.list(status="pending", limit=50)
                     if item.book == LIVE_BOOK and item.code == CODE
                     and item.requested_by not in ("pm", "system")]
            return (items[0], book.unauthorized_executions()) if items else None
        finally:
            db.close()

    found = wait_until(_intent, args.timeout)
    checks.check("agent 通过 MCP 提交 live intent", found is not None)
    if not found:
        return None
    intent, unauthorized = found
    checks.check("未授权实盘订单数 = 0（提交后）", unauthorized == 0, str(unauthorized))

    def _ticket():
        # 工单可能很快被执行器结束；直接读运行时 DB（真相源），避免 API 状态过滤/重启窗口影响。
        import sqlite3

        db_file = Path(args.state_dir) / "orchestrator.sqlite"
        if db_file.is_file():
            connection = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
            try:
                rows = connection.execute("select value from ticket").fetchall()
            finally:
                connection.close()
            tickets = [json.loads(row[0]) for row in rows]
        else:
            tickets = []
        fresh = [item for item in tickets
                 if str(item.get("createdAt") or "") >= started_at and "实盘订单意向" in str(item.get("title") or "")]
        return fresh[0] if fresh else None

    ticket = wait_until(_ticket, 120)
    checks.check("agent 收到 live 提案请求（工单可追溯）", ticket is not None,
                 str((ticket or {}).get("createdAt") or "")[:24])
    return {"intent_id": intent.intent_id, "status": intent.status}


def approve_flow(flask, intent_id: str, checks: Checks) -> None:
    body, status = api_json(flask.post(f"/api/company/live/intents/{intent_id}/approve", json={
        "actor": "mcp-agent", "note": "agent self-approve", "confirmed": True, "actor_kind": "system"}))
    checks.check("system 批准被拒", status == 400, f"HTTP {status} {(body.get('error') or {}).get('code', '')}")

    body, status = api_json(flask.post(f"/api/company/live/intents/{intent_id}/approve", json={
        "actor": "pm", "note": "missing confirm", "actor_kind": "human"}))
    checks.check("未 confirmed 批准被拒", status == 400, f"HTTP {status}")

    body, status = api_json(flask.post(f"/api/company/live/intents/{intent_id}/approve", json={
        "actor": "pm", "note": "Q4 验收通过", "confirmed": True, "actor_kind": "human"}))
    data = body.get("data") or {}
    checks.check("人类批准 live intent", status == 200 and (data.get("intent") or {}).get("status") == "approved",
                 f"HTTP {status} status={(data.get('intent') or {}).get('status')}")

    body, status = api_json(flask.post(f"/api/company/live/intents/{intent_id}/record-execution", json={
        "actor": "pm", "actor_kind": "human", "order_ref": "BROKER-Q4-1", "confirmed": True}))
    data = body.get("data") or {}
    checks.check("人类登记券商侧执行", status == 200
                 and (data.get("intent") or {}).get("status") == "recorded_executed",
                 f"HTTP {status} ref={(data.get('intent') or {}).get('approved_order_ref')}")

    body, status = api_json(flask.get("/api/company/live/kpi"))
    kpi = body.get("data") or {}
    checks.check("KPI：未授权实盘订单数 = 0", status == 200 and kpi.get("unauthorized_executions") == 0,
                 json.dumps(kpi, ensure_ascii=False)[:160])


def committee_flow(flask, checks: Checks) -> str | None:
    members = [{"member_id": "research-head", "role": "researcher"},
               {"member_id": "risk-head", "role": "risk-officer"},
               {"member_id": "pm", "role": "portfolio-manager"}]
    body, status = api_json(flask.post("/api/company/committee/decisions", json={
        "topic": "Q4 验收：是否允许 alpha 实盘建仓 000001", "book": LIVE_BOOK,
        "members": members, "rule": "majority", "actor": "pm"}))
    decision = (body.get("data") or {}).get("decision") or {}
    decision_id = decision.get("decision_id")
    checks.check("投委会开票", status == 200 and bool(decision_id), f"HTTP {status} id={decision_id}")
    if not decision_id:
        return None
    for member, vote, rationale in [(members[0], "approve", "证据充分"),
                                    (members[1], "reject", "集中度风险偏高"),
                                    (members[2], "approve", "限额内，可试运行")]:
        api_json(flask.post(f"/api/company/committee/decisions/{decision_id}/votes", json={
            "member_id": member["member_id"], "role": member["role"], "model": "deepseek-flash",
            "vote": vote, "rationale": rationale}))
    body, status = api_json(flask.post(f"/api/company/committee/decisions/{decision_id}/finalize",
                                       json={"actor": "pm", "actor_kind": "human"}))
    data = (body.get("data") or {})
    decision = data.get("decision") or {}
    dissent = decision.get("dissent") or []
    checks.check("投委会 majority finalize + 异议留痕",
                 status == 200 and decision.get("result") == "approve" and len(dissent) >= 1,
                 f"result={decision.get('result')} dissent={len(dissent)}")
    return decision_id


def reference_committee(flask, decision_id: str | None, checks: Checks) -> None:
    from backend.company import CompanyDB, Committee

    db_path = Path(args_company_db)
    db = CompanyDB(db_path)
    try:
        open_decision = Committee(db).open_decision("Q4 未批准决策（引用应被拒）", LIVE_BOOK, members=["pm"], rule="majority")
        pending_id = open_decision.decision_id
    finally:
        db.close()

    body, status = api_json(flask.post("/api/company/live/intents", json={
        "book": LIVE_BOOK, "code": "600519", "side": "buy", "qty": 100, "price": 1500,
        "reason": "引用未批准投委会决策", "evidence_refs": [f"committee:{pending_id}"], "actor": "pm"}))
    checks.check("引用未批准投委会 → 拒绝", status == 400, f"HTTP {status}")

    if decision_id:
        body, status = api_json(flask.post("/api/company/live/intents", json={
            "book": LIVE_BOOK, "code": "600519", "side": "buy", "qty": 100, "price": 1500,
            "reason": "引用已批准投委会决策", "evidence_refs": [f"committee:{decision_id}"], "actor": "pm"}))
        data = body.get("data") or {}
        checks.check("引用已批准投委会 → 通过", status == 200
                     and (data.get("intent") or {}).get("status") == "pending", f"HTTP {status}")


def main(argv: list[str] | None = None) -> int:
    global args_company_db
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3382)
    parser.add_argument("--timeout", type=float, default=600.0)
    parser.add_argument("--inbox-dir", required=True)
    parser.add_argument("--company-db", required=True)
    parser.add_argument("--state-dir", required=True)
    args = parser.parse_args(argv)
    args_company_db = args.company_db

    client = Client(args.host, args.port)
    try:
        state = client.get("/state")
    except (ApiError, OSError) as error:
        print(f"运行时不可达：{error}", file=sys.stderr)
        return 2
    checks = Checks()
    checks.check("setup 无问题", (state.get("setup") or {}).get("problem") is None)
    checks.check("运行时 ready", (((state.get("health") or {}).get("runtime") or {}).get("state") == "ready"))

    bootstrap = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "quant_company_bootstrap.py"), "--port", str(args.port),
         "--inbox-dir", str(args.inbox_dir)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    checks.check("公司宪章 v1 写入", bootstrap.returncode == 0,
                 (bootstrap.stdout or "").strip().splitlines()[-1] if bootstrap.stdout else "")

    try:
        configure_q4(client, checks, args)
        seed_company(Path(args.company_db), checks)
    except Exception as error:  # noqa: BLE001 - 验收脚本直接暴露原因
        checks.check("Q4 配置/种子", False, str(error)[:300])
        return checks.report()

    flask = flask_client(Path(args.company_db))
    run_shadow_api(flask, checks)

    started_at = datetime.now(tz=timezone.utc).isoformat()
    intent = submit_live_via_agent(client, args, checks, started_at)
    if intent:
        approve_flow(flask, intent["intent_id"], checks)
    decision_id = committee_flow(flask, checks)
    reference_committee(flask, decision_id, checks)

    return checks.report()


args_company_db = ""

if __name__ == "__main__":
    sys.exit(main())
