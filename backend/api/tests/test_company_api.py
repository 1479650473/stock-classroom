# -*- coding: utf-8 -*-
"""company 蓝图的接口测试（Flask test client，临时 DB，绝不碰 data/company.db）。

运行::

    cd D:\\小光工作区\\projects\\stock-classroom
    C:\\Python314\\python.exe -m unittest backend.api.tests.test_company_api -v

约定：

- 每个用例一个临时 DB，测试侧用 ``CompanyDB`` 初始化（模拟"初始化命令"）；
  蓝图自身只打开已初始化的库，请求里绝不建库。
- 业务断言只查 HTTP 契约与"company 层已保证"的行为（幂等/审计/风控/人审），
  不重算费用公式。
- Q4 用例（``CompanyQ4ApiTest``）另把 ``SC_KLINE_DB`` 指向临时小行情库，
  **绝不碰** ``data/kline.db`` 真库；其夹具的 ``PaperAccount`` 用
  ``emit_events=False``，inbox 契约只在 ``backend.company.tests.test_q4`` 覆盖。
"""
from __future__ import annotations

import logging
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from flask import Flask

from backend.api.blueprints import company as bp_module
from backend.company import (
    KLINE_ENV,
    LIMIT_KEYS,
    SCHEMA_VERSION,
    Committee,
    CompanyDB,
    EvidenceStore,
    LiveIntentBook,
    PaperAccount,
    RiskEngine,
)

MANIFEST = "a" * 64
#: 影子实盘测试用的小行情库（表名/日期格式与真实库一致：TEXT 'YYYYMMDD'）。
KLINE_DDL = (
    "CREATE TABLE kline_2026 (code TEXT, date TEXT, open REAL, high REAL, low REAL, "
    "close REAL, volume INTEGER, amount REAL, turnover REAL DEFAULT 0, "
    "PRIMARY KEY (code, date))"
)
KLINE_ROWS = [
    ("600000", "20261102", 10.00),
    ("600000", "20261103", 11.00),
]


def evidence_payload(hypothesis: str = "h-1", **overrides) -> dict:
    payload = {
        "hypothesis": hypothesis,
        "strategy": "mom-v1",
        "run_id": "wb-20261103-000000-deadbeef",
        "state": "accepted",
        "summary": "20 日动量在中证 500 上有效",
        "protocol_version": "wb-proto-v0",
        "metric_definition_version": "wb-metrics-v0",
        "manifest_hash": MANIFEST,
        "limitations": "未覆盖 2024 年后",
        "actor": "researcher",
    }
    payload.update(overrides)
    return payload


class CompanyApiTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="company-api-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db_path = self.root / "company.db"

        self.previous_env = os.environ.get(bp_module.DB_ENV)
        os.environ[bp_module.DB_ENV] = str(self.db_path)
        self.addCleanup(self._restore_env)

        # 测试侧初始化库（等价于生产里的初始化命令）；请求路径不会建库。
        self.conn = CompanyDB(self.db_path, inbox_dir=self.root / "inbox")
        self.addCleanup(self.conn.close)
        self.addCleanup(bp_module._reset_db_for_tests)

        self.paper = PaperAccount(self.conn)
        self.risk = RiskEngine(self.conn, paper=self.paper)
        self.evidence = EvidenceStore(self.conn)

        self.app = Flask(__name__)
        self.app.config.update(TESTING=True)
        self.app.register_blueprint(bp_module.bp)
        self.client = self.app.test_client()
        # 人类决定必须走桌面通道（X-Company-Channel: desktop）；测试默认带上，
        # 专门的用例用不带该头的 client 验证拒绝。
        self.client.environ_base["HTTP_X_COMPANY_CHANNEL"] = "desktop"

    def _restore_env(self) -> None:
        if self.previous_env is None:
            os.environ.pop(bp_module.DB_ENV, None)
        else:
            os.environ[bp_module.DB_ENV] = self.previous_env

    # ── 小工具 ──
    def post_intent(self, **overrides):
        payload = {
            "book": "alpha",
            "code": "600000",
            "side": "buy",
            "qty": 1000,
            "price": "10.00",
            "idempotency_key": "pm-1",
            "actor": "pm",
        }
        payload.update(overrides)
        return self.client.post("/api/company/paper/intent", json=payload)

    def submit_and_fill(self, **overrides) -> dict:
        intent = self.post_intent(**overrides).get_json()["data"]["intent"]
        response = self.client.post(
            "/api/company/paper/fill",
            json={"intent_id": intent["intent_id"], "fill_price": "10.00", "actor": "broker"},
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        return intent

    # ── 1. overview ──
    def test_overview_empty_is_empty_books_not_500(self) -> None:
        response = self.client.get("/api/company/overview")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["code"], 0)
        data = body["data"]
        self.assertEqual(data["books"], [])
        self.assertEqual(data["evidence"]["total"], 0)
        self.assertEqual(
            data["evidence"]["by_state"],
            {"accepted": 0, "rejected": 0, "pending": 0, "retracted": 0},
        )
        self.assertEqual(data["audit_count"], 0)

    def test_overview_reports_money_evidence_and_audit_count(self) -> None:
        self.paper.open_account("alpha", "100000")
        self.submit_and_fill()
        self.conn.register_book("lab", state="research", name="研究簿")
        self.evidence.record(evidence_payload())

        data = self.client.get("/api/company/overview").get_json()["data"]
        self.assertEqual([book["id"] for book in data["books"]], ["alpha", "lab"])
        alpha = data["books"][0]
        self.assertEqual(alpha["state"], "paper")
        self.assertEqual(alpha["capital"], 100000.0)
        self.assertEqual(alpha["limits"], {})
        self.assertAlmostEqual(alpha["cash"], 89989.90, places=2)
        self.assertAlmostEqual(alpha["nav"], 99989.90, places=2)
        # 只注册未开户的簿：cash/nav 用 null 表示"未开户"，不是 0
        lab = data["books"][1]
        self.assertIsNone(lab["cash"])
        self.assertIsNone(lab["nav"])
        self.assertEqual(data["evidence"], {"total": 1, "by_state": {
            "accepted": 1, "rejected": 0, "pending": 0, "retracted": 0}})
        self.assertGreaterEqual(data["audit_count"], 3)

    # ── 2. account ──
    def test_account_unknown_book_returns_404(self) -> None:
        response = self.client.get("/api/company/account?book=ghost")
        self.assertEqual(response.status_code, 404)
        body = response.get_json()
        self.assertIsNone(body["data"])
        self.assertEqual(body["error"]["code"], "company_book_not_found")

    def test_account_requires_book_param(self) -> None:
        response = self.client.get("/api/company/account")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "company_invalid_argument")

    def test_account_snapshot_after_fill(self) -> None:
        self.paper.open_account("alpha", "100000")
        self.submit_and_fill()
        response = self.client.get("/api/company/account?book=alpha")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["book"], "alpha")
        self.assertAlmostEqual(data["cash"], 89989.90, places=2)
        self.assertAlmostEqual(data["nav"], 99989.90, places=2)
        self.assertEqual(len(data["positions"]), 1)
        self.assertEqual(data["positions"][0]["code"], "600000")
        self.assertEqual(data["positions"][0]["qty"], 1000)
        self.assertAlmostEqual(
            data["nav"], data["cash"] + data["positions"][0]["market_value"], places=2
        )
        self.assertTrue(data["updated_at"])

    def test_account_registered_without_account_returns_404(self) -> None:
        self.conn.register_book("lab", state="research")
        response = self.client.get("/api/company/account?book=lab")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json()["error"]["code"], "company_account_not_found")

    # ── 3. risk ──
    def test_risk_returns_limits_and_events(self) -> None:
        self.paper.open_account("alpha", "100000")
        self.submit_and_fill()
        self.risk.set_book_limits("alpha", {"maxExposure": "0.01"})
        self.assertTrue(self.risk.evaluate("alpha"))  # 至少一条 breach/critical

        response = self.client.get("/api/company/risk?book=alpha")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["scope"], "book")
        self.assertEqual(data["book"], "alpha")
        self.assertEqual(set(data["limits"]), set(LIMIT_KEYS))
        self.assertAlmostEqual(data["limits"]["maxExposure"], 0.01)
        self.assertGreaterEqual(len(data["events"]), 1)
        event = data["events"][0]
        self.assertEqual(event["kind"], "maxExposure")
        self.assertEqual(event["level"], "critical")
        self.assertIn("risk_event_id", event)

    def test_risk_without_book_summarises_all_books(self) -> None:
        self.paper.open_account("alpha", "100000")
        self.paper.open_account("beta", "50000")
        data = self.client.get("/api/company/risk").get_json()["data"]
        self.assertEqual(data["scope"], "all")
        self.assertEqual(set(data["limits"]), {"alpha", "beta"})
        for book_limits in data["limits"].values():
            self.assertEqual(set(book_limits), set(LIMIT_KEYS))
            self.assertAlmostEqual(book_limits["maxDrawdown"], 0.20)
        self.assertIsInstance(data["events"], list)

    def test_risk_unknown_book_returns_404(self) -> None:
        response = self.client.get("/api/company/risk?book=ghost")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json()["error"]["code"], "company_book_not_found")

    # ── 4/5/6. evidence ──
    def test_evidence_record_list_retract_idempotent(self) -> None:
        response = self.client.post("/api/company/evidence", json=evidence_payload("h-1"))
        self.assertEqual(response.status_code, 200)
        recorded = response.get_json()["data"]
        self.assertEqual(recorded["evidence"]["state"], "accepted")
        self.assertEqual(recorded["evidence"]["version"], 1)
        self.assertFalse(recorded["duplicate"])
        self.assertIsNotNone(recorded["audit_id"])

        listed = self.client.get("/api/company/evidence").get_json()["data"]
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["items"][0]["hypothesis"], "h-1")

        retract = self.client.post(
            "/api/company/evidence/h-1/retract", json={"reason": "口径错误", "actor": "auditor"}
        )
        self.assertEqual(retract.status_code, 200)
        retracted = retract.get_json()["data"]
        self.assertEqual(retracted["evidence"]["state"], "retracted")
        self.assertEqual(retracted["evidence"]["retract_reason"], "口径错误")
        self.assertFalse(retracted["duplicate"])
        self.assertIsNotNone(retracted["audit_id"])

        again = self.client.post("/api/company/evidence/h-1/retract", json={"reason": "重复撤回"})
        self.assertEqual(again.status_code, 200)
        body = again.get_json()["data"]
        self.assertTrue(body["duplicate"])
        self.assertEqual(body["evidence"]["state"], "retracted")
        self.assertIsNone(body["audit_id"])  # 幂等重放不产生新审计

        unknown = self.client.post("/api/company/evidence/nope/retract", json={"reason": "x"})
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(unknown.get_json()["error"]["code"], "company_evidence_not_found")

    def test_evidence_record_missing_field_returns_400(self) -> None:
        payload = evidence_payload("h-2")
        payload.pop("manifest_hash")
        response = self.client.post("/api/company/evidence", json=payload)
        self.assertEqual(response.status_code, 400)
        error = response.get_json()["error"]
        self.assertEqual(error["code"], "company_evidence_incomplete")

    def test_evidence_record_non_object_body_returns_400(self) -> None:
        response = self.client.post("/api/company/evidence", data="not-json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "company_invalid_argument")

    def test_evidence_record_conflict_returns_409(self) -> None:
        self.client.post("/api/company/evidence", json=evidence_payload("h-3"))
        response = self.client.post(
            "/api/company/evidence", json=evidence_payload("h-3", summary="换一个结论")
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["error"]["code"], "company_evidence_conflict")

    def test_evidence_list_filters_state_and_clamps_limit(self) -> None:
        self.client.post("/api/company/evidence", json=evidence_payload("h-1"))
        self.client.post("/api/company/evidence", json=evidence_payload("h-2"))
        self.client.post("/api/company/evidence/h-2/retract", json={"reason": "回滚"})

        filtered = self.client.get("/api/company/evidence?state=retracted").get_json()["data"]
        self.assertEqual(filtered["count"], 1)
        self.assertEqual(filtered["items"][0]["hypothesis"], "h-2")

        self.assertEqual(self.client.get("/api/company/evidence?limit=0").get_json()["data"]["limit"], 1)
        self.assertEqual(
            self.client.get("/api/company/evidence?limit=9999").get_json()["data"]["limit"], 200
        )
        self.assertEqual(
            self.client.get("/api/company/evidence?limit=abc").get_json()["data"]["limit"], 20
        )
        bad_state = self.client.get("/api/company/evidence?state=bogus")
        self.assertEqual(bad_state.status_code, 400)
        self.assertEqual(bad_state.get_json()["error"]["code"], "company_invalid_argument")

    # ── 7. audit ──
    def test_audit_lists_write_actions_and_clamps_limit(self) -> None:
        self.paper.open_account("alpha", "100000")
        intent = self.post_intent().get_json()["data"]
        fill = self.client.post(
            "/api/company/paper/fill",
            json={"intent_id": intent["intent"]["intent_id"], "fill_price": "10.00"},
        ).get_json()["data"]
        self.evidence.record(evidence_payload("h-audit"))

        # 写端点返回的 audit_id 必须指向 company 层写下的那条审计
        self.assertEqual(
            self.conn.scalar("SELECT action FROM audit WHERE audit_id = ?", (intent["audit_id"],)),
            "intent_submitted",
        )
        self.assertEqual(
            self.conn.scalar("SELECT action FROM audit WHERE audit_id = ?", (fill["audit_id"],)),
            "intent_filled",
        )
        self.assertEqual(
            self.conn.scalar(
                "SELECT object_id FROM audit WHERE audit_id = ?", (fill["audit_id"],)
            ),
            fill["fill"]["fill_id"],
        )

        data = self.client.get("/api/company/audit?limit=500").get_json()["data"]
        actions = {item["action"] for item in data["items"]}
        self.assertTrue({"intent_submitted", "intent_filled", "evidence_recorded"} <= actions)
        self.assertIn("entry_hash", data["items"][0])
        self.assertEqual(data["items"], sorted(data["items"], key=lambda i: -i["audit_id"]))

        self.assertEqual(self.client.get("/api/company/audit?limit=0").get_json()["data"]["limit"], 1)
        self.assertEqual(
            self.client.get("/api/company/audit?limit=9999").get_json()["data"]["limit"], 500
        )

    # ── 8. paper intent ──
    def test_paper_intent_idempotent_by_key(self) -> None:
        self.paper.open_account("alpha", "100000")
        first = self.post_intent(idempotency_key="pm-20261103-001")
        self.assertEqual(first.status_code, 200)
        one = first.get_json()["data"]
        self.assertFalse(one["duplicate"])
        self.assertIsNotNone(one["audit_id"])

        second = self.post_intent(idempotency_key="pm-20261103-001")
        self.assertEqual(second.status_code, 200)
        two = second.get_json()["data"]
        self.assertTrue(two["duplicate"])
        self.assertEqual(two["intent"]["intent_id"], one["intent"]["intent_id"])
        self.assertEqual(two["audit_id"], one["audit_id"])
        self.assertEqual(len(self.paper.list_intents("alpha")), 1)

    def test_paper_intent_non_paper_book_returns_400(self) -> None:
        self.conn.register_book("lab", state="research")
        response = self.post_intent(book="lab")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "company_book_not_paper")

    def test_paper_intent_unknown_book_returns_404(self) -> None:
        response = self.post_intent(book="ghost")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json()["error"]["code"], "company_book_not_found")

    def test_paper_intent_missing_fields_returns_400(self) -> None:
        self.paper.open_account("alpha", "100000")
        response = self.client.post("/api/company/paper/intent", json={"book": "alpha"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "company_invalid_argument")

    def test_paper_intent_rejects_odd_lot(self) -> None:
        self.paper.open_account("alpha", "100000")
        response = self.post_intent(qty=150)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "company_invalid_argument")

    # ── 9. paper fill ──
    def test_paper_fill_twice_returns_400(self) -> None:
        self.paper.open_account("alpha", "100000")
        intent = self.submit_and_fill()
        cash_after = self.client.get("/api/company/account?book=alpha").get_json()["data"]["cash"]

        response = self.client.post(
            "/api/company/paper/fill",
            json={"intent_id": intent["intent_id"], "fill_price": "10.00"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "company_intent_not_pending")
        # 重复成交不重复记账
        self.assertEqual(
            self.client.get("/api/company/account?book=alpha").get_json()["data"]["cash"],
            cash_after,
        )
        self.assertEqual(len(self.paper.list_fills("alpha")), 1)

    def test_paper_fill_unknown_intent_returns_404(self) -> None:
        response = self.client.post(
            "/api/company/paper/fill", json={"intent_id": "oi-missing", "fill_price": "10.00"}
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json()["error"]["code"], "company_intent_not_found")

    # ── 10. health / 不可用 ──
    def test_health_reports_db_and_schema_version(self) -> None:
        response = self.client.get("/api/company/health")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertTrue(data["ok"])
        self.assertEqual(data["schema_version"], SCHEMA_VERSION)
        self.assertEqual(data["db"], str(self.db_path))

    def test_missing_db_returns_503_and_is_not_created(self) -> None:
        missing = self.root / "not-initialized" / "company.db"
        os.environ[bp_module.DB_ENV] = str(missing)
        for path in ("/api/company/overview", "/api/company/health", "/api/company/account?book=alpha"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 503, path)
            body = response.get_json()
            self.assertIsNone(body["data"])
            self.assertEqual(body["error"]["code"], "company_unavailable")
            self.assertTrue(body["error"]["retriable"])
        # 请求里绝不建库
        self.assertFalse(missing.exists())
        self.assertFalse(missing.parent.exists())

    def test_unreadable_db_path_returns_503(self) -> None:
        os.environ[bp_module.DB_ENV] = str(self.root)  # 指向目录 → sqlite 打不开
        response = self.client.get("/api/company/health")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["error"]["code"], "company_unavailable")

    # ── 11. 路由表 ──
    def test_route_table_matches_contract(self) -> None:
        rules = {
            (rule.rule, method)
            for rule in self.app.url_map.iter_rules()
            for method in rule.methods
            if method in ("GET", "POST")
        }
        expected = {
            ("/api/company/overview", "GET"),
            ("/api/company/account", "GET"),
            ("/api/company/risk", "GET"),
            ("/api/company/evidence", "GET"),
            ("/api/company/evidence", "POST"),
            ("/api/company/evidence/<hypothesis>/retract", "POST"),
            ("/api/company/audit", "GET"),
            ("/api/company/paper/intent", "POST"),
            ("/api/company/paper/fill", "POST"),
            ("/api/company/health", "GET"),
        }
        self.assertEqual(expected - rules, set())


