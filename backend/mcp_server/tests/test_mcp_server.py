# -*- coding: utf-8 -*-
"""MCP stdio 服务端的集成测试（unittest，真实子进程 + NDJSON）。

运行：

    cd D:\\小光工作区\\projects\\stock-classroom
    C:\\Python314\\python.exe -m unittest backend.mcp_server.tests.test_mcp_server -v

测试约定：
- 每个用例启动一个真实的 ``python -m backend.mcp_server`` 子进程；
- 通过 stdin 写、stdout 读 NDJSON，stderr 单独收集；
- 数据库 fixture 一律放临时目录，绝不写仓库 ``data/``；
- 不依赖运行时 3082（资金簿不可达用例用关闭端口；可达用例用本地假 HTTP 服务）。
"""
from __future__ import annotations

import json
import os
import queue
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
PYTHON = sys.executable
SERVER_MODULE = "backend.mcp_server"

EXPECTED_TOOLS = {
    "research_query",
    # Q2 只读工具（6）
    "sc_protocol_info",
    "sc_snapshot_describe",
    "sc_wb_list_runs",
    "sc_wb_get_run",
    "sc_data_quality_report",
    "sc_book_state",
    # Q3 公司业务工具（6）
    "sc_paper_account_state",
    "sc_risk_report",
    "sc_evidence_record",
    "sc_evidence_retract",
    "sc_evidence_list",
    "sc_audit_list",
    # Q4 live 人审 / 投委会 / 影子实盘（9）
    "sc_live_order_intent_submit",
    "sc_live_order_intent_list",
    "sc_live_order_intent_get",
    "sc_live_intent_kpi",
    "sc_committee_decision_open",
    "sc_committee_vote",
    "sc_committee_decision_get",
    "sc_committee_decision_finalize",
    "sc_shadow_status",
}

#: 需求文本写「原 12 → 17」，但「新增工具」清单实际列了 **9** 个（12 + 9 = 21），
#: 且测试要求 committee open/vote/get/finalize 四件套齐全。与 Q3 同样处理：
#: Q4 的 21 项之外增加本地科研查询。
EXPECTED_TOOL_COUNT = 22

READ_ONLY_TOOLS = {
    "research_query",
    "sc_protocol_info",
    "sc_snapshot_describe",
    "sc_wb_list_runs",
    "sc_wb_get_run",
    "sc_data_quality_report",
    "sc_book_state",
    "sc_paper_account_state",
    "sc_risk_report",
    "sc_evidence_list",
    "sc_audit_list",
    "sc_live_order_intent_list",
    "sc_live_order_intent_get",
    "sc_live_intent_kpi",
    "sc_committee_decision_get",
    "sc_shadow_status",
}

WRITE_TOOLS = {
    "sc_evidence_record",
    "sc_evidence_retract",
    "sc_live_order_intent_submit",
    "sc_committee_decision_open",
    "sc_committee_vote",
    "sc_committee_decision_finalize",
}

#: 重复调用会新建对象或直接拒绝的写工具：annotations.idempotentHint 必须为 False。
NON_IDEMPOTENT_WRITE_TOOLS = {
    "sc_live_order_intent_submit",
    "sc_committee_decision_open",
    "sc_committee_vote",
}

#: 子进程中不应继承的宿主环境变量，避免测试互相污染。
_SC_ENV_KEYS = (
    "SC_DATA_DIR",
    "SC_WORKBENCH_DB",
    "SC_ORCHESTRATOR_URL",
    "SC_ORCHESTRATOR_TIMEOUT",
    "SC_COMPANY_DB",
    "SC_COMPANY_INBOX",
    "SC_KLINE_DB",
)

#: Q3 证据样例（与 backend/company/tests/test_company.py 的口径一致）。
EVIDENCE_HYPOTHESIS = "h-momentum-20d"
EVIDENCE_SUMMARY = "20 日动量在中证 500 上有效"
EVIDENCE_REASON = "复核发现前视偏差，撤回该结论"
EVIDENCE_ARGS = {
    "hypothesis": EVIDENCE_HYPOTHESIS,
    "strategy": "mom-v1",
    "run_id": "wb-20261103-000000-deadbeef",
    "state": "accepted",
    "summary": EVIDENCE_SUMMARY,
    "protocol_version": "wb-proto-v0",
    "metric_definition_version": "wb-metrics-v0",
    "manifest_hash": "a" * 64,
    "limitations": "未覆盖 2024 年后",
    "actor": "researcher",
}



