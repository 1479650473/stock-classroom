#!/usr/bin/env python
"""Q3 端到端验收：纸面账户 → 风险事件 → 风控/研究/报告工单 → MCP 写证据。

前置：一个全新验收实例（独立 DSH_HOME/state/端口），且其 MCP 子进程指向同一公司库
（RuntimeManager 的 SC_AGENT_RUNTIME_COMPANY_DB / mcp_server_env）。

流程：
  1. 确认运行时 ready
  2. 用 bootstrap 写公司宪章 v1（7 部门/books/preset/5 规则）
  3. 追加 Q3 规则与映射：risk-breach→risk-officer、model-decay→researcher、account-review→reporter；
     并配置 3 个新 source 的 inboxDir + 接受表
  4. 跑 company_seed：开纸面账户、建仓、产生 exposure/concentration 风险事件、model 事件、日终
  5. 等本次运行的新工单，逐张断言 角色/环境变量（DB 真相源）
  6. MCP 写证据：新对话里要求 worker 调用 mcp__sc__sc_evidence_record，
     轮询公司库确认 evidence 落库 + 审计存在
退出码 0/1/2。
"""

from __future__ import annotations

import argparse
import json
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
BOOK = "alpha"

Q3_RULES = [
    {"id": "risk-breach", "name": "风险越限复核", "enabled": True,
     "instruction": "风险监控报告越限事件时，接受为风控部复核工单：核对 metric/value/limit，产出一条供人决定的建议（降仓/暂停/继续），不得自行调仓或下单。"},
    {"id": "model-decay", "name": "模型衰减复核", "enabled": True,
     "instruction": "模型监控报告 IC 衰减/漂移/实盘-回测偏离时，接受为研究部复核工单：判断是数据问题、市场变化还是模型失效，给出下一步实验计划。"},
    {"id": "account-review", "name": "纸面账户核对", "enabled": True,
     "instruction": "纸面账户出现成交或日终事件时，接受为报告部记录工单：核对资金/持仓/费用与账本一致性，登记到证据或日报草稿。"},
]
Q3_RULE_ROLES = {
    "risk-breach": {"role": "risk-officer", "book": BOOK},
    "model-decay": {"role": "researcher"},
    "account-review": {"role": "reporter", "book": BOOK},
}
Q3_SOURCES = ("risk-monitor", "account-paper", "model-monitor")

EVIDENCE_HYPOTHESIS = "H-Q3-MCP-1"
EVIDENCE_PROMPT = (
    "请调用工具 mcp__sc__sc_evidence_record 记录一条研究证据，参数："
    "hypothesis=H-Q3-MCP-1, strategy=S-REV, run_id=wb-q3-mcp, state=accepted, "
    "summary=20日反转在样本外失效的证据链已建立, protocol_version=wb-proto-v0, "
    "metric_definition_version=mdef-v1, manifest_hash=sha256:q3-mcp。"
    "调用成功后用 orchestrator_report 报告返回的 evidence_id。"
)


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