class CompanyQ4ApiTest(unittest.TestCase):
    """Q4 端点：live 人审 / 投委会 / 影子实盘。

    临时 ``company.db`` + 临时行情库（``SC_KLINE_DB``），**绝不碰** ``data/`` 下的
    真实库；行情数据由测试注入（``kline_2026`` 小库）。
    """

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="company-q4-api-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db_path = self.root / "company.db"

        self.previous_db_env = os.environ.get(bp_module.DB_ENV)
        self.previous_kline_env = os.environ.get(KLINE_ENV)
        os.environ[bp_module.DB_ENV] = str(self.db_path)
        # 默认把行情源指到临时目录里一个不存在的文件：忘记注入行情库的用例只会
        # 得到 503，绝不会去读仓库里的 data/kline.db 真库。
        os.environ[KLINE_ENV] = str(self.root / "kline-not-injected.db")
        self.addCleanup(self._restore_env)

        # 测试侧初始化库（等价于生产里的初始化命令）；请求路径不会建库。
        self.conn = CompanyDB(self.db_path, inbox_dir=self.root / "inbox")
        self.addCleanup(self.conn.close)
        self.addCleanup(bp_module._reset_db_for_tests)

        # 夹具用 emit_events=False：inbox 契约不在本文件覆盖范围（见 test_q4）
        self.paper = PaperAccount(self.conn, emit_events=False)
        self.live = LiveIntentBook(self.conn)
        self.committee = Committee(self.conn)

        self.app = Flask(__name__)
        self.app.config.update(TESTING=True)
        self.app.register_blueprint(bp_module.bp)
        self.client = self.app.test_client()
        # 人类决定必须走桌面通道（X-Company-Channel: desktop）；测试默认带上，
        # 专门的用例用不带该头的 client 验证拒绝。
        self.client.environ_base["HTTP_X_COMPANY_CHANNEL"] = "desktop"

        package_logger = logging.getLogger("backend.company")
        previous_level = package_logger.level
        package_logger.setLevel(logging.CRITICAL)
        self.addCleanup(package_logger.setLevel, previous_level)

    def _restore_env(self) -> None:
        if self.previous_db_env is None:
            os.environ.pop(bp_module.DB_ENV, None)
        else:
            os.environ[bp_module.DB_ENV] = self.previous_db_env
        if self.previous_kline_env is None:
            os.environ.pop(KLINE_ENV, None)
        else:
            os.environ[KLINE_ENV] = self.previous_kline_env

    # ── 小工具 ──
    def open_live_book(self, book: str = "live-1", capital: str = "100000") -> None:
        self.paper.open_account(book, capital, state="live", actor="tester")

    def open_shadow_book(self, book: str = "shadow-1", capital: str = "100000") -> None:
        self.paper.open_account(book, capital, state="shadow", actor="tester")

    def use_kline(self, rows=KLINE_ROWS, *, name: str = "kline.db") -> Path:
        """造一个 tiny 行情库并把 ``SC_KLINE_DB`` 指过去。"""
        path = self.root / name
        con = sqlite3.connect(path)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute(KLINE_DDL)
            con.executemany("INSERT INTO kline_2026(code, date, close) VALUES(?,?,?)", rows)
            con.commit()
        finally:
            con.close()
        os.environ[KLINE_ENV] = str(path)
        return path

    def submit_live(self, **overrides):
        payload = {
            "book": "live-1",
            "code": "600000",
            "side": "buy",
            "qty": 100,
            "price": "10.00",
            "reason": "突破加仓",
            "idempotency_key": "li-api-1",
            "actor": "pm",
        }
        payload.update(overrides)
        return self.client.post("/api/company/live/intents", json=payload)

    def live_detail(self, intent_id: str) -> dict:
        response = self.client.get(f"/api/company/live/intents/{intent_id}")
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()["data"]

    def approved_intent(self, **overrides) -> dict:
        intent = self.submit_live(**overrides).get_json()["data"]["intent"]
        response = self.client.post(
            f"/api/company/live/intents/{intent['intent_id']}/approve",
            json={
                "actor": "alice",
                "note": "同意",
                "confirmed": True,
                "actor_kind": "human",
            },
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()["data"]["intent"]

    def open_decision(self, members, *, rule: str = "majority", topic: str = "加仓 600000") -> dict:
        response = self.client.post(
            "/api/company/committee/decisions",
            json={
                "topic": topic,
                "book": "live-1",
                "members": members,
                "rule": rule,
                "actor": "pm",
            },
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()["data"]["decision"]

    def cast_vote(self, decision_id: str, member_id: str, vote: str = "approve", rationale: str = ""):
        response = self.client.post(
            f"/api/company/committee/decisions/{decision_id}/votes",
            json={
                "member_id": member_id,
                "role": member_id,
                "model": "m1",
                "vote": vote,
                "rationale": rationale,
            },
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()["data"]["vote"]

    def finalize(self, decision_id: str, actor: str = "alice", actor_kind: str = "human"):
        return self.client.post(
            f"/api/company/committee/decisions/{decision_id}/finalize",
            json={"actor": actor, "actor_kind": actor_kind},
        )

    def kpi(self) -> dict:
        response = self.client.get("/api/company/live/kpi")
        self.assertEqual(response.status_code, 200, response.get_json())
        return response.get_json()["data"]

    # ── live：提交 / 列表 / 详情 ──
    def test_live_submit_creates_pending_and_lists(self) -> None:
        self.open_live_book()
        response = self.submit_live()
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()["data"]
        self.assertEqual(data["intent"]["status"], "pending")
        self.assertIsNone(data["intent"]["decided_by"])
        self.assertIsNone(data["intent"]["approved_order_ref"])
        self.assertFalse(data["duplicate"])
        self.assertIsNotNone(data["audit_id"])

        listed = self.client.get("/api/company/live/intents?status=pending").get_json()["data"]
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["items"][0]["intent_id"], data["intent"]["intent_id"])
        self.assertEqual(listed["counts"]["pending"], 1)
        self.assertEqual(listed["counts"]["unauthorized"], 0)
        # limit 走 int_arg：越界截断、非数字回落默认值
        self.assertEqual(
            self.client.get("/api/company/live/intents?limit=0").get_json()["data"]["limit"], 1
        )
        self.assertEqual(
            self.client.get("/api/company/live/intents?limit=9999").get_json()["data"]["limit"], 200
        )
        self.assertEqual(
            self.client.get("/api/company/live/intents?limit=abc").get_json()["data"]["limit"], 50
        )
        # status 过滤：没有 approved 的
        self.assertEqual(
            self.client.get("/api/company/live/intents?status=approved").get_json()["data"]["count"],
            0,
        )
        # book 过滤：未注册的簿返回空列表（过滤语义，不 404）
        self.assertEqual(
            self.client.get("/api/company/live/intents?book=live-1").get_json()["data"]["count"], 1
        )
        self.assertEqual(
            self.client.get("/api/company/live/intents?book=ghost").get_json()["data"]["count"], 0
        )
        bad = self.client.get("/api/company/live/intents?status=bogus")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.get_json()["error"]["code"], "company_invalid_argument")

        detail = self.live_detail(data["intent"]["intent_id"])
        self.assertEqual(detail["intent"]["status"], "pending")
        self.assertGreaterEqual(detail["audit"]["count"], 1)
        self.assertEqual(detail["audit"]["items"][-1]["action"], "live_intent_submitted")
        self.assertEqual(detail["audit"]["items"][-1]["audit_id"], data["audit_id"])

    def test_live_submit_is_idempotent_and_rejects_non_live_book(self) -> None:
        self.open_live_book()
        first = self.submit_live().get_json()["data"]
        second = self.submit_live().get_json()["data"]
        self.assertTrue(second["duplicate"])
        self.assertEqual(second["intent"]["intent_id"], first["intent"]["intent_id"])
        self.assertEqual(second["audit_id"], first["audit_id"])
        self.assertEqual(self.conn.scalar("SELECT COUNT(*) FROM live_intent"), 1)

        self.paper.open_account("paper-1", "100000", actor="tester")
        bad = self.submit_live(book="paper-1", idempotency_key="li-api-2")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.get_json()["error"]["code"], "company_book_not_live")
        unknown = self.submit_live(book="ghost", idempotency_key="li-api-3")
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(unknown.get_json()["error"]["code"], "company_book_not_found")

    def test_live_submit_requires_approved_committee_reference(self) -> None:
        self.open_live_book()
        decision = self.open_decision(["pm", "risk"])
        ref = f"committee:{decision['decision_id']}"

        open_ref = self.submit_live(evidence_refs=[ref], idempotency_key="li-ref-1")
        self.assertEqual(open_ref.status_code, 400)
        self.assertEqual(
            open_ref.get_json()["error"]["code"], "company_committee_not_approved"
        )
        self.assertEqual(open_ref.get_json()["error"]["details"]["reason"], "open")

        unknown_ref = self.submit_live(evidence_refs=["committee:cd-missing"], idempotency_key="li-ref-2")
        self.assertEqual(unknown_ref.status_code, 400)
        self.assertEqual(unknown_ref.get_json()["error"]["details"]["reason"], "not_found")

        self.cast_vote(decision["decision_id"], "pm")
        self.cast_vote(decision["decision_id"], "risk")
        voted = self.finalize(decision["decision_id"])
        self.assertEqual(voted.status_code, 200, voted.get_json())
        accepted = self.submit_live(evidence_refs=[ref], idempotency_key="li-ref-1")
        self.assertEqual(accepted.status_code, 200, accepted.get_json())
        self.assertEqual(
            accepted.get_json()["data"]["intent"]["evidence_refs"], [ref]
        )

    def test_live_submit_cannot_self_approve(self) -> None:
        """body 里的 status/decided_*/approved_order_ref 一律无效。"""
        self.open_live_book()
        response = self.submit_live(
            status="approved",
            decided_by="alice",
            decided_by_kind="human",
            approved_order_ref="FORGED",
            confirmed=True,
            actor_kind="human",
            idempotency_key="li-forge-1",
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        intent = response.get_json()["data"]["intent"]
        self.assertEqual(intent["status"], "pending")
        self.assertIsNone(intent["decided_by"])
        self.assertIsNone(intent["approved_order_ref"])
        self.assertEqual(
            self.conn.scalar(
                "SELECT status FROM live_intent WHERE intent_id = ?", (intent["intent_id"],)
            ),
            "pending",
        )
        self.assertEqual(
            self.conn.scalar("SELECT COUNT(*) FROM live_intent WHERE status <> 'pending'"), 0
        )

    def test_live_unknown_intent_returns_404(self) -> None:
        self.open_live_book()
        detail = self.client.get("/api/company/live/intents/li-nope")
        self.assertEqual(detail.status_code, 404)
        self.assertEqual(detail.get_json()["error"]["code"], "company_live_intent_not_found")
        approve = self.client.post(
            "/api/company/live/intents/li-nope/approve",
            json={"actor": "alice", "confirmed": True, "actor_kind": "human"},
        )
        self.assertEqual(approve.status_code, 404)
        self.assertEqual(approve.get_json()["error"]["code"], "company_live_intent_not_found")

    # ── live：人审状态机 ──
    def test_live_approval_requires_human_and_confirmation(self) -> None:
        self.open_live_book()
        intent = self.submit_live().get_json()["data"]["intent"]
        path = f"/api/company/live/intents/{intent['intent_id']}/approve"

        system = self.client.post(
            path, json={"actor": "bot", "note": "x", "confirmed": True, "actor_kind": "system"}
        )
        self.assertEqual(system.status_code, 400)
        self.assertEqual(system.get_json()["error"]["code"], "company_human_required")

        # agent 不是合法 actor_kind：同样被挡在 400（非法入参）
        agent = self.client.post(
            path, json={"actor": "agent", "confirmed": True, "actor_kind": "agent"}
        )
        self.assertEqual(agent.status_code, 400)
        self.assertEqual(agent.get_json()["error"]["code"], "company_invalid_argument")

        unconfirmed = self.client.post(
            path, json={"actor": "alice", "note": "x", "confirmed": False, "actor_kind": "human"}
        )
        self.assertEqual(unconfirmed.status_code, 400)
        self.assertEqual(
            unconfirmed.get_json()["error"]["code"], "company_confirmation_required"
        )

        missing_confirm = self.client.post(
            path, json={"actor": "alice", "note": "x", "actor_kind": "human"}
        )
        self.assertEqual(missing_confirm.status_code, 400)
        self.assertEqual(
            missing_confirm.get_json()["error"]["code"], "company_confirmation_required"
        )

        # 以上全部没有改变状态
        current = self.live_detail(intent["intent_id"])["intent"]
        self.assertEqual(current["status"], "pending")
        self.assertIsNone(current["decided_by"])

        # 未批准不能记录执行
        execute = self.client.post(
            f"/api/company/live/intents/{intent['intent_id']}/record-execution",
            json={
                "actor": "alice",
                "actor_kind": "human",
                "order_ref": "BRK-1",
                "confirmed": True,
            },
        )
        self.assertEqual(execute.status_code, 400)
        self.assertEqual(
            execute.get_json()["error"]["code"], "company_live_intent_not_approved"
        )
        self.assertEqual(self.conn.scalar("SELECT COUNT(*) FROM fill"), 0)

    def test_live_human_approve_then_record_execution_and_kpi(self) -> None:
        self.open_live_book()
        intent = self.approved_intent()
        self.assertEqual(intent["status"], "approved")
        self.assertEqual(intent["decided_by"], "alice")
        self.assertEqual(intent["decided_by_kind"], "human")
        self.assertIsNotNone(intent["decided_at"])

        execute_path = f"/api/company/live/intents/{intent['intent_id']}/record-execution"
        payload = {
            "actor": "alice",
            "actor_kind": "human",
            "order_ref": "BRK-0001",
            "confirmed": True,
        }
        executed = self.client.post(execute_path, json=payload)
        self.assertEqual(executed.status_code, 200, executed.get_json())
        data = executed.get_json()["data"]
        self.assertEqual(data["intent"]["status"], "recorded_executed")
        self.assertEqual(data["intent"]["approved_order_ref"], "BRK-0001")
        self.assertIsNotNone(data["audit_id"])

        replay = self.client.post(execute_path, json=payload)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.get_json()["data"]["intent"]["status"], "recorded_executed")
        self.assertEqual(replay.get_json()["data"]["audit_id"], data["audit_id"])

        conflict = self.client.post(execute_path, json={**payload, "order_ref": "BRK-0002"})
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(
            conflict.get_json()["error"]["code"], "company_live_intent_already_executed"
        )

        kpi = self.kpi()
        self.assertEqual(
            set(kpi),
            {
                "pending",
                "approved",
                "rejected",
                "expired",
                "recorded_executed",
                "unauthorized_executions",
            },
        )
        self.assertEqual(kpi["recorded_executed"], 1)
        self.assertEqual(kpi["unauthorized_executions"], 0)
        # 与 company 层 DB 不变量读数一致，且不产生任何纸面成交
        self.assertEqual(self.live.unauthorized_executions(), 0)
        self.assertEqual(self.conn.scalar("SELECT COUNT(*) FROM fill"), 0)

    def test_live_reject_flow_and_state_guard(self) -> None:
        self.open_live_book()
        intent = self.submit_live().get_json()["data"]["intent"]
        reject_path = f"/api/company/live/intents/{intent['intent_id']}/reject"
        payload = {
            "actor": "alice",
            "note": "集中度太高",
            "confirmed": True,
            "actor_kind": "human",
        }
        rejected = self.client.post(reject_path, json=payload)
        self.assertEqual(rejected.status_code, 200, rejected.get_json())
        self.assertEqual(rejected.get_json()["data"]["intent"]["status"], "rejected")
        self.assertEqual(
            rejected.get_json()["data"]["intent"]["decision_note"], "集中度太高"
        )

        again = self.client.post(reject_path, json=payload)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.get_json()["data"]["intent"]["status"], "rejected")
        self.assertEqual(again.get_json()["data"]["audit_id"], rejected.get_json()["data"]["audit_id"])

        approve = self.client.post(
            f"/api/company/live/intents/{intent['intent_id']}/approve",
            json={"actor": "alice", "confirmed": True, "actor_kind": "human"},
        )
        self.assertEqual(approve.status_code, 400)
        self.assertEqual(approve.get_json()["error"]["code"], "company_live_intent_not_pending")

        execute = self.client.post(
            f"/api/company/live/intents/{intent['intent_id']}/record-execution",
            json={
                "actor": "alice",
                "actor_kind": "human",
                "order_ref": "BRK-1",
                "confirmed": True,
            },
        )
        self.assertEqual(execute.status_code, 400)
        self.assertEqual(
            execute.get_json()["error"]["code"], "company_live_intent_not_approved"
        )

        kpi = self.kpi()
        self.assertEqual(kpi["rejected"], 1)
        self.assertEqual(kpi["approved"], 0)
        self.assertEqual(kpi["unauthorized_executions"], 0)

    def test_live_kpi_reports_expired_from_layer(self) -> None:
        """expired 没有 HTTP 端点（唯一允许 system 的迁移在 company 层）。"""
        self.open_live_book()
        intent = self.submit_live().get_json()["data"]["intent"]
        self.live.expire(intent["intent_id"], "ops", "超时", True, actor_kind="system")
        kpi = self.kpi()
        self.assertEqual(kpi["expired"], 1)
        self.assertEqual(kpi["pending"], 0)
        self.assertEqual(kpi["unauthorized_executions"], 0)

    # ── 投委会 ──
    def test_committee_open_vote_detail_and_list(self) -> None:
        self.open_live_book()
        decision = self.open_decision(
            [{"member_id": "pm", "role": "chair"}, {"member_id": "risk"}]
        )
        self.assertEqual(decision["status"], "open")
        self.assertEqual([member["member_id"] for member in decision["members"]], ["pm", "risk"])

        vote = self.cast_vote(decision["decision_id"], "pm", rationale="信号成立")
        self.assertEqual(vote["vote"], "approve")

        detail = self.client.get(
            f"/api/company/committee/decisions/{decision['decision_id']}"
        ).get_json()["data"]
        self.assertEqual(len(detail["votes"]), 1)
        self.assertEqual(detail["votes"][0]["member_id"], "pm")
        self.assertEqual(detail["summary"]["tally"]["approve"], 1)
        self.assertEqual(detail["summary"]["tally"]["quorum_required"], 1)
        self.assertTrue(detail["summary"]["tally"]["quorum_ok"])
        self.assertEqual(detail["summary"]["absent"], ["risk"])
        self.assertEqual(detail["summary"]["next"], "finalize")
        self.assertFalse(detail["summary"]["approved"])

        listed = self.client.get("/api/company/committee/decisions?book=live-1").get_json()["data"]
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["items"][0]["tally"]["approve"], 1)
        self.assertNotIn("votes", listed["items"][0])
        self.assertEqual(
            self.client.get("/api/company/committee/decisions?status=decided").get_json()["data"]["count"],
            0,
        )

    def test_committee_duplicate_vote_and_non_member(self) -> None:
        self.open_live_book()
        decision = self.open_decision(["pm", "risk"])
        decision_id = decision["decision_id"]
        votes_path = f"/api/company/committee/decisions/{decision_id}/votes"

        self.cast_vote(decision_id, "pm")
        duplicate = self.client.post(
            votes_path,
            json={"member_id": "pm", "vote": "reject", "rationale": "改票"},
        )
        self.assertEqual(duplicate.status_code, 400)
        self.assertEqual(duplicate.get_json()["error"]["code"], "company_duplicate_vote")

        outsider = self.client.post(
            votes_path, json={"member_id": "outsider", "vote": "approve", "rationale": ""}
        )
        self.assertEqual(outsider.status_code, 400)
        self.assertEqual(
            outsider.get_json()["error"]["code"], "company_not_committee_member"
        )

        self.assertEqual(self.finalize(decision_id).status_code, 200)
        closed = self.client.post(
            votes_path, json={"member_id": "risk", "vote": "approve", "rationale": ""}
        )
        self.assertEqual(closed.status_code, 400)
        self.assertEqual(closed.get_json()["error"]["code"], "company_committee_not_open")

    def test_committee_three_rules_finalize(self) -> None:
        self.open_live_book()

        majority = self.open_decision(["pm", "risk"], rule="majority")
        self.cast_vote(majority["decision_id"], "pm")
        self.cast_vote(majority["decision_id"], "risk")
        decided = self.finalize(majority["decision_id"])
        self.assertEqual(decided.status_code, 200, decided.get_json())
        self.assertEqual(decided.get_json()["data"]["decision"]["result"], "approve")
        self.assertFalse(decided.get_json()["data"]["duplicate"])
        # 重复 finalize 幂等：不重算、audit_id 不变
        again = self.finalize(majority["decision_id"], actor="bob")
        self.assertTrue(again.get_json()["data"]["duplicate"])
        self.assertEqual(
            again.get_json()["data"]["audit_id"], decided.get_json()["data"]["audit_id"]
        )

        unanimous = self.open_decision(["pm", "risk"], rule="unanimous")
        self.cast_vote(unanimous["decision_id"], "pm")
        self.cast_vote(unanimous["decision_id"], "risk")
        self.assertEqual(
            self.finalize(unanimous["decision_id"]).get_json()["data"]["decision"]["result"],
            "approve",
        )

        chair = self.open_decision(["pm", "risk"], rule="chair")
        self.cast_vote(chair["decision_id"], "pm")
        chair_result = self.finalize(chair["decision_id"], actor="chair-alice")
        self.assertEqual(chair_result.status_code, 200, chair_result.get_json())
        decision = chair_result.get_json()["data"]["decision"]
        self.assertEqual(decision["result"], "approve")
        self.assertEqual(decision["chair_actor"], "chair-alice")

    def test_committee_chair_rule_requires_human_finalize(self) -> None:
        self.open_live_book()
        decision = self.open_decision(["pm", "risk"], rule="chair")
        self.cast_vote(decision["decision_id"], "pm")

        system = self.finalize(decision["decision_id"], actor="bot", actor_kind="system")
        self.assertEqual(system.status_code, 400)
        self.assertEqual(system.get_json()["error"]["code"], "company_human_required")

        still_open = self.client.get(
            f"/api/company/committee/decisions/{decision['decision_id']}"
        ).get_json()["data"]
        self.assertEqual(still_open["decision"]["status"], "open")
        self.assertIsNone(still_open["decision"]["result"])

        human = self.finalize(decision["decision_id"], actor="chair-alice")
        self.assertEqual(human.status_code, 200, human.get_json())
        self.assertEqual(human.get_json()["data"]["decision"]["result"], "approve")

    def test_committee_open_validation(self) -> None:
        self.open_live_book()
        empty = self.client.post(
            "/api/company/committee/decisions",
            json={"topic": "加仓", "members": [], "rule": "majority", "actor": "pm"},
        )
        self.assertEqual(empty.status_code, 400)
        self.assertEqual(empty.get_json()["error"]["code"], "company_invalid_argument")

        bad_rule = self.client.post(
            "/api/company/committee/decisions",
            json={"topic": "加仓", "members": ["pm"], "rule": "dictator", "actor": "pm"},
        )
        self.assertEqual(bad_rule.status_code, 400)
        self.assertEqual(bad_rule.get_json()["error"]["code"], "company_invalid_argument")

        unknown_book = self.client.post(
            "/api/company/committee/decisions",
            json={"topic": "加仓", "book": "ghost", "members": ["pm"], "rule": "majority", "actor": "pm"},
        )
        self.assertEqual(unknown_book.status_code, 404)
        self.assertEqual(unknown_book.get_json()["error"]["code"], "company_book_not_found")

        # book 可选：不带 book 的议题照常开庭
        no_book = self.client.post(
            "/api/company/committee/decisions",
            json={"topic": "无簿议题", "members": ["pm"], "rule": "majority", "actor": "pm"},
        )
        self.assertEqual(no_book.status_code, 200, no_book.get_json())
        self.assertEqual(no_book.get_json()["data"]["decision"]["book"], "")

        detail = self.client.get("/api/company/committee/decisions/cd-nope")
        self.assertEqual(detail.status_code, 404)
        self.assertEqual(detail.get_json()["error"]["code"], "company_committee_not_found")

    # ── 影子实盘 ──
    def test_shadow_run_two_days_nav_series(self) -> None:
        self.open_shadow_book()
        self.use_kline()
        response = self.client.post(
            "/api/company/shadow/run",
            json={
                "book": "shadow-1",
                "dates": ["2026-11-02", "2026-11-03"],
                "weights": {"600000": "0.5"},
            },
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()["data"]
        self.assertEqual(
            [run["trade_date"] for run in data["runs"]], ["2026-11-02", "2026-11-03"]
        )
        self.assertTrue(all(run["status"] == "ok" for run in data["runs"]))
        self.assertEqual(
            [point["trade_date"] for point in data["nav_series"]],
            ["2026-11-02", "2026-11-03"],
        )
        # 手算（与 test_q4 同口径）：100000 - (50000 市值 + 8 佣金 + 0.5 过户 + 25 滑点)
        self.assertEqual(data["runs"][0]["nav"], 99966.50)
        self.assertEqual(data["runs"][0]["fills_count"], 1)
        self.assertGreater(data["runs"][1]["nav"], data["runs"][0]["nav"])
        self.assertEqual(data["ok_count"], 2)
        self.assertEqual(data["failed_count"], 0)
        self.assertEqual(set(data["audit_ids"]), {"2026-11-02", "2026-11-03"})
        self.assertTrue(all(value is not None for value in data["audit_ids"].values()))

        runs = self.client.get("/api/company/shadow/runs?book=shadow-1").get_json()["data"]
        self.assertEqual(runs["count"], 2)
        self.assertEqual(runs["items"][0]["trade_date"], "2026-11-03")  # 倒序
        self.assertEqual(
            self.client.get("/api/company/shadow/runs?book=shadow-1&status=failed")
            .get_json()["data"]["count"],
            0,
        )
        bad_status = self.client.get("/api/company/shadow/runs?status=bogus")
        self.assertEqual(bad_status.status_code, 400)

        nav = self.client.get("/api/company/shadow/nav?book=shadow-1").get_json()["data"]
        self.assertEqual(nav["count"], 2)
        self.assertEqual(nav["series"], data["nav_series"])

    def test_shadow_run_missing_price_records_failed_day(self) -> None:
        self.open_shadow_book()
        self.use_kline(rows=[("600000", "20261102", 10.00)])  # 11-03 无行
        response = self.client.post(
            "/api/company/shadow/run",
            json={
                "book": "shadow-1",
                "dates": ["2026-11-02", "2026-11-03"],
                "weights": {"600000": "0.5"},
            },
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()["data"]
        self.assertEqual(data["ok_count"], 1)
        self.assertEqual(data["failed_count"], 1)
        self.assertEqual(data["failed_dates"], ["2026-11-03"])
        self.assertIn("missing_price", data["runs"][1]["error"])
        self.assertIsNone(data["runs"][1]["nav"])
        self.assertIsNotNone(data["audit_ids"]["2026-11-03"])

        failed = self.client.get(
            "/api/company/shadow/runs?book=shadow-1&status=failed"
        ).get_json()["data"]
        self.assertEqual(failed["count"], 1)
        self.assertEqual(failed["items"][0]["trade_date"], "2026-11-03")
        # 缺价日不落净值行（不猜、不 fallback）
        self.assertEqual(
            self.conn.scalar("SELECT COUNT(*) FROM account_day WHERE trade_date = '2026-11-03'"),
            0,
        )

    def test_shadow_run_requires_shadow_book(self) -> None:
        self.open_live_book()
        self.use_kline()
        live = self.client.post(
            "/api/company/shadow/run", json={"book": "live-1", "dates": ["2026-11-02"]}
        )
        self.assertEqual(live.status_code, 400)
        self.assertEqual(live.get_json()["error"]["code"], "company_book_not_shadow")
        ghost = self.client.post(
            "/api/company/shadow/run", json={"book": "ghost", "dates": ["2026-11-02"]}
        )
        self.assertEqual(ghost.status_code, 404)
        self.assertEqual(ghost.get_json()["error"]["code"], "company_book_not_found")
        self.assertEqual(self.conn.scalar("SELECT COUNT(*) FROM shadow_run"), 0)

    def test_shadow_run_observation_codes_gate_missing_price(self) -> None:
        """codes 是观察池：缺价同样让当日失败（不产生成交）。"""
        self.open_shadow_book()
        self.use_kline()
        response = self.client.post(
            "/api/company/shadow/run",
            json={
                "book": "shadow-1",
                "dates": ["2026-11-02"],
                "weights": {"600000": "0.5"},
                "codes": ["000001"],
            },
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        data = response.get_json()["data"]
        self.assertEqual(data["failed_dates"], ["2026-11-02"])
        self.assertIn("missing_price", data["runs"][0]["error"])
        self.assertIn("000001", data["runs"][0]["error"])
        self.assertEqual(self.conn.scalar("SELECT COUNT(*) FROM fill"), 0)

    def test_shadow_run_stop_on_error(self) -> None:
        self.open_shadow_book()
        self.use_kline(rows=[("600000", "20261102", 10.00)])
        response = self.client.post(
            "/api/company/shadow/run",
            json={
                "book": "shadow-1",
                "dates": ["2026-11-02", "2026-11-03"],
                "weights": {"600000": "0.5"},
                "stop_on_error": True,
            },
        )
        self.assertEqual(response.status_code, 400)
        error = response.get_json()["error"]
        self.assertEqual(error["code"], "company_missing_price")
        self.assertEqual(error["details"]["missing"], ["600000"])
        # 失败日仍已落库（便于审计）
        self.assertEqual(
            self.conn.scalar("SELECT COUNT(*) FROM shadow_run WHERE status = 'failed'"), 1
        )

    def test_shadow_nav_dates_filter_and_validation(self) -> None:
        self.open_shadow_book()
        self.use_kline()
        self.client.post(
            "/api/company/shadow/run",
            json={
                "book": "shadow-1",
                "dates": ["2026-11-02", "2026-11-03"],
                "weights": {"600000": "0.5"},
            },
        )
        filtered = self.client.get(
            "/api/company/shadow/nav?book=shadow-1&dates=2026-11-02"
        ).get_json()["data"]
        self.assertEqual(filtered["count"], 1)
        self.assertEqual(filtered["series"][0]["trade_date"], "2026-11-02")

        bad_date = self.client.get("/api/company/shadow/nav?book=shadow-1&dates=not-a-date")
        self.assertEqual(bad_date.status_code, 400)
        self.assertEqual(bad_date.get_json()["error"]["code"], "company_invalid_argument")

        missing_book = self.client.get("/api/company/shadow/nav")
        self.assertEqual(missing_book.status_code, 400)
        self.assertEqual(
            missing_book.get_json()["error"]["code"], "company_invalid_argument"
        )

        unknown_book = self.client.get("/api/company/shadow/nav?book=ghost")
        self.assertEqual(unknown_book.status_code, 404)
        self.assertEqual(unknown_book.get_json()["error"]["code"], "company_book_not_found")

    def test_shadow_run_price_source_unavailable_returns_503(self) -> None:
        self.open_shadow_book()
        os.environ[KLINE_ENV] = str(self.root / "no-such-kline.db")
        response = self.client.post(
            "/api/company/shadow/run",
            json={"book": "shadow-1", "dates": ["2026-11-02"]},
        )
        self.assertEqual(response.status_code, 503)
        body = response.get_json()
        self.assertEqual(body["error"]["code"], "company_price_unavailable")
        self.assertTrue(body["error"]["retriable"])
        self.assertEqual(self.conn.scalar("SELECT COUNT(*) FROM shadow_run"), 0)

    # ── 契约：路由表 / DB 不可用 ──
    def test_q4_route_table_matches_contract(self) -> None:
        rules = {
            (rule.rule, method)
            for rule in self.app.url_map.iter_rules()
            for method in rule.methods
            if method in ("GET", "POST")
        }
        expected = {
            ("/api/company/live/intents", "GET"),
            ("/api/company/live/intents", "POST"),
            ("/api/company/live/intents/<intent_id>", "GET"),
            ("/api/company/live/intents/<intent_id>/approve", "POST"),
            ("/api/company/live/intents/<intent_id>/reject", "POST"),
            ("/api/company/live/intents/<intent_id>/record-execution", "POST"),
            ("/api/company/live/kpi", "GET"),
            ("/api/company/committee/decisions", "GET"),
            ("/api/company/committee/decisions", "POST"),
            ("/api/company/committee/decisions/<decision_id>", "GET"),
            ("/api/company/committee/decisions/<decision_id>/votes", "POST"),
            ("/api/company/committee/decisions/<decision_id>/finalize", "POST"),
            ("/api/company/shadow/runs", "GET"),
            ("/api/company/shadow/nav", "GET"),
            ("/api/company/shadow/run", "POST"),
        }
        self.assertEqual(expected - rules, set())

    def test_q4_endpoints_return_503_when_db_missing(self) -> None:
        missing = self.root / "not-initialized" / "company.db"
        os.environ[bp_module.DB_ENV] = str(missing)
        for path in (
            "/api/company/live/intents",
            "/api/company/live/kpi",
            "/api/company/committee/decisions",
            "/api/company/shadow/runs",
            "/api/company/shadow/nav?book=shadow-1",
        ):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 503, path)
            self.assertEqual(response.get_json()["error"]["code"], "company_unavailable")
        blocked = self.client.post(
            "/api/company/shadow/run",
            json={"book": "shadow-1", "dates": ["2026-11-02"]},
        )
        self.assertEqual(blocked.status_code, 503)
        self.assertEqual(blocked.get_json()["error"]["code"], "company_unavailable")
        self.assertFalse(missing.exists())

    def test_live_decisions_require_desktop_channel_header(self) -> None:
        """人类决定（批准/驳回/登记执行）只接受桌面通道：MCP/agent 请求没有该头。"""
        self.open_live_book()
        intent = self.submit_live().get_json()["data"]["intent"]
        bare = self.app.test_client()  # 不带 X-Company-Channel
        payload = {"actor": "pm", "note": "channel test", "confirmed": True, "actor_kind": "human"}
        for suffix in ("approve", "reject", "record-execution"):
            response = bare.post(f"/api/company/live/intents/{intent['intent_id']}/{suffix}", json=payload)
            self.assertEqual(response.status_code, 400, suffix)
            self.assertEqual(response.get_json()["error"]["code"], "company_human_channel_required", suffix)
        # 被挡后状态未变；带桌面通道的 client 才能批准。
        self.assertEqual(self.live.get(intent["intent_id"]).status, "pending")
        approved = self.client.post(
            f"/api/company/live/intents/{intent['intent_id']}/approve", json=payload)
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(self.live.get(intent["intent_id"]).status, "approved")


class CompanyInitApiTests(unittest.TestCase):
    """一键初始化公司库：只允许桌面通道，动作本身幂等。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="company-init-api-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db_path = self.root / "company.db"
        self.previous = os.environ.get(bp_module.DB_ENV)
        os.environ[bp_module.DB_ENV] = str(self.db_path)
        self.addCleanup(self._restore)
        self.addCleanup(bp_module._reset_db_for_tests)

        self.app = Flask(__name__)
        self.app.config.update(TESTING=True)
        self.app.register_blueprint(bp_module.bp)
        self.client = self.app.test_client()
        self.client.environ_base["HTTP_X_COMPANY_CHANNEL"] = "desktop"

    def _restore(self) -> None:
        if self.previous is None:
            os.environ.pop(bp_module.DB_ENV, None)
        else:
            os.environ[bp_module.DB_ENV] = self.previous

    def test_init_requires_desktop_channel(self) -> None:
        bare = self.app.test_client()
        response = bare.post("/api/company/init", json={})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "company_human_channel_required")
        self.assertFalse(self.db_path.exists(), "被拒绝时不应建库")

    def test_init_creates_books_and_is_idempotent(self) -> None:
        first = self.client.post("/api/company/init", json={"actor": "tester"})
        self.assertEqual(first.status_code, 200)
        data = first.get_json()["data"]
        self.assertEqual(sorted(data["created"]), ["alpha-live", "alpha-paper", "alpha-shadow"])
        second = self.client.post("/api/company/init", json={})
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.get_json()["data"]["created"], [])
        overview = self.client.get("/api/company/overview").get_json()["data"]
        self.assertEqual(len(overview["books"]), 3)

    def test_scheduler_status_endpoint_reports_thread_and_runs(self) -> None:
        """调度器可观测端点：线程状态 + 最近 schedule_run（只读）。"""
        self.client.post("/api/company/init", json={})
        first = self.client.get("/api/company/scheduler")
        self.assertEqual(first.status_code, 200)
        data = first.get_json()["data"]
        self.assertFalse(data["thread_alive"], "测试进程没有启动调度线程")
        self.assertEqual(data["recent_runs"], [])

        db = CompanyDB(self.db_path)
        try:
            db.execute(
                "insert into schedule_run(run_key, phase, trade_date, status, detail, "
                "started_at, finished_at, actor, attempt) values (?,?,?,?,?,?,?,?,?)",
                ("close:2026-10-30", "close", "2026-10-30", "ok", "eod_paper: ok=1",
                 "2026-10-30T15:05:00+08:00", "2026-10-30T15:05:02+08:00", "scheduler", 1),
            )
        finally:
            db.close()
        second = self.client.get("/api/company/scheduler")
        runs = second.get_json()["data"]["recent_runs"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["run_key"], "close:2026-10-30")
        self.assertEqual(runs[0]["status"], "ok")
        self.assertEqual(runs[0]["attempt"], 1)


if __name__ == "__main__":
    unittest.main()