class McpProcess:
    """极简 MCP 客户端：子进程 stdio + NDJSON。"""

    def __init__(self, env: dict[str, str] | None = None):
        child_env = os.environ.copy()
        for key in _SC_ENV_KEYS:
            child_env.pop(key, None)
        child_env.update(
            {
                "PYTHONIOENCODING": "utf-8",
                "PYTHONUTF8": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        if env:
            child_env.update(env)

        self._proc = subprocess.Popen(
            [PYTHON, "-m", SERVER_MODULE],
            cwd=str(REPO_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=child_env,
        )
        self.stdout_lines: list[str] = []
        self.stderr_lines: list[str] = []
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._stopped = False
        self._returncode: int | None = None
        self._read_error: BaseException | None = None
        self._threads = [
            threading.Thread(target=self._pump_stdout, daemon=True),
            threading.Thread(target=self._pump_stderr, daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    # ── 管道读取 ─────────────────────────────────────────────────
    def _pump_stdout(self) -> None:
        try:
            for raw in self._proc.stdout:  # type: ignore[union-attr]
                text = raw.decode("utf-8", "strict").rstrip("\r\n")
                self.stdout_lines.append(text)
                self._queue.put(text)
        except BaseException as exc:  # noqa: BLE001 - 测试辅助线程要把错误带回主线程
            self._read_error = exc
            self._queue.put(None)
        finally:
            self._queue.put(None)

    def _pump_stderr(self) -> None:
        try:
            for raw in self._proc.stderr:  # type: ignore[union-attr]
                self.stderr_lines.append(
                    raw.decode("utf-8", "replace").rstrip("\r\n")
                )
        except BaseException:  # noqa: BLE001 - 进程结束时管道关闭属正常
            pass

    def stderr_text(self) -> str:
        return "\n".join(self.stderr_lines)

    # ── 发送/接收 ────────────────────────────────────────────────
    def send_raw(self, line: str) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.write((line + "\n").encode("utf-8"))
        self._proc.stdin.flush()

    def send(self, message: dict[str, Any]) -> None:
        self.send_raw(json.dumps(message, ensure_ascii=False))

    def recv(self, timeout: float = 15.0) -> dict[str, Any]:
        try:
            item = self._queue.get(timeout=timeout)
        except queue.Empty:
            self._proc.kill()
            raise AssertionError(
                f"等待 stdout 超时；stderr=\n{self.stderr_text()}"
            ) from None
        if item is None:
            raise AssertionError(
                "服务端在返回响应前关闭了 stdout；"
                f"returncode={self._proc.poll()} stderr=\n{self.stderr_text()}"
            )
        try:
            return json.loads(item)
        except json.JSONDecodeError as exc:
            raise AssertionError(
                f"stdout 出现非 JSON 行：{item!r}\nstderr=\n{self.stderr_text()}"
            ) from exc

    def request(
        self, request_id: Any, method: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        message: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
        }
        if params is not None:
            message["params"] = params
        self.send(message)
        return self.recv()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)

    # ── 生命周期 ─────────────────────────────────────────────────
    def stop(self) -> int:
        if self._stopped:
            return self._returncode if self._returncode is not None else -1
        self._stopped = True
        try:
            if self._proc.stdin is not None and not self._proc.stdin.closed:
                self._proc.stdin.close()
        except OSError:
            pass
        try:
            self._returncode = self._proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._returncode = self._proc.wait(timeout=5)
        for thread in self._threads:
            thread.join(timeout=2)
        for stream in (self._proc.stdout, self._proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass
        return self._returncode


# ══════════════════════════════════════════════════════════════════
# 测试 fixture
# ══════════════════════════════════════════════════════════════════
def _seed_workbench_db(db_path: Path, run_dir: Path) -> None:
    """建一个最小 workbench.db，含两条 run + manifest/artifact/metric。"""
    from backend.workbench import storage

    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "ledger.csv").write_text("date,cash\n20260102,100000\n", encoding="utf-8")
    manifest = {
        "run_id": "run-new",
        "protocol_version": "wb-proto-v0",
        "request": {"strategy_version": "strategy-test"},
        "artifacts": {"ledger.csv": {"sha256": "deadbeef"}},
        "metrics": {"total_return": 0.1},
    }
    (run_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )

    con = sqlite3.connect(db_path)
    try:
        con.executescript(storage.DDL)
        rows = [
            (
                "run-new",
                "backtest",
                "succeeded",
                "wb-proto-v0",
                "wb-engine-v0",
                "strategy-test",
                "snap-1",
                "pool-1",
                1,
                100000.0,
                5.0,
                json.dumps({"universe": ["000001"]}, ensure_ascii=False),
                str(run_dir),
                "tester",
                "2026-11-02 09:00:00",
                "2026-11-02 09:00:01",
                "2026-11-02 09:10:00",
                "2026-11-02 09:10:00",
            ),
            (
                "run-old",
                "signal_eval",
                "failed",
                "wb-proto-v0",
                "wb-engine-v0",
                "strategy-old",
                None,
                None,
                1,
                100000.0,
                5.0,
                "{}",
                None,
                "tester",
                "2026-11-01 09:00:00",
                "2026-11-01 09:00:01",
                "2026-11-01 09:01:00",
                None,
            ),
        ]
        con.executemany(
            "INSERT INTO run(run_id,kind,status,protocol_id,engine_version,"
            "strategy_version,snapshot_id,pool_id,n_codes,initial_cash,"
            "slippage_bps,params_json,run_dir,submitted_by,created_at,"
            "started_at,finished_at,heartbeat_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
        con.execute(
            "INSERT INTO run_artifact(run_id,name,path,sha256,bytes) "
            "VALUES(?,?,?,?,?)",
            ("run-new", "ledger.csv", str(run_dir / "ledger.csv"), "deadbeef", 24),
        )
        con.execute(
            "INSERT INTO run_metric(run_id,name,segment,value,definition_version) "
            "VALUES(?,?,?,?,?)",
            ("run-new", "strategy.total_return", "", 0.1, "wb-metrics-v0"),
        )
        con.execute(
            "INSERT INTO run_verdict(run_id,verdict,by,at,basis) "
            "VALUES(?,?,?,?,?)",
            ("run-new", "accept", "tester", "2026-11-02 09:20:00", "unit-test"),
        )
        con.execute(
            "INSERT INTO run_event(run_id,seq,ts,level,message) "
            "VALUES(?,?,?,?,?)",
            ("run-new", 1, "2026-11-02 09:00:01", "info", "unit-test event"),
        )
        con.commit()
    finally:
        con.close()


def _seed_notices_db(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(data_dir / "notices.db")
    try:
        con.execute(
            "CREATE TABLE notices(date TEXT, code TEXT, name TEXT, title TEXT, "
            "type TEXT, url TEXT)"
        )
        con.execute("CREATE TABLE fetch_log(date TEXT, n INTEGER)")
        con.executemany(
            "INSERT INTO notices(date,code,name,title,type,url) VALUES(?,?,?,?,?,?)",
            [
                ("20260102", "000001", "平安银行", "公告一", "notice", "http://x/1"),
                ("20260103", "000002", "万科A", "公告二", "notice", "http://x/2"),
            ],
        )
        con.executemany(
            "INSERT INTO fetch_log(date,n) VALUES(?,?)",
            [("20260102", 1), ("20260103", 1)],
        )
        con.commit()
    finally:
        con.close()


def _seed_company_db(
    db_path: Path,
    *,
    book: str = "alpha",
    capital: str = "100000",
    code: str = "600000",
    qty: int = 1000,
    price: str = "10.00",
    trade_date: str = "2026-11-03T10:00:00+08:00",
    eod_price: str | None = None,
) -> None:
    """用 company 层真实接口播种纸面账本（open_account + intent + fill [+ 日终]）。"""
    from backend.company import CompanyDB, PaperAccount

    db = CompanyDB(db_path)
    try:
        paper = PaperAccount(db, emit_events=False)
        paper.open_account(book, capital, actor="seed")
        intent = paper.submit_intent(
            book, code, "buy", qty, price, f"seed-{book}-{code}", "seed"
        )
        paper.execute_intent(intent.intent_id, price, "seed", at=trade_date)
        if eod_price is not None:
            paper.end_of_day(
                book, trade_date[:10], {code: eod_price}, actor="seed", at=trade_date
            )
    finally:
        db.close()


def _company_scalar(db_path: Path, sql: str) -> Any:
    """只读查询临时 company.db（复用 tools._ro_connect，不产生 sidecar 写入）。"""
    from backend.mcp_server import tools

    con = tools._ro_connect(db_path)
    try:
        return con.execute(sql).fetchone()[0]
    finally:
        con.close()


# ══════════════════════════════════════════════════════════════════
# Q4 fixture：live 意向 / 投委会 / 影子实盘
# ══════════════════════════════════════════════════════════════════
Q4_LIVE_BOOK = "live-1"
Q4_PAPER_BOOK = "paper-1"
Q4_SHADOW_BOOK = "shadow-1"

LIVE_SUBMIT_ARGS: dict[str, Any] = {
    "book": Q4_LIVE_BOOK,
    "code": "600000",
    "side": "buy",
    "qty": 200,
    "price": "10.50",
    "reason": "突破加仓（MCP 单测）",
    "evidence_refs": ["evidence:h-momentum-20d"],
    "idempotency_key": "li-mcp-test-1",
    "actor": "pm",
}

COMMITTEE_OPEN_ARGS: dict[str, Any] = {
    "topic": "是否加仓 600000（MCP 单测）",
    "members": [
        {"member_id": "pm", "role": "chair", "model": "m-pm"},
        {"member_id": "risk", "role": "member", "model": "m-risk"},
        {"member_id": "quant"},
    ],
    "book": Q4_LIVE_BOOK,
    "rule": "majority",
    "actor": "pm",
}


def _seed_q4_company_db(db_path: Path) -> None:
    """Q4 fixture：用 company 层真实接口开 live / paper / shadow 三个簿。"""
    from backend.company import CompanyDB, PaperAccount

    db = CompanyDB(db_path)
    try:
        paper = PaperAccount(db, emit_events=False)
        paper.open_account(Q4_LIVE_BOOK, "100000", state="live", actor="seed")
        paper.open_account(Q4_PAPER_BOOK, "100000", actor="seed")
        paper.open_account(Q4_SHADOW_BOOK, "100000", state="shadow", actor="seed")
    finally:
        db.close()


def _build_kline(
    path: Path,
    rows: list[tuple[str, str, float]] | None = None,
) -> Path:
    """造 tiny kline 库（表名/日期格式与真实库一致：``kline_YYYY`` + TEXT ``YYYYMMDD``）。"""
    rows = rows or [("600000", "20261102", 10.0), ("600000", "20261103", 11.0)]
    con = sqlite3.connect(path)
    try:
        con.execute(
            "CREATE TABLE kline_2026 (code TEXT, date TEXT, open REAL, high REAL, "
            "low REAL, close REAL, volume INTEGER, amount REAL, turnover REAL DEFAULT 0, "
            "PRIMARY KEY (code, date))"
        )
        con.executemany(
            "INSERT INTO kline_2026(code, date, close) VALUES(?,?,?)", rows
        )
        con.commit()
    finally:
        con.close()
    return path


def _seed_shadow_run(
    db_path: Path, kline_path: Path, dates: tuple[str, ...] = ("2026-11-02",)
) -> None:
    """用真实的 ShadowRunner 在临时行情库上跑影子实盘（只写 shadow_run / 纸面账本）。"""
    from backend.company import (
        CompanyDB,
        PaperAccount,
        RealPrices,
        ShadowRunner,
    )

    db = CompanyDB(db_path)
    try:
        paper = PaperAccount(db, emit_events=False)
        with RealPrices(kline_path) as prices:
            runner = ShadowRunner(db, prices=prices, paper=paper)
            result = runner.run_range(Q4_SHADOW_BOOK, list(dates), {"600000": "0.5"})
        failures = [run for run in result.runs if not run.ok]
        assert not failures, failures
    finally:
        db.close()


def _closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _SettingsHandler(BaseHTTPRequestHandler):
    seen_header: str | None = None
    payload: dict[str, Any] = {}

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        type(self).seen_header = self.headers.get("x-orchestrator-request")
        body = json.dumps(type(self).payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:
        return


class McpServerTest(unittest.TestCase):
    # ── 辅助 ─────────────────────────────────────────────────────
    def tempdir(self) -> Path:
        tmp = tempfile.TemporaryDirectory(prefix="sc_mcp_test_")
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def start(
        self, env: dict[str, str] | None = None, *, initialize: bool = True
    ) -> McpProcess:
        proc = McpProcess(env)
        self.addCleanup(proc.stop)
        if initialize:
            response = proc.request(
                1,
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "unittest", "version": "0.1.0"},
                },
            )
            self.assertIn("result", response, response)
            proc.notify("notifications/initialized")
        return proc

    def call_tool(
        self, proc: McpProcess, name: str, arguments: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        return proc.request(
            100,
            "tools/call",
            {"name": name, "arguments": arguments or {}},
        )

    def payload(self, response: dict[str, Any]) -> dict[str, Any]:
        self.assertIn("result", response, response)
        result = response["result"]
        self.assertFalse(result.get("isError", False), result)
        content = result.get("content") or []
        self.assertTrue(content, result)
        self.assertEqual(content[0].get("type"), "text")
        return json.loads(content[0]["text"])

    def error_payload(self, response: dict[str, Any]) -> dict[str, Any]:
        """断言工具结果是 ``isError:true`` 并解析 ``{"ok":false,"error":{...}}``。"""
        self.assertIn("result", response, response)
        result = response["result"]
        self.assertTrue(result.get("isError", False), result)
        content = result.get("content") or []
        self.assertTrue(content, result)
        self.assertEqual(content[0].get("type"), "text")
        body = json.loads(content[0]["text"])
        self.assertFalse(body["ok"], body)
        error = body["error"]
        self.assertTrue(error["code"], body)
        self.assertTrue(error["message"], body)
        return body

    # ── 协议 ─────────────────────────────────────────────────────
    def test_initialize_negotiates_requested_version(self) -> None:
        proc = self.start(initialize=False)
        response = proc.request(
            1,
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "unittest", "version": "0.1.0"},
            },
        )
        result = response["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["capabilities"], {"tools": {}})
        self.assertEqual(
            result["serverInfo"],
            {"name": "stock-classroom-mcp", "version": "0.1.0"},
        )

    def test_initialize_falls_back_to_default_version(self) -> None:
        proc = self.start(initialize=False)
        response = proc.request(
            1,
            "initialize",
            {"protocolVersion": "1999-01-01", "capabilities": {}},
        )
        self.assertEqual(response["result"]["protocolVersion"], "2024-11-05")

    def test_notification_initialized_has_no_response(self) -> None:
        proc = self.start(initialize=False)
        proc.notify("notifications/initialized")
        response = proc.request("after-notify", "ping")
        self.assertEqual(response["id"], "after-notify")
        self.assertEqual(response["result"], {})

    def test_ping(self) -> None:
        proc = self.start()
        response = proc.request(2, "ping")
        self.assertEqual(response, {"jsonrpc": "2.0", "id": 2, "result": {}})

    def test_unknown_method_returns_method_not_found(self) -> None:
        proc = self.start()
        response = proc.request("req-abc", "no/such/method")
        self.assertEqual(response["id"], "req-abc")
        self.assertEqual(response["error"]["code"], -32601)
        self.assertIn("no/such/method", response["error"]["message"])

    def test_invalid_json_returns_parse_error_and_server_survives(self) -> None:
        proc = self.start(initialize=False)
        proc.send_raw("{not valid json")
        response = proc.recv()
        self.assertIsNone(response.get("id"))
        self.assertEqual(response["error"]["code"], -32700)
        self.assertEqual(proc.request(2, "ping")["result"], {})

    # ── tools/list ───────────────────────────────────────────────
    def test_tools_list_has_expected_tools_with_valid_schemas(self) -> None:
        proc = self.start()
        response = proc.request(2, "tools/list")
        tools = response["result"]["tools"]
        self.assertEqual(len(tools), EXPECTED_TOOL_COUNT)
        self.assertEqual({tool["name"] for tool in tools}, EXPECTED_TOOLS)
        self.assertEqual(READ_ONLY_TOOLS | WRITE_TOOLS, EXPECTED_TOOLS)
        self.assertFalse(READ_ONLY_TOOLS & WRITE_TOOLS)
        self.assertTrue(NON_IDEMPOTENT_WRITE_TOOLS <= WRITE_TOOLS)

        for tool in tools:
            self.assertTrue(tool["description"].strip(), tool["name"])
            self.assertRegex(tool["description"], r"[\u4e00-\u9fff]")
            schema = tool["inputSchema"]
            self.assertEqual(schema["type"], "object")
            self.assertIsInstance(schema["properties"], dict)
            self.assertIsInstance(schema.get("required", []), list)
            self.assertFalse(schema.get("additionalProperties", True))
            for required in schema.get("required", []):
                self.assertIn(required, schema["properties"])
            for name, prop in schema["properties"].items():
                self.assertIn("type", prop, f"{tool['name']}.{name}")
                self.assertTrue(str(prop.get("description", "")).strip())
            # 读写边界对 agent/网关可见（MCP Tool.annotations）。
            annotations = tool.get("annotations")
            self.assertIsInstance(annotations, dict, tool["name"])
            self.assertEqual(
                annotations.get("readOnlyHint"),
                tool["name"] in READ_ONLY_TOOLS,
                tool["name"],
            )
            self.assertFalse(annotations.get("openWorldHint", True), tool["name"])
            if tool["name"] in WRITE_TOOLS:
                # 写工具都不能是“破坏性”的；重复调用会新建/拒绝的必须明确非幂等
                self.assertFalse(annotations.get("destructiveHint", False), tool["name"])
                self.assertEqual(
                    bool(annotations.get("idempotentHint")),
                    tool["name"] not in NON_IDEMPOTENT_WRITE_TOOLS,
                    tool["name"],
                )

    def test_tools_call_protocol_info_uses_workbench_constants(self) -> None:
        from backend.workbench import protocol as P

        proc = self.start()
        response = self.call_tool(proc, "sc_protocol_info")
        result = response["result"]
        self.assertFalse(result.get("isError"), result)
        payload = self.payload(response)
        self.assertEqual(payload["protocol_version"], P.PROTOCOL_VERSION)
        self.assertEqual(payload["engine_version"], P.ENGINE_VERSION)
        self.assertEqual(
            payload["cost_model"]["commission_rate"], P.COMM_RATE
        )
        self.assertEqual(
            payload["cost_model"]["min_commission"], P.MIN_COMM
        )
        self.assertEqual(
            payload["cost_model"]["slippage_bps_grid"],
            list(P.SLIPPAGE_BPS_GRID),
        )
        self.assertEqual(
            [item["code"] for item in payload["reject_reasons"]],
            list(P.REJECT_REASONS),
        )

    def test_missing_required_argument_returns_invalid_params(self) -> None:
        proc = self.start()
        response = proc.request(
            3, "tools/call", {"name": "sc_wb_get_run", "arguments": {}}
        )
        self.assertEqual(response["error"]["code"], -32602)
        self.assertIn("run_id", response["error"]["data"]["errors"][0])

    def test_unknown_tool_returns_invalid_params(self) -> None:
        proc = self.start()
        response = proc.request(
            3, "tools/call", {"name": "sc_not_a_tool", "arguments": {}}
        )
        self.assertEqual(response["error"]["code"], -32602)
        self.assertIn("sc_not_a_tool", response["error"]["message"])

    def test_tool_exception_returns_is_error(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "workbench.db"
        _seed_workbench_db(db_path, tmp / "runs" / "run-new")
        proc = self.start({"SC_WORKBENCH_DB": str(db_path)})

        response = self.call_tool(proc, "sc_wb_get_run", {"run_id": "missing-run"})
        result = response["result"]
        self.assertTrue(result["isError"], result)
        self.assertIn("未找到 run_id", result["content"][0]["text"])

    # ── 数据/工作台工具 ─────────────────────────────────────────
    def test_snapshot_describe_missing_data_dir_returns_available_false(self) -> None:
        tmp = self.tempdir()
        proc = self.start({"SC_DATA_DIR": str(tmp)})
        payload = self.payload(
            self.call_tool(proc, "sc_snapshot_describe", {"dataset": "kline"})
        )
        self.assertFalse(payload["available"])
        self.assertIn("不存在", payload["datasets"][0]["error"])

    def test_snapshot_describe_reads_fixture_db(self) -> None:
        tmp = self.tempdir()
        _seed_notices_db(tmp)
        proc = self.start({"SC_DATA_DIR": str(tmp)})
        payload = self.payload(
            self.call_tool(proc, "sc_snapshot_describe", {"dataset": "notices"})
        )
        self.assertTrue(payload["available"])
        entry = payload["datasets"][0]
        self.assertTrue(entry["available"])
        table = next(item for item in entry["tables"] if item["name"] == "notices")
        self.assertEqual(table["rows"], 2)
        self.assertEqual(table["date_min"], "2026-01-02")
        self.assertEqual(table["date_max"], "2026-01-03")

    def test_readonly_connect_does_not_create_wal_sidecars(self) -> None:
        """只读连接不能因为 WAL 打开而在临时库里生成 -wal/-shm。"""
        from backend.mcp_server import tools

        tmp = self.tempdir()
        db_path = tmp / "wal.db"
        con = sqlite3.connect(db_path)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE t(x)")
            con.execute("INSERT INTO t VALUES (1)")
            con.commit()
        finally:
            con.close()

        self.assertFalse(Path(str(db_path) + "-wal").exists())
        self.assertFalse(Path(str(db_path) + "-shm").exists())
        con = tools._ro_connect(db_path)
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM t").fetchone()[0], 1)
        finally:
            con.close()
        self.assertFalse(Path(str(db_path) + "-wal").exists())
        self.assertFalse(Path(str(db_path) + "-shm").exists())

    def test_data_quality_report_returns_known_issues(self) -> None:
        tmp = self.tempdir()
        proc = self.start({"SC_DATA_DIR": str(tmp)})
        payload = self.payload(self.call_tool(proc, "sc_data_quality_report"))
        self.assertEqual(
            {issue["id"] for issue in payload["issues"]},
            {
                "index_collision",
                "adjustment_basis",
                "suspension_limit",
                "listed_date_missing",
            },
        )
        self.assertEqual(payload["summary"]["issues"], 4)
        for issue in payload["issues"]:
            self.assertIn("check", issue)
            self.assertEqual(issue["check"]["status"], "unknown")

    def test_wb_list_runs_reads_fixture_db(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "workbench.db"
        _seed_workbench_db(db_path, tmp / "runs" / "run-new")
        proc = self.start({"SC_WORKBENCH_DB": str(db_path)})

        payload = self.payload(
            self.call_tool(proc, "sc_wb_list_runs", {"limit": 1})
        )
        self.assertTrue(payload["available"])
        self.assertEqual(payload["total_runs"], 2)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["runs"][0]["run_id"], "run-new")

    def test_wb_get_run_returns_manifest_metrics_artifacts(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "workbench.db"
        run_dir = tmp / "runs" / "run-new"
        _seed_workbench_db(db_path, run_dir)
        proc = self.start({"SC_WORKBENCH_DB": str(db_path)})

        payload = self.payload(
            self.call_tool(proc, "sc_wb_get_run", {"run_id": "run-new"})
        )
        self.assertTrue(payload["available"])
        self.assertEqual(payload["run"]["run_id"], "run-new")
        self.assertEqual(
            payload["manifest"]["request"]["strategy_version"], "strategy-test"
        )
        self.assertEqual(payload["manifest_source"], "file")
        self.assertEqual(len(payload["metrics"]), 1)
        self.assertEqual(payload["metrics"][0]["name"], "strategy.total_return")
        self.assertEqual(payload["artifacts"][0]["name"], "ledger.csv")
        self.assertTrue(payload["artifacts"][0]["exists"])
        self.assertEqual(payload["event_total"], 1)
        self.assertEqual(payload["verdict"]["verdict"], "accept")
        self.assertEqual(payload["run"]["params"], {"universe": ["000001"]})

    # ── 资金簿 ───────────────────────────────────────────────────
    def test_book_state_unreachable_falls_back_to_company_db(self) -> None:
        port = _closed_port()
        proc = self.start(
            {"SC_ORCHESTRATOR_URL": f"http://127.0.0.1:{port}"}
        )
        payload = self.payload(self.call_tool(proc, "sc_book_state"))
        # P3.2：运行时不可达时直读 company.db 的 book 注册表。
        self.assertTrue(payload["available"])
        self.assertEqual(payload["source"], "company_db")
        self.assertFalse(payload["runtime_available"])
        self.assertGreater(payload["count"], 0)
        self.assertIn(str(port), payload["endpoint"])
        self.assertTrue(payload["runtime_error"])

    def test_book_state_reads_company_books_and_filters(self) -> None:
        _SettingsHandler.seen_header = None
        _SettingsHandler.payload = {
            "policyVersion": "pv-test",
            "blocks": {
                "company": {
                    "value": {
                        "books": [
                            {
                                "id": "alpha",
                                "name": "Alpha",
                                "state": "research",
                                "capital": 1000000,
                                "strategies": [],
                                "limits": {"maxDrawdown": 0.2},
                            },
                            {
                                "id": "beta",
                                "name": "Beta",
                                "state": "live",
                                "capital": 500000,
                                "strategies": ["s1"],
                                "limits": {"maxDrawdown": 0.1},
                            },
                        ]
                    },
                    "revision": 7,
                }
            },
        }
        server = ThreadingHTTPServer(("127.0.0.1", 0), _SettingsHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        port = int(server.server_address[1])
        proc = self.start({"SC_ORCHESTRATOR_URL": f"http://127.0.0.1:{port}"})
        payload = self.payload(
            self.call_tool(proc, "sc_book_state", {"book": "beta"})
        )
        self.assertTrue(payload["available"])
        self.assertEqual(payload["policy_version"], "pv-test")
        self.assertEqual(payload["company_revision"], 7)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["books"][0]["id"], "beta")
        self.assertEqual(payload["books"][0]["strategy_count"], 1)
        self.assertEqual(_SettingsHandler.seen_header, "1")

    # ── Q3 公司业务工具（纸面账户 / 风控 / 证据 / 审计）──────────
    def test_paper_account_state_returns_snapshot(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        _seed_company_db(db_path)
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        payload = self.payload(
            self.call_tool(proc, "sc_paper_account_state", {"book": "alpha"})
        )
        self.assertTrue(payload["available"], payload)
        self.assertEqual(payload["book"], "alpha")
        self.assertEqual(payload["db_path"], str(db_path))
        account = payload["account"]
        # 买 1000 股 @10.00：佣金 5.00（最低）+ 过户费 0.10 + 滑点 5.00
        self.assertAlmostEqual(account["cash"], 89989.90, places=2)
        self.assertEqual(account["cash_fen"], 8998990)
        self.assertAlmostEqual(account["market_value"], 10000.0, places=2)
        self.assertAlmostEqual(account["nav"], 99989.90, places=2)
        self.assertEqual(account["position_count"], 1)
        self.assertFalse(account["positions_truncated"])
        self.assertEqual(account["initial_capital"], 100000.0)
        self.assertTrue(account["updated_at"])
        position = account["positions"][0]
        self.assertEqual(position["code"], "600000")
        self.assertEqual(position["qty"], 1000)
        self.assertAlmostEqual(position["last_price"], 10.0, places=2)

    def test_paper_account_state_lists_all_accounts_without_book(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        _seed_company_db(db_path, book="alpha")
        _seed_company_db(db_path, book="beta", capital="50000", code="000001")
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        payload = self.payload(self.call_tool(proc, "sc_paper_account_state"))
        self.assertTrue(payload["available"], payload)
        self.assertIsNone(payload["book"])
        self.assertIsNone(payload["account"])
        self.assertEqual(payload["count"], 2)
        self.assertEqual(
            {item["book"] for item in payload["accounts"]}, {"alpha", "beta"}
        )
        for item in payload["accounts"]:
            self.assertNotIn("positions", item)  # 列表模式只给摘要

    def test_paper_account_state_unknown_book_returns_available_false(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        _seed_company_db(db_path)
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        payload = self.payload(
            self.call_tool(proc, "sc_paper_account_state", {"book": "ghost"})
        )
        self.assertFalse(payload["available"])
        self.assertEqual(payload["error_code"], "account_not_found")
        self.assertIn("纸面账户", payload["error"])

    def test_risk_report_returns_limits_levels_and_unpersisted_events(self) -> None:
        from backend.company import LEVELS, LIMIT_KEYS

        tmp = self.tempdir()
        db_path = tmp / "company.db"
        # 9000 股 @10.00，日终价 6.00 → 回撤约 36%（> 20% 限额）
        _seed_company_db(db_path, qty=9000, eod_price="6.00")
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        payload = self.payload(
            self.call_tool(proc, "sc_risk_report", {"book": "alpha"})
        )
        self.assertTrue(payload["available"], payload)
        self.assertEqual(payload["book"], "alpha")
        self.assertEqual(set(payload["limits"]), set(LIMIT_KEYS))
        self.assertEqual(set(payload["metrics"]), set(LIMIT_KEYS))
        self.assertEqual(set(payload["levels"]), set(LIMIT_KEYS))
        self.assertEqual(len(payload["checks"]), 4)
        self.assertGreater(payload["metrics"]["maxDrawdown"], 0.2)
        self.assertIn("maxDrawdown", payload["active_kinds"])
        self.assertFalse(payload["persisted"])
        self.assertTrue(payload["events"], payload)
        for event in payload["events"]:
            self.assertIn(event["level"], LEVELS)
            self.assertIn(event["kind"], LIMIT_KEYS)
        # 只读评估：risk_event 表不应被写入
        self.assertEqual(
            int(_company_scalar(db_path, "SELECT COUNT(*) FROM risk_event")), 0
        )

    def test_risk_report_without_book_lists_limit_summary(self) -> None:
        from backend.company import LIMIT_KEYS, CompanyDB, PaperAccount, RiskEngine

        tmp = self.tempdir()
        db_path = tmp / "company.db"
        _seed_company_db(db_path)
        db = CompanyDB(db_path)
        try:
            db.register_book("research", state="research", name="Research")
            RiskEngine(db, paper=PaperAccount(db, emit_events=False)).set_book_limits(
                "alpha", {"maxDrawdown": "0.05"}, actor="seed"
            )
        finally:
            db.close()

        proc = self.start({"SC_COMPANY_DB": str(db_path)})
        payload = self.payload(self.call_tool(proc, "sc_risk_report"))
        self.assertTrue(payload["available"], payload)
        self.assertIsNone(payload["book"])
        self.assertEqual(payload["count"], 2)
        books = {item["book"]: item for item in payload["books"]}
        self.assertEqual(set(books), {"alpha", "research"})
        for item in payload["books"]:
            self.assertEqual(set(item["limits"]), set(LIMIT_KEYS))
        self.assertAlmostEqual(books["alpha"]["limits"]["maxDrawdown"], 0.05)
        self.assertTrue(books["alpha"]["has_account"])
        self.assertFalse(books["research"]["has_account"])

    def test_evidence_record_missing_fields_returns_store_error(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        response = self.call_tool(
            proc, "sc_evidence_record", {"hypothesis": "h-needs-fields"}
        )
        result = response["result"]
        self.assertTrue(result["isError"], result)
        body = json.loads(result["content"][0]["text"])
        self.assertFalse(body["ok"])
        self.assertEqual(body["tool"], "sc_evidence_record")
        self.assertEqual(body["error"]["code"], "evidence_incomplete")
        self.assertIn("run_id", body["error"]["message"])
        self.assertEqual(
            set(body["error"]["detail"]["missing"]),
            {"run_id", "manifest_hash", "protocol_version"},
        )
        # 失败的写入不落库
        self.assertEqual(
            int(_company_scalar(db_path, "SELECT COUNT(*) FROM evidence")), 0
        )

    def test_evidence_record_then_list_roundtrip_and_idempotent(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        first = self.payload(
            self.call_tool(proc, "sc_evidence_record", dict(EVIDENCE_ARGS))
        )
        self.assertTrue(first["ok"])
        self.assertTrue(first["created"])
        self.assertFalse(first["idempotent"])
        entry = first["entry"]
        self.assertEqual(entry["hypothesis"], EVIDENCE_HYPOTHESIS)
        self.assertEqual(entry["state"], "accepted")
        self.assertEqual(entry["version"], 1)
        self.assertEqual(entry["summary"], EVIDENCE_SUMMARY)
        self.assertEqual(entry["manifest_hash"], "a" * 64)
        self.assertEqual(entry["actor"], "researcher")
        evidence_id = entry["evidence_id"]

        repeat = self.payload(
            self.call_tool(proc, "sc_evidence_record", dict(EVIDENCE_ARGS))
        )
        self.assertFalse(repeat["created"])
        self.assertTrue(repeat["idempotent"])
        self.assertEqual(repeat["entry"]["evidence_id"], evidence_id)

        listing = self.payload(
            self.call_tool(proc, "sc_evidence_list", {"state": "accepted"})
        )
        self.assertTrue(listing["available"])
        self.assertEqual(listing["count"], 1)
        self.assertEqual(listing["total"], 1)
        self.assertEqual(listing["entries"][0]["evidence_id"], evidence_id)

        # 内容不同且未撤回 → 冲突（先撤后改）
        conflict = self.call_tool(
            proc,
            "sc_evidence_record",
            dict(EVIDENCE_ARGS, summary="改过的摘要"),
        )
        self.assertTrue(conflict["result"]["isError"], conflict)
        conflict_body = json.loads(conflict["result"]["content"][0]["text"])
        self.assertEqual(conflict_body["error"]["code"], "evidence_conflict")

    def test_evidence_retract_is_idempotent_and_keeps_record(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        recorded = self.payload(
            self.call_tool(proc, "sc_evidence_record", dict(EVIDENCE_ARGS))
        )
        original = recorded["entry"]

        first = self.payload(
            self.call_tool(
                proc,
                "sc_evidence_retract",
                {
                    "hypothesis": EVIDENCE_HYPOTHESIS,
                    "reason": EVIDENCE_REASON,
                    "actor": "auditor",
                },
            )
        )
        self.assertTrue(first["ok"])
        self.assertFalse(first["already_retracted"])
        self.assertEqual(first["hypothesis"], EVIDENCE_HYPOTHESIS)
        entry = first["entry"]
        self.assertEqual(entry["state"], "retracted")
        self.assertEqual(entry["evidence_id"], original["evidence_id"])
        self.assertEqual(entry["created_at"], original["created_at"])
        self.assertEqual(entry["version"], original["version"])
        self.assertEqual(entry["retract_reason"], EVIDENCE_REASON)
        self.assertEqual(entry["retracted_by"], "auditor")
        self.assertTrue(entry["retracted_at"])

        second = self.payload(
            self.call_tool(
                proc,
                "sc_evidence_retract",
                {
                    "hypothesis": EVIDENCE_HYPOTHESIS,
                    "reason": "再次撤回（幂等）",
                    "actor": "auditor",
                },
            )
        )
        self.assertTrue(second["already_retracted"])
        self.assertTrue(second["idempotent"])
        self.assertEqual(second["entry"]["evidence_id"], original["evidence_id"])
        self.assertEqual(second["entry"]["retracted_at"], entry["retracted_at"])
        self.assertEqual(second["entry"]["retract_reason"], EVIDENCE_REASON)

        retracted = self.payload(
            self.call_tool(proc, "sc_evidence_list", {"state": "retracted"})
        )
        self.assertEqual(retracted["count"], 1)
        self.assertEqual(
            retracted["entries"][0]["evidence_id"], original["evidence_id"]
        )
        everything = self.payload(self.call_tool(proc, "sc_evidence_list"))
        self.assertEqual(everything["total"], 1)  # 原记录保留，未被删除

        # 撤回后允许记录新版本（“先撤后改”）
        new_version = self.payload(
            self.call_tool(
                proc,
                "sc_evidence_record",
                dict(EVIDENCE_ARGS, summary="修正前视后的摘要"),
            )
        )
        self.assertTrue(new_version["created"])
        self.assertEqual(new_version["entry"]["version"], 2)
        self.assertEqual(new_version["entry"]["state"], "accepted")

    def test_evidence_record_rejects_retracted_state(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        response = self.call_tool(
            proc, "sc_evidence_record", dict(EVIDENCE_ARGS, state="retracted")
        )
        self.assertEqual(response["error"]["code"], -32602, response)
        self.assertIn(
            "state", json.dumps(response["error"], ensure_ascii=False)
        )
        # 协议层拒绝发生在 handler 之前：不创建 company.db，也没有任何写入
        self.assertFalse(db_path.exists())

    def test_evidence_record_handler_rejects_retracted_state(self) -> None:
        """schema 之外的二道防线：直接调 handler 也不接受 retracted。"""
        from unittest import mock

        from backend.mcp_server import tools as tools_module

        tmp = self.tempdir()
        db_path = tmp / "company.db"
        with mock.patch.dict(os.environ, {"SC_COMPANY_DB": str(db_path)}):
            with self.assertRaises(tools_module.ToolError) as context:
                tools_module.sc_evidence_record(
                    {"hypothesis": "h-x", "state": "retracted"}
                )
        self.assertEqual(context.exception.code, "invalid_argument")
        self.assertEqual(context.exception.as_payload()["ok"], False)
        self.assertFalse(db_path.exists())

    def test_audit_list_contains_write_actions_without_raw_payload(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        self.payload(
            self.call_tool(proc, "sc_evidence_record", dict(EVIDENCE_ARGS))
        )
        self.payload(
            self.call_tool(
                proc,
                "sc_evidence_retract",
                {"hypothesis": EVIDENCE_HYPOTHESIS, "reason": EVIDENCE_REASON},
            )
        )

        payload = self.payload(self.call_tool(proc, "sc_audit_list", {"limit": 100}))
        self.assertTrue(payload["available"], payload)
        self.assertTrue(payload["chain"]["ok"], payload["chain"])
        actions = [entry["action"] for entry in payload["entries"]]
        self.assertIn("evidence_recorded", actions)
        self.assertIn("evidence_retracted", actions)
        self.assertEqual(payload["count"], payload["total"])
        for entry in payload["entries"]:
            self.assertRegex(entry["payload_sha256"], r"^[0-9a-f]{64}$")
            self.assertGreater(entry["payload_bytes"], 0)
            self.assertNotIn("payload", entry)  # 只有摘要，没有 payload 原文
        text = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn(EVIDENCE_SUMMARY, text)
        self.assertNotIn(EVIDENCE_REASON, text)

    def test_company_read_tools_missing_db_do_not_create_files(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "not_created" / "company.db"
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        calls = (
            ("sc_paper_account_state", {"book": "alpha"}),
            ("sc_risk_report", {}),
            ("sc_evidence_list", {}),
            ("sc_audit_list", {}),
        )
        for name, arguments in calls:
            payload = self.payload(self.call_tool(proc, name, arguments))
            self.assertFalse(payload["available"], (name, payload))
            self.assertEqual(payload["error_code"], "company_db_missing", name)
            self.assertIn("不存在", payload["error"], name)
        # 只读工具绝不创建 DB 或目录
        self.assertFalse(db_path.exists())
        self.assertFalse(db_path.parent.exists())

    def test_company_db_env_override_used_by_subprocess(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "custom_company.db"
        _seed_company_db(db_path)
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        payload = self.payload(
            self.call_tool(proc, "sc_paper_account_state", {"book": "alpha"})
        )
        self.assertTrue(payload["available"], payload)
        self.assertEqual(payload["db_path"], str(db_path))
        self.assertEqual(payload["account"]["cash_fen"], 8998990)
        self.assertEqual(
            int(_company_scalar(db_path, "SELECT COUNT(*) FROM account")), 1
        )

    def test_company_tool_arguments_are_validated(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        cases = (
            ("sc_evidence_list", {"limit": 0}),
            ("sc_evidence_list", {"limit": 201}),
            ("sc_evidence_list", {"state": "bogus"}),
            ("sc_evidence_list", {"unknown": 1}),
            ("sc_audit_list", {"limit": 501}),
            ("sc_paper_account_state", {"book": ""}),
            ("sc_evidence_retract", {"hypothesis": "h-only"}),
        )
        for name, arguments in cases:
            response = self.call_tool(proc, name, arguments)
            self.assertEqual(
                response["error"]["code"], -32602, (name, arguments, response)
            )
        # 参数校验失败发生在 handler 之前：不创建 DB
        self.assertFalse(db_path.exists())

    # ── Q4 live 订单意向（只能提交/查看，不能批准）──────────────
    def test_live_order_intent_submit_creates_pending_only(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        _seed_q4_company_db(db_path)
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        payload = self.payload(
            self.call_tool(proc, "sc_live_order_intent_submit", dict(LIVE_SUBMIT_ARGS))
        )
        self.assertTrue(payload["ok"], payload)
        self.assertEqual(payload["tool"], "sc_live_order_intent_submit")
        self.assertEqual(payload["db_path"], str(db_path))
        self.assertEqual(payload["status"], "pending")
        self.assertTrue(payload["pending_only"])
        self.assertFalse(payload["approved"])
        self.assertFalse(payload["executed"])
        self.assertFalse(payload["boundary"]["mcp_can_approve"])
        self.assertFalse(payload["boundary"]["mcp_can_execute"])

        intent = payload["intent"]
        self.assertEqual(intent["status"], "pending")
        self.assertEqual(intent["book"], Q4_LIVE_BOOK)
        self.assertEqual(intent["code"], "600000")
        self.assertEqual(intent["side"], "buy")
        self.assertEqual(intent["qty"], 200)
        self.assertAlmostEqual(intent["price"], 10.50, places=2)
        self.assertEqual(intent["price_fen"], 1050)
        self.assertAlmostEqual(intent["notional"], 2100.0, places=2)
        self.assertEqual(intent["requested_by"], "pm")
        self.assertEqual(intent["evidence_refs"], ["evidence:h-momentum-20d"])
        self.assertIsNone(intent["decided_by"])
        self.assertIsNone(intent["decided_by_kind"])
        self.assertIsNone(intent["decided_at"])
        self.assertIsNone(intent["approved_order_ref"])
        self.assertEqual(payload["counts"]["pending"], 1)
        self.assertEqual(payload["counts"]["unauthorized"], 0)

        # 只落 live_intent：没有纸面意向/成交（MCP 也没有任何执行能力）
        self.assertEqual(
            int(_company_scalar(db_path, "SELECT COUNT(*) FROM live_intent")), 1
        )
        self.assertEqual(
            int(_company_scalar(db_path, "SELECT COUNT(*) FROM order_intent")), 0
        )
        self.assertEqual(int(_company_scalar(db_path, "SELECT COUNT(*) FROM fill")), 0)
        # 审计由 company 层在同一事务内写入
        self.assertEqual(
            int(
                _company_scalar(
                    db_path,
                    "SELECT COUNT(*) FROM audit WHERE action='live_intent_submitted'",
                )
            ),
            1,
        )

    def test_live_order_intent_submit_is_idempotent_by_key(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        _seed_q4_company_db(db_path)
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        first = self.payload(
            self.call_tool(proc, "sc_live_order_intent_submit", dict(LIVE_SUBMIT_ARGS))
        )
        second = self.payload(
            self.call_tool(proc, "sc_live_order_intent_submit", dict(LIVE_SUBMIT_ARGS))
        )
        self.assertEqual(second["intent"]["intent_id"], first["intent"]["intent_id"])
        self.assertEqual(second["status"], "pending")
        self.assertEqual(second["counts"]["total"], 1)
        self.assertEqual(
            int(_company_scalar(db_path, "SELECT COUNT(*) FROM live_intent")), 1
        )

    def test_live_order_intent_submit_non_live_book_returns_is_error(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        _seed_q4_company_db(db_path)
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        body = self.error_payload(
            self.call_tool(
                proc,
                "sc_live_order_intent_submit",
                dict(LIVE_SUBMIT_ARGS, book=Q4_PAPER_BOOK),
            )
        )
        # 对外码与 Flask API 一致；company 层原始码留在 detail
        self.assertEqual(body["error"]["code"], "company_book_not_live")
        self.assertEqual(body["error"]["detail"]["company_code"], "book_not_live")
        self.assertEqual(body["error"]["detail"]["book"], Q4_PAPER_BOOK)
        self.assertEqual(body["tool"], "sc_live_order_intent_submit")
        self.assertIn("live", body["error"]["message"])
        self.assertEqual(
            int(_company_scalar(db_path, "SELECT COUNT(*) FROM live_intent")), 0
        )

    def test_live_order_intent_submit_rejects_non_lot_qty(self) -> None:
        """schema 只校验 100 的下限；100 整数倍由 company 层拒绝并返回稳定错误码。"""
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        _seed_q4_company_db(db_path)
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        body = self.error_payload(
            self.call_tool(
                proc, "sc_live_order_intent_submit", dict(LIVE_SUBMIT_ARGS, qty=150)
            )
        )
        self.assertEqual(body["error"]["code"], "invalid_argument")
        self.assertEqual(body["error"]["detail"]["field"], "qty")
        self.assertEqual(
            int(_company_scalar(db_path, "SELECT COUNT(*) FROM live_intent")), 0
        )

    def test_live_order_intent_submit_requires_approved_committee_ref(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        _seed_q4_company_db(db_path)
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        body = self.error_payload(
            self.call_tool(
                proc,
                "sc_live_order_intent_submit",
                dict(
                    LIVE_SUBMIT_ARGS,
                    idempotency_key="li-mcp-ref-missing",
                    evidence_refs=["committee:cd-missing"],
                ),
            )
        )
        self.assertEqual(body["error"]["code"], "committee_not_approved")
        self.assertEqual(body["error"]["detail"]["decision_id"], "cd-missing")
        self.assertEqual(
            int(_company_scalar(db_path, "SELECT COUNT(*) FROM live_intent")), 0
        )

    def test_live_intent_list_get_and_kpi_readable(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        _seed_q4_company_db(db_path)
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        first = self.payload(
            self.call_tool(proc, "sc_live_order_intent_submit", dict(LIVE_SUBMIT_ARGS))
        )
        self.payload(
            self.call_tool(
                proc,
                "sc_live_order_intent_submit",
                dict(
                    LIVE_SUBMIT_ARGS,
                    idempotency_key="li-mcp-test-2",
                    side="sell",
                    code="600000",
                ),
            )
        )
        first_id = first["intent"]["intent_id"]

        listing = self.payload(
            self.call_tool(
                proc, "sc_live_order_intent_list", {"status": "pending", "limit": 10}
            )
        )
        self.assertTrue(listing["available"], listing)
        self.assertEqual(listing["count"], 2)
        self.assertEqual(listing["total"], 2)
        self.assertEqual(listing["counts"]["pending"], 2)
        self.assertEqual(listing["unauthorized_executions"], 0)
        self.assertTrue(listing["invariant"]["ok"])
        self.assertEqual(listing["invariant"]["must_equal"], 0)
        intent_ids = {item["intent_id"] for item in listing["intents"]}
        self.assertEqual(len(intent_ids), 2)
        self.assertIn(first_id, intent_ids)

        by_book = self.payload(
            self.call_tool(proc, "sc_live_order_intent_list", {"book": Q4_LIVE_BOOK})
        )
        self.assertEqual(by_book["count"], 2)
        empty = self.payload(
            self.call_tool(proc, "sc_live_order_intent_list", {"book": "ghost"})
        )
        self.assertTrue(empty["available"])
        self.assertEqual(empty["count"], 0)

        single = self.payload(
            self.call_tool(proc, "sc_live_order_intent_get", {"intent_id": first_id})
        )
        self.assertTrue(single["available"], single)
        self.assertEqual(single["intent"]["intent_id"], first_id)
        self.assertEqual(single["intent"]["status"], "pending")
        self.assertEqual(single["intent_id"], first_id)

        kpi = self.payload(self.call_tool(proc, "sc_live_intent_kpi"))
        self.assertTrue(kpi["available"], kpi)
        self.assertEqual(kpi["counts"]["pending"], 2)
        self.assertEqual(kpi["by_status"]["recorded_executed"], 0)
        self.assertEqual(kpi["unauthorized_executions"], 0)
        self.assertTrue(kpi["invariant"]["ok"])

    def test_live_intent_get_missing_returns_available_false(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        _seed_q4_company_db(db_path)
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        payload = self.payload(
            self.call_tool(
                proc, "sc_live_order_intent_get", {"intent_id": "li-does-not-exist"}
            )
        )
        self.assertFalse(payload["available"], payload)
        self.assertEqual(payload["error_code"], "live_intent_not_found")
        self.assertIn("live", payload["error"])

    def test_no_live_approval_or_execution_tool_exists(self) -> None:
        """L5 硬门槛：MCP 不提供任何 approve/reject/execute live intent 的入口。"""
        proc = self.start()
        tools = proc.request(2, "tools/list")["result"]["tools"]
        names = {tool["name"] for tool in tools}

        forbidden = r"(approve|reject|execut|record_execution|broker|order_submit)"
        for name in sorted(names):
            self.assertNotRegex(name, forbidden, name)

        self.assertEqual(
            {name for name in names if name.startswith("sc_live")},
            {
                "sc_live_order_intent_submit",
                "sc_live_order_intent_list",
                "sc_live_order_intent_get",
                "sc_live_intent_kpi",
            },
        )
        # 典型的“隐藏审批入口”调用必须是未知工具：协议层 -32602，而不是静默成功
        for tool_name in (
            "sc_live_order_intent_approve",
            "sc_live_order_intent_reject",
            "sc_live_order_intent_execute",
            "sc_live_execution_record",
        ):
            response = self.call_tool(proc, tool_name, {"intent_id": "li-x"})
            self.assertEqual(
                response["error"]["code"], -32602, (tool_name, response)
            )
            self.assertNotIn("result", response, response)

    # ── Q4 投委会（投票/查看/收口）──────────────────────────────
    def test_committee_majority_open_vote_get_finalize(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        _seed_q4_company_db(db_path)
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        opened = self.payload(
            self.call_tool(
                proc, "sc_committee_decision_open", dict(COMMITTEE_OPEN_ARGS)
            )
        )
        self.assertTrue(opened["ok"], opened)
        decision = opened["decision"]
        decision_id = decision["decision_id"]
        self.assertTrue(decision_id.startswith("cd-"))
        self.assertEqual(decision["status"], "open")
        self.assertIsNone(decision["result"])
        self.assertEqual(decision["rule"], "majority")
        self.assertEqual(decision["book"], Q4_LIVE_BOOK)
        self.assertEqual(
            [member["member_id"] for member in decision["members"]],
            ["pm", "risk", "quant"],
        )
        self.assertEqual(decision["members"][0]["role"], "chair")
        self.assertEqual(opened["next"], "vote")
        self.assertEqual(opened["summary"]["tally"]["quorum_required"], 2)
        self.assertEqual(opened["summary"]["absent"], ["pm", "risk", "quant"])

        last = None
        for member_id, vote, rationale in (
            ("pm", "approve", "信号成立"),
            ("risk", "reject", "集中度超限"),
            ("quant", "approve", ""),
        ):
            last = self.payload(
                self.call_tool(
                    proc,
                    "sc_committee_vote",
                    {
                        "decision_id": decision_id,
                        "member_id": member_id,
                        "vote": vote,
                        "rationale": rationale,
                    },
                )
            )
            self.assertTrue(last["ok"], last)
            self.assertEqual(last["vote"]["member_id"], member_id)
            self.assertEqual(last["vote"]["vote"], vote)
            self.assertEqual(last["vote"]["decision_id"], decision_id)
        assert last is not None
        self.assertEqual(last["summary"]["tally"]["approve"], 2)
        self.assertEqual(last["summary"]["tally"]["reject"], 1)
        self.assertEqual(last["next"], "finalize")

        got = self.payload(
            self.call_tool(
                proc, "sc_committee_decision_get", {"decision_id": decision_id}
            )
        )
        self.assertTrue(got["available"], got)
        self.assertEqual(got["decision"]["decision_id"], decision_id)
        self.assertEqual(got["vote_count"], 3)
        self.assertEqual(len(got["votes"]), 3)
        self.assertEqual(got["summary"]["tally"]["approve"], 2)
        self.assertTrue(got["summary"]["tally"]["quorum_ok"])
        self.assertEqual(got["summary"]["absent"], [])
        self.assertEqual(got["summary"]["next"], "finalize")
        self.assertEqual(got["decision"]["status"], "open")

        finalized = self.payload(
            self.call_tool(
                proc,
                "sc_committee_decision_finalize",
                {
                    "decision_id": decision_id,
                    "actor": "mcp-agent",
                    "actor_kind": "system",
                },
            )
        )
        self.assertTrue(finalized["ok"], finalized)
        self.assertEqual(finalized["result"], "approve")
        self.assertEqual(finalized["decision"]["status"], "decided")
        self.assertEqual(finalized["decision"]["result"], "approve")
        self.assertFalse(finalized["already_decided"])
        self.assertFalse(finalized["human_signed"])  # majority 不要求人类签署
        self.assertEqual(finalized["summary"]["next"], "closed")
        self.assertEqual(
            len(finalized["decision"]["dissent"]), 1
        )  # reject 的分歧留痕
        self.assertEqual(finalized["decision"]["dissent"][0]["member_id"], "risk")

        # finalize 幂等：不重算、不重复审计
        repeat = self.payload(
            self.call_tool(
                proc,
                "sc_committee_decision_finalize",
                {
                    "decision_id": decision_id,
                    "actor": "mcp-agent",
                    "actor_kind": "system",
                },
            )
        )
        self.assertTrue(repeat["already_decided"])
        self.assertEqual(repeat["decision"]["result"], "approve")
        self.assertEqual(
            int(
                _company_scalar(
                    db_path,
                    "SELECT COUNT(*) FROM audit WHERE action='committee_finalized'",
                )
            ),
            1,
        )

        # 已 approve 的投委会决策可作为 live 意向的 evidence_refs
        intent = self.payload(
            self.call_tool(
                proc,
                "sc_live_order_intent_submit",
                dict(
                    LIVE_SUBMIT_ARGS,
                    idempotency_key="li-mcp-after-committee",
                    evidence_refs=[f"committee:{decision_id}"],
                ),
            )
        )
        self.assertEqual(intent["status"], "pending")
        self.assertEqual(
            intent["intent"]["evidence_refs"], [f"committee:{decision_id}"]
        )
        self.assertIsNone(intent["intent"]["decided_by"])

    def test_committee_chair_finalize_requires_human(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        _seed_q4_company_db(db_path)
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        opened = self.payload(
            self.call_tool(
                proc,
                "sc_committee_decision_open",
                {
                    "topic": "chair 规则议题（MCP 单测）",
                    "members": [{"member_id": "pm", "role": "chair"}],
                    "book": Q4_LIVE_BOOK,
                    "rule": "chair",
                    "actor": "pm",
                },
            )
        )
        decision_id = opened["decision"]["decision_id"]
        self.assertEqual(opened["decision"]["rule"], "chair")
        self.payload(
            self.call_tool(
                proc,
                "sc_committee_vote",
                {
                    "decision_id": decision_id,
                    "member_id": "pm",
                    "vote": "approve",
                    "rationale": "同意",
                },
            )
        )

        body = self.error_payload(
            self.call_tool(
                proc,
                "sc_committee_decision_finalize",
                {
                    "decision_id": decision_id,
                    "actor": "mcp-agent",
                    "actor_kind": "system",
                },
            )
        )
        self.assertEqual(body["error"]["code"], "human_required")
        self.assertEqual(body["error"]["detail"]["actor_kind"], "system")
        self.assertEqual(
            _company_scalar(
                db_path,
                f"SELECT status FROM committee_decision WHERE decision_id='{decision_id}'",
            ),
            "open",
        )
        self.assertEqual(
            int(
                _company_scalar(
                    db_path,
                    "SELECT COUNT(*) FROM audit WHERE action='committee_finalized'",
                )
            ),
            0,
        )

        human = self.payload(
            self.call_tool(
                proc,
                "sc_committee_decision_finalize",
                {
                    "decision_id": decision_id,
                    "actor": "alice",
                    "actor_kind": "human",
                },
            )
        )
        self.assertTrue(human["ok"], human)
        self.assertEqual(human["result"], "approve")
        self.assertTrue(human["human_signed"])
        self.assertEqual(human["decision"]["status"], "decided")
        self.assertEqual(human["decision"]["chair_actor"], "alice")

    def test_committee_vote_non_member_and_duplicate_are_errors(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        _seed_q4_company_db(db_path)
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        opened = self.payload(
            self.call_tool(
                proc,
                "sc_committee_decision_open",
                {
                    "topic": "非成员投票（MCP 单测）",
                    "members": ["pm", "risk"],
                    "rule": "majority",
                    "actor": "pm",
                },
            )
        )
        decision_id = opened["decision"]["decision_id"]
        self.assertEqual(opened["decision"]["book"], "")

        body = self.error_payload(
            self.call_tool(
                proc,
                "sc_committee_vote",
                {
                    "decision_id": decision_id,
                    "member_id": "ghost",
                    "vote": "approve",
                    "rationale": "x",
                },
            )
        )
        self.assertEqual(body["error"]["code"], "not_committee_member")
        self.assertEqual(body["error"]["detail"]["member_id"], "ghost")
        self.assertEqual(
            int(_company_scalar(db_path, "SELECT COUNT(*) FROM committee_vote")), 0
        )

        first = self.payload(
            self.call_tool(
                proc,
                "sc_committee_vote",
                {
                    "decision_id": decision_id,
                    "member_id": "pm",
                    "vote": "reject",
                    "rationale": "风控否决",
                },
            )
        )
        self.assertTrue(first["ok"], first)
        self.assertEqual(first["vote"]["vote"], "reject")

        duplicate = self.error_payload(
            self.call_tool(
                proc,
                "sc_committee_vote",
                {
                    "decision_id": decision_id,
                    "member_id": "pm",
                    "vote": "approve",
                    "rationale": "改票",
                },
            )
        )
        self.assertEqual(duplicate["error"]["code"], "duplicate_vote")
        self.assertEqual(
            int(_company_scalar(db_path, "SELECT COUNT(*) FROM committee_vote")), 1
        )
        self.assertEqual(
            int(
                _company_scalar(
                    db_path,
                    "SELECT COUNT(*) FROM audit WHERE action='committee_vote_cast'",
                )
            ),
            1,
        )

    def test_committee_decision_get_missing_returns_available_false(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        _seed_q4_company_db(db_path)
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        payload = self.payload(
            self.call_tool(
                proc, "sc_committee_decision_get", {"decision_id": "cd-does-not-exist"}
            )
        )
        self.assertFalse(payload["available"], payload)
        self.assertEqual(payload["error_code"], "committee_not_found")
        self.assertIn("投委会", payload["error"])

    # ── Q4 影子实盘状态（只读）──────────────────────────────────
    def test_shadow_status_returns_runs_summary_and_nav_series(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        _seed_q4_company_db(db_path)
        kline_path = _build_kline(tmp / "kline.db")
        _seed_shadow_run(db_path, kline_path)
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        payload = self.payload(
            self.call_tool(proc, "sc_shadow_status", {"book": Q4_SHADOW_BOOK})
        )
        self.assertTrue(payload["available"], payload)
        self.assertEqual(payload["book"], Q4_SHADOW_BOOK)
        self.assertEqual(payload["count"], 1)
        run = payload["runs"][0]
        self.assertEqual(run["book"], Q4_SHADOW_BOOK)
        self.assertEqual(run["trade_date"], "2026-11-02")
        self.assertEqual(run["status"], "ok")
        self.assertGreater(run["nav"], 0)
        self.assertEqual(run["fills_count"], 1)
        self.assertAlmostEqual(run["prices"]["600000"], 10.0, places=2)
        self.assertEqual(payload["summary"]["ok_count"], 1)
        self.assertEqual(payload["summary"]["failed_count"], 0)
        self.assertEqual(payload["summary"]["latest"]["trade_date"], "2026-11-02")
        self.assertEqual(len(payload["nav_series"]), 1)
        self.assertEqual(payload["nav_series"][0]["trade_date"], "2026-11-02")
        self.assertAlmostEqual(
            payload["nav_series"][0]["nav"], run["nav"], places=2
        )
        self.assertEqual(payload["books"], [Q4_SHADOW_BOOK])

        listing = self.payload(self.call_tool(proc, "sc_shadow_status", {"limit": 10}))
        self.assertTrue(listing["available"], listing)
        self.assertIsNone(listing["book"])
        self.assertEqual(listing["books"], [Q4_SHADOW_BOOK])
        self.assertEqual(listing["book_count"], 1)
        self.assertEqual(listing["count"], 1)
        self.assertNotIn("nav_series", listing)  # 未指定 book 不返回 NAV 序列
        self.assertEqual(listing["summary"]["ok_count"], 1)
        self.assertEqual(listing["summary"]["latest"]["trade_date"], "2026-11-02")

        # 只读：不新增运行、不改账本
        self.assertEqual(
            int(_company_scalar(db_path, "SELECT COUNT(*) FROM shadow_run")), 1
        )

    # ── Q4 只读/参数边界 ────────────────────────────────────────
    def test_q4_read_tools_missing_db_do_not_create_files(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "not_created" / "company.db"
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        calls = (
            ("sc_live_order_intent_list", {}),
            ("sc_live_order_intent_get", {"intent_id": "li-x"}),
            ("sc_live_intent_kpi", {}),
            ("sc_committee_decision_get", {"decision_id": "cd-x"}),
            ("sc_shadow_status", {}),
        )
        for name, arguments in calls:
            payload = self.payload(self.call_tool(proc, name, arguments))
            self.assertFalse(payload["available"], (name, payload))
            self.assertEqual(payload["error_code"], "company_db_missing", name)
            self.assertIn("不存在", payload["error"], name)
        self.assertFalse(db_path.exists())
        self.assertFalse(db_path.parent.exists())

    def test_q4_tool_arguments_are_validated(self) -> None:
        tmp = self.tempdir()
        db_path = tmp / "company.db"
        proc = self.start({"SC_COMPANY_DB": str(db_path)})

        cases = (
            ("sc_live_order_intent_submit", dict(LIVE_SUBMIT_ARGS, side="short")),
            ("sc_live_order_intent_submit", dict(LIVE_SUBMIT_ARGS, qty=0)),
            ("sc_live_order_intent_submit", {"book": Q4_LIVE_BOOK}),
            ("sc_live_order_intent_list", {"status": "bogus"}),
            ("sc_live_order_intent_list", {"limit": 0}),
            ("sc_live_order_intent_get", {}),
            ("sc_live_intent_kpi", {"unknown": 1}),
            (
                "sc_committee_decision_open",
                {"topic": "x", "members": "pm", "actor": "pm"},
            ),
            (
                "sc_committee_decision_open",
                {"topic": "", "members": ["pm"], "actor": "pm"},
            ),
            (
                "sc_committee_vote",
                {
                    "decision_id": "cd-1",
                    "member_id": "pm",
                    "vote": "maybe",
                    "rationale": "x",
                },
            ),
            (
                "sc_committee_decision_finalize",
                {"decision_id": "cd-1", "actor": "a", "actor_kind": "robot"},
            ),
            ("sc_shadow_status", {"limit": 201}),
        )
        for name, arguments in cases:
            response = self.call_tool(proc, name, arguments)
            self.assertEqual(
                response["error"]["code"], -32602, (name, arguments, response)
            )
        # 参数校验失败发生在 handler 之前：不创建 company.db
        self.assertFalse(db_path.exists())

    # ── stdout 纪律 / EOF ────────────────────────────────────────
    def test_stdout_contains_only_jsonrpc_and_eof_exits_zero(self) -> None:
        proc = self.start()
        proc.request(2, "tools/list")
        returncode = proc.stop()
        self.assertEqual(returncode, 0)
        self.assertTrue(proc.stdout_lines)
        for line in proc.stdout_lines:
            parsed = json.loads(line)
            self.assertEqual(parsed.get("jsonrpc"), "2.0")


if __name__ == "__main__":
    unittest.main(verbosity=2)