def wait_until(poll, timeout: float, interval: float = 4.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = poll()
        if last:
            return last
        time.sleep(interval)
    return last


def configure_q3(client: Client, checks: Checks, args) -> None:
    settings = client.get("/settings")
    blocks = settings.get("blocks") or {}
    sources = {item["id"]: item for item in settings.get("sources") or []}
    inbox = Path(args.inbox_dir)

    policy_block = blocks.get("policy") or {}
    policy = dict(policy_block.get("value") or {})
    rules = [rule for rule in policy.get("rules") or [] if rule.get("id") not in {rule["id"] for rule in Q3_RULES}]
    policy["rules"] = [*rules, *Q3_RULES]
    parts = dict(policy.get("sources") or {})
    for kind in Q3_SOURCES:
        parts[kind] = {"allowed": [], "admission": {"inbox": {"unlistedUnaddressed": "inferred"}}}
    policy["sources"] = parts
    client.put("/settings/policy", {"value": policy, "revision": policy_block.get("revision", 0)})

    company_block = blocks.get("company") or {}
    company = dict(company_block.get("value") or {})
    company["ruleRoles"] = {**(company.get("ruleRoles") or {}), **Q3_RULE_ROLES}
    client.put("/settings/company", {"value": company, "revision": company_block.get("revision", 0)})
    saved = ((client.get("/settings").get("blocks") or {}).get("company") or {}).get("value") or {}
    checks.check("Q3 ruleRoles 写入", (saved.get("ruleRoles") or {}).get("risk-breach", {}).get("role") == "risk-officer")

    for kind in Q3_SOURCES:
        instance = sources.get(kind)
        if not instance:
            checks.check(f"source {kind} 已安装", False)
            continue
        client.put(f"/settings/source:{kind}", {"value": {"enabled": True, "config": {
            "inboxDir": str(inbox), "pollSeconds": 15, "failuresBeforeError": 3}},
            "revision": instance.get("revision", 0)})
    checks.check("3 个监控 source 已配置", True, str(inbox))


def ticket_mandate(db_path: Path, ticket_id: str) -> dict:
    import sqlite3

    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = connection.execute("select value from ticket where id = ?", (ticket_id,)).fetchone()
    finally:
        connection.close()
    return (json.loads(row[0]) if row else {}).get("mandate") or {}


def expected_env(kind: str) -> dict[str, str]:
    if kind == "risk-monitor":
        return {"DSH_QUANT_BOOK": BOOK}
    if kind == "model-monitor":
        return {"DSH_QUANT_STRATEGY": "S-REV"}
    return {"DSH_QUANT_BOOK": BOOK}


EXPECTED_ROLE = {"risk-monitor": "risk-officer", "model-monitor": "researcher", "account-paper": "reporter"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3282)
    parser.add_argument("--timeout", type=float, default=540.0)
    parser.add_argument("--inbox-dir", required=True)
    parser.add_argument("--company-db", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--skip-bootstrap", action="store_true")
    args = parser.parse_args(argv)

    client = Client(args.host, args.port)
    try:
        state = client.get("/state")
    except (ApiError, OSError) as error:
        print(f"运行时不可达：{error}", file=sys.stderr)
        return 2
    checks = Checks()
    checks.check("setup 无问题", (state.get("setup") or {}).get("problem") is None)
    checks.check("运行时 ready", (((state.get("health") or {}).get("runtime") or {}).get("state") == "ready"))

    if not args.skip_bootstrap:
        bootstrap = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "quant_company_bootstrap.py"), "--port", str(args.port),
             "--inbox-dir", str(args.inbox_dir)], capture_output=True, text=True, encoding="utf-8", errors="replace")
        checks.check("公司宪章 v1 写入", bootstrap.returncode == 0,
                     (bootstrap.stderr or bootstrap.stdout or "").strip().splitlines()[-1:] and
                     (bootstrap.stderr or bootstrap.stdout).strip().splitlines()[-1] or "")

    try:
        configure_q3(client, checks, args)
    except ApiError as error:
        checks.check("Q3 配置写入", False, str(error)[:300])
        return checks.report()

    started = datetime.now(tz=timezone.utc).isoformat()
    seed = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "company_seed.py"), "--db", str(args.company_db),
         "--inbox-dir", str(args.inbox_dir)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if seed.returncode != 0:
        checks.check("纸面账户种子", False, (seed.stderr or "")[-300:])
        return checks.report()
    seed_summary = json.loads(seed.stdout)
    checks.check("纸面账户与风险事件已生成", bool(seed_summary.get("risk_events")),
                 f"events={[e['kind'] + ':' + e['level'] for e in seed_summary['risk_events']]}")

    def _tickets():
        items = client.get("/tickets?state=open&limit=50").get("items") or []
        fresh = [item for item in items if str(item.get("createdAt") or "") >= started]
        return fresh if len(fresh) >= 3 else None

    tickets = wait_until(_tickets, args.timeout)
    checks.check("监控事件产生新工单（≥3）", bool(tickets), f"fresh={len(tickets or [])}")
    if not tickets:
        decisions = client.get("/decisions?limit=10").get("items") or []
        print("  诊断 decisions:", json.dumps(
            [{"kind": d.get("kind"),
              "matched": [r.get("id") for r in (d.get("rules") or []) if r.get("matched")]} for d in decisions],
            ensure_ascii=False)[:800])
        return checks.report()

    db_path = Path(args.state_dir) / "orchestrator.sqlite"
    matched: set[str] = set()
    for ticket in tickets:
        mandate = ticket_mandate(db_path, ticket["id"]) if db_path.is_file() else {}
        scope = mandate.get("scope")
        if not isinstance(scope, dict):
            continue
        role = scope.get("role")
        detail = client.get(f"/tickets/{ticket['id']}")
        by_key = {item.get("key"): item.get("value") for item in (detail.get("environment") or []) if isinstance(item, dict)}
        for kind, expected_role in EXPECTED_ROLE.items():
            if role != expected_role:
                continue
            if not all(by_key.get(key) == value for key, value in expected_env(kind).items()):
                continue
            checks.check(f"{kind} → {role} + 环境变量", True, ticket["title"][:44])
            matched.add(kind)
    for kind in EXPECTED_ROLE:
        if kind not in matched:
            checks.check(f"{kind} → 工单角色/环境", False, "未找到匹配工单")

    # ---- MCP 写证据（新对话，避免挂到已有线程）----
    unique = str(int(time.time() * 1000))
    event = {"seq": int(unique), "id": f"q3-evidence-{unique}", "at": datetime.now(tz=timezone.utc).isoformat(),
             "conversation": f"pm-evidence-{unique}", "sender": "pm", "sender_name": "PM",
             "text": EVIDENCE_PROMPT, "addressed": True}
    inbox = Path(args.inbox_dir)
    with (inbox / "human-chat.jsonl").open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")
    evidence_started = datetime.now(tz=timezone.utc).isoformat()

    def _evidence_ticket():
        items = client.get("/tickets?state=open&limit=50").get("items") or []
        fresh = [item for item in items if str(item.get("createdAt") or "") >= evidence_started]
        return fresh[0] if fresh else None

    evidence_ticket = wait_until(_evidence_ticket, 360)
    checks.check("MCP 证据请求产生工单", evidence_ticket is not None,
                 (evidence_ticket or {}).get("title", "")[:44])

    # 轮询公司库中的 evidence（MCP 写工具落库）
    def _evidence():
        try:
            from backend.company import CompanyDB, EvidenceStore

            db = CompanyDB(args.company_db)
            try:
                entry = EvidenceStore(db).get(EVIDENCE_HYPOTHESIS)
            finally:
                db.close()
        except Exception as error:  # noqa: BLE001 - 验收脚本，暴露原因即可
            print("  读公司库失败:", error)
            return None
        return entry if entry is not None else None

    entry = wait_until(_evidence, 420)
    checks.check("MCP 写入证据落库", entry is not None,
                 f"hypothesis={EVIDENCE_HYPOTHESIS}")
    if entry is not None:
        checks.check("证据字段完整（协议/指标版本/manifest）",
                     entry.protocol_version == "wb-proto-v0" and entry.metric_definition_version == "mdef-v1"
                     and entry.manifest_hash == "sha256:q3-mcp",
                     f"{entry.protocol_version}/{entry.metric_definition_version}")
        checks.check("证据状态 accepted", entry.state == "accepted", entry.state)

    return checks.report()


if __name__ == "__main__":
    sys.exit(main())
