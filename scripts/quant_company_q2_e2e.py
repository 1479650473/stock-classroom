#!/usr/bin/env python
"""Q2 端到端验收 A：4 个量化 Source → Trigger → 章程角色工单。

前置：
  1. 运行时已用含 Q2 Source 的 build 启动（`backend.agent_runtime.cli stop/start`）；
  2. 领域 MCP 服务器可选（本脚本不依赖它，MCP 由 Q2-B 脚本验收）。

用法：
  C:\\Python314\\python.exe scripts/quant_company_q2_e2e.py --port 3082
  （--inbox-dir 默认 D:\\小光工作区\\quant-company-dev\\inbox；--state-dir 用于读 DB 真相源）

流程：配置 eval/executor/company/policy/4 个 source → 写 4 类事件 →
等 triggers/tickets → 逐工单断言 role/book（DB 真相源）与 DSH_QUANT_* 环境变量。
退出码 0/1/2。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HEADER = {"x-orchestrator-request": "1", "content-type": "application/json"}

BOOK = "alpha"
SOURCES = {
    "data-pipeline": {
        "file": "data-pipeline.jsonl",
        "rule": "data-quality-heal",
        "role": "data-steward",
        "event": {"seq": None, "id": "q2-dp-1", "at": None, "kind": "quality", "dataset": "kline",
                  "snapshot": "snap-q2", "ok": False, "detail": "listed_date 缺失"},
        "env": {"DSH_QUANT_DATASET": "kline", "DSH_QUANT_SNAPSHOT": "snap-q2"},
        "text": "数据快照 snap-q2 质量异常：listed_date 缺失，请数据部核查",
    },
    "research-backlog": {
        "file": "research-backlog.jsonl",
        "rule": "research-backlog-process",
        "role": "researcher",
        "event": {"seq": None, "id": "q2-rb-1", "at": None, "hypothesis_id": "H-2026-11-001",
                  "title": "20 日反转在 2024 后是否失效", "status": "new", "markdown": "待验证"},
        "env": {"DSH_QUANT_HYPOTHESIS": "H-2026-11-001"},
        "text": "新的研究假设 H-2026-11-001：20 日反转在 2024 后是否失效",
    },
    "workbench-runs": {
        "file": "workbench-runs.jsonl",
        "rule": "run-review",
        "role": "experimenter",
        "event": {"seq": None, "id": "q2-wb-1", "at": None, "run_id": "wb-q2-001",
                  "state": "ready", "strategy": "S-REV", "metric_digest": "sha256:q2"},
        "env": {"DSH_QUANT_RUN_ID": "wb-q2-001", "DSH_QUANT_RUN_STATE": "ready"},
        "text": "工作台运行 wb-q2-001 完成，请实验部复核指标与可复现性",
    },
    "human-chat": {
        "file": "human-chat.jsonl",
        "rule": "human-request",
        "role": "researcher",
        "event": {"seq": None, "id": "q2-hc-1", "at": None, "conversation": "pm-dm",
                  "sender": "pm", "sender_name": "PM", "text": "请研究一下北向资金对 20 日反转的影响，给出实验计划",
                  "addressed": True},
        "env": {"DSH_QUANT_CONVERSATION": "pm-dm"},
        "text": "请研究一下北向资金对 20 日反转的影响，给出实验计划",
    },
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
        request = urllib.request.Request(self.base + path, data=data, method=method)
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

    def post(self, path: str, body: object | None = None) -> object:
        return self.request("POST", path, body)


def close_open_tickets(client: Client, checks: Checks) -> None:
    """清场：停掉之前运行留下的 open 工单，避免模型把它们当成重复工作而 ignore 新候选。"""
    stopped = 0
    for ticket in client.get("/tickets?state=open&limit=50").get("items") or []:
        try:
            client.post(f"/tickets/{ticket['id']}/stop")
            stopped += 1
        except ApiError as error:
            print(f"  警告：停止旧工单 {ticket.get('id')} 失败：{error}")
    checks.check("清场：停止之前遗留的 open 工单", True, f"stopped={stopped}")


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


def ticket_mandate(db_path: Path, ticket_id: str) -> dict:
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = connection.execute("select value from ticket where id = ?", (ticket_id,)).fetchone()
    finally:
        connection.close()
    return (json.loads(row[0]) if row else {}).get("mandate") or {}


def configure(client: Client, checks: Checks, args) -> None:
    settings = client.get("/settings")
    blocks = settings.get("blocks") or {}
    existing_sources = {item["id"]: item for item in settings.get("sources") or []}

    eval_block = blocks.get("eval") or {}
    client.put("/settings/eval", {"value": {**(eval_block.get("value") or {}), "mode": "auto"},
                                  "revision": eval_block.get("revision", 0)})

    executor_block = blocks.get("executor") or {}
    executor = dict(executor_block.get("value") or {})
    executor["rolePresets"] = {"researcher": "quant-researcher", "experimenter": "quant-experimenter",
                               "data-steward": "quant-data-steward"}
    executor["maxWorkers"] = 3
    client.put("/settings/executor", {"value": executor, "revision": executor_block.get("revision", 0)})
    checks.check("executor.rolePresets 写入", executor["rolePresets"]["researcher"] == "quant-researcher")

    company_block = blocks.get("company") or {}
    company = {
        "books": [{"id": BOOK, "name": "Alpha 研究簿", "strategies": ["S-REV"], "capital": 1_000_000,
                   "state": "research",
                   "limits": {"maxDrawdown": 0.2, "maxExposure": 0.95,
                              "maxSingleWeight": 0.1, "maxDailyTurnover": 1}}],
        "departments": [
            {"id": "research", "name": "研究部", "roles": ["researcher"]},
            {"id": "experiment", "name": "实验部", "roles": ["experimenter"]},
            {"id": "data", "name": "数据部", "roles": ["data-steward"]},
        ],
        "cadence": [],
        "ruleRoles": {
            "data-quality-heal": {"role": "data-steward", "book": BOOK},
            "research-backlog-process": {"role": "researcher"},
            "run-review": {"role": "experimenter", "book": BOOK},
        },
        # explicit 请求（human-chat 里人 @/直接发消息）按 Source 映射角色，不走 ruleRoles。
        "requestRoles": {"human-chat": {"role": "researcher", "book": BOOK}},
    }
    client.put("/settings/company", {"value": company, "revision": company_block.get("revision", 0)})
    saved = ((client.get("/settings").get("blocks") or {}).get("company") or {}).get("value") or {}
    checks.check("company.ruleRoles 回读", (saved.get("ruleRoles") or {}).get("run-review", {}).get("role") == "experimenter")

    policy_block = blocks.get("policy") or {}
    policy = dict(policy_block.get("value") or {})
    rules = [rule for rule in policy.get("rules") or []
             if rule.get("id") not in {spec["rule"] for spec in SOURCES.values()}]
    rules += [
        {"id": "data-quality-heal", "name": "数据质量自愈", "enabled": True,
         "instruction": "数据管线报告快照质量或新鲜度异常时，接受为数据部诊断工单，说明 dataset/snapshot 与需要核查项。"},
        {"id": "research-backlog-process", "name": "研究待办处理", "enabled": True,
         "instruction": "研究待办出现 new 状态的新假设时，接受为研究部工单，要求给出可执行的实验计划与证伪标准。"},
        {"id": "run-review", "name": "运行复核", "enabled": True,
         "instruction": "工作台运行完成或失败时，接受为实验部复核工单，要求核对指标、可复现性与协议版本。"},
        {"id": "human-request", "name": "人类请求", "enabled": True,
         "instruction": "人在对话中 @ 智能体或直接发消息时，按其请求接受为对应部门工单，不自行扩大范围。"},
    ]
    sources = dict(policy.get("sources") or {})
    for kind in SOURCES:
        sources[kind] = {"allowed": [], "admission": {"inbox": {"unlistedUnaddressed": "inferred"}}}
    # 人类消息：名单里的人 @ 智能体 = explicit 请求。
    sources["human-chat"] = {"allowed": [{"id": "pm", "name": "PM"}],
                             "admission": {"inbox": {"unlistedUnaddressed": "inferred"}}}
    client.put("/settings/policy", {"value": {"rules": rules, "sources": sources},
                                    "revision": policy_block.get("revision", 0)})
    checks.check("policy 4 条规则 + 接受表写入", True)

    inbox = Path(args.inbox_dir)
    inbox.mkdir(parents=True, exist_ok=True)
    for kind in SOURCES:
        instance = existing_sources.get(kind)
        if not instance:
            checks.check(f"source {kind} 已安装", False)
            continue
        client.put(f"/settings/source:{kind}", {"value": {"enabled": True, "config": {
            "inboxDir": str(inbox), "pollSeconds": 15, "failuresBeforeError": 3}},
            "revision": instance.get("revision", 0)})
    checks.check("4 个 inbox source 已配置", True, str(inbox))


def expected_env(kind: str, event: dict) -> dict[str, str]:
    """该 kind 的工单应当收到的 DSH_QUANT_* 变量值（从本次实际写出的事件推导）。"""
    if kind == "data-pipeline":
        return {"DSH_QUANT_DATASET": str(event.get("dataset", "")), "DSH_QUANT_SNAPSHOT": str(event.get("snapshot", ""))}
    if kind == "research-backlog":
        return {"DSH_QUANT_HYPOTHESIS": str(event.get("hypothesis_id", ""))}
    if kind == "workbench-runs":
        return {"DSH_QUANT_RUN_ID": str(event.get("run_id", "")), "DSH_QUANT_RUN_STATE": str(event.get("state", ""))}
    return {"DSH_QUANT_CONVERSATION": str(event.get("conversation", ""))}


def write_events(inbox: Path) -> dict[str, dict]:
    """写 4 类事件（seq/id 与业务键都带当前毫秒，保证重跑产生新 thread、不撞旧工单）。"""
    base = int(time.time() * 1000)
    at = datetime.now(tz=timezone.utc).isoformat()
    written: dict[str, dict] = {}
    for index, (kind, spec) in enumerate(SOURCES.items()):
        event = dict(spec["event"])
        unique = str(base + index)
        event["seq"] = base + index
        event["at"] = at
        # Trigger id 由行 id 派生：复用旧 id 会被 Engine 按幂等判重（不会产生新工单）。
        event["id"] = f"{event['id']}-{unique}"
        # Thread 同样由业务键派生：重跑必须是一个新议题，否则会被当成旧工单的后续。
        if kind == "data-pipeline":
            event["snapshot"] = f"snap-q2-{unique}"
        elif kind == "research-backlog":
            event["hypothesis_id"] = f"H-2026-11-001-{unique}"
        elif kind == "workbench-runs":
            event["run_id"] = f"wb-q2-{unique}"
        path = inbox / spec["file"]
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        written[kind] = event
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3082)
    parser.add_argument("--timeout", type=float, default=600.0)
    parser.add_argument("--inbox-dir", default=r"D:\小光工作区\quant-company-dev\inbox")
    parser.add_argument("--state-dir", default=r"D:\小光工作区\quant-company-dev\state")
    args = parser.parse_args(argv)

    client = Client(args.host, args.port)
    checks = Checks()
    try:
        state = client.get("/state")
    except (ApiError, OSError) as error:
        print(f"运行时不可达：{error}", file=sys.stderr)
        return 2
    checks.check("setup 无问题", (state.get("setup") or {}).get("problem") is None)
    checks.check("运行时 ready", (((state.get("health") or {}).get("runtime") or {}).get("state") == "ready"))

    try:
        configure(client, checks, args)
        close_open_tickets(client, checks)
    except ApiError as error:
        checks.check("配置写入", False, str(error)[:300])
        return checks.report()

    baseline_flow = client.get("/overview").get("flow") or {}
    baseline_received = int(baseline_flow.get("received") or 0)
    started = datetime.now(tz=timezone.utc).isoformat()

    written = write_events(Path(args.inbox_dir))
    print(f"\n-- 已写入 {len(written)} 类事件（baseline received={baseline_received}），"
          f"等待工单（最长 {args.timeout:.0f}s）--")

    def _tickets():
        items = client.get("/tickets?state=open&limit=50").get("items") or []
        # 只认本次运行新开的工单，避免旧工单让验收假通过。
        fresh = [item for item in items if str(item.get("createdAt") or "") >= started]
        return fresh if len(fresh) >= len(SOURCES) else None

    tickets = wait_until(_tickets, args.timeout)
    checks.check("4 个 Source 各产生新工单", bool(tickets), f"fresh={len(tickets or [])}")

    def _triggers():
        flow = client.get("/overview").get("flow") or {}
        return flow if (flow.get("received") or 0) >= baseline_received + len(SOURCES) else None

    flow = wait_until(_triggers, 180)
    checks.check("Trigger 全部进入系统", bool(flow),
                 f"received {baseline_received} -> {(flow or {}).get('received')}")

    if not tickets:
        decisions = client.get("/decisions?limit=20").get("items") or []
        print("  诊断 decisions:", json.dumps(
            [{"kind": d.get("kind"), "matched": [r.get("id") for r in (d.get("rules") or []) if r.get("matched")]}
             for d in decisions], ensure_ascii=False)[:800])
        return checks.report()

    db_path = Path(args.state_dir) / "orchestrator.sqlite"
    matched_kinds: set[str] = set()
    for ticket in tickets:
        mandate = ticket_mandate(db_path, ticket["id"]) if db_path.is_file() else {}
        scope = mandate.get("scope")
        if not isinstance(scope, dict):
            checks.check(f"工单 {ticket['title']} 结构化 scope", False, json.dumps(scope, ensure_ascii=False))
            continue
        role = scope.get("role")
        detail = client.get(f"/tickets/{ticket['id']}")
        environment = detail.get("environment") or []
        by_key = {item.get("key"): item.get("value") for item in environment if isinstance(item, dict)}
        for kind, spec in SOURCES.items():
            if role != spec["role"]:
                continue
            if not all(by_key.get(key) == value for key, value in expected_env(kind, written[kind]).items()):
                continue
            checks.check(f"{kind} → 工单角色 {role} + 环境变量", True, ticket["title"][:40])
            matched_kinds.add(kind)
    for kind in SOURCES:
        if kind not in matched_kinds:
            checks.check(f"{kind} → 工单角色/环境", False, "未找到匹配的工单")

    return checks.report()


if __name__ == "__main__":
    sys.exit(main())
