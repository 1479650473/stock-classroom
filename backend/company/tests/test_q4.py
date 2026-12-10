# -*- coding: utf-8 -*-
"""Q4 unittest：live 人审状态机 / 投委会 / 影子实盘 / 迁移（纯标准库）。

运行::

    cd D:\\小光工作区\\projects\\stock-classroom
    C:\\Python314\\python.exe -m unittest backend.company.tests.test_q4 -v

测试一律用临时目录 + 临时 kline 库，**不碰** 仓库 ``data/``；
唯一例外是 ``RealKlineTest``：只在 ``data/kline.db`` 存在时以 ``mode=ro`` 读一行，
并断言没有新增 sidecar（没有该库则 skip）。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from backend.company import (
    AuditLog,
    BookNotLiveError,
    BookNotShadowError,
    Committee,
    CommitteeClosedError,
    CommitteeNotApprovedError,
    CompanyDB,
    CompanyInbox,
    ConfirmationRequiredError,
    DuplicateVoteError,
    HumanRequiredError,
    LiveIntentAlreadyExecutedError,
    LiveIntentBook,
    LiveIntentNotApprovedError,
    LiveIntentNotPendingError,
    MissingPriceError,
    NotCommitteeMemberError,
    PaperAccount,
    PriceSourceError,
    SCHEMA_VERSION,
    SchemaVersionError,
    ShadowRunner,
    UnknownBookError,
    UnknownCommitteeError,
    UnknownLiveIntentError,
    ValidationError,
)
from backend.company.shadow import (
    DEFAULT_KLINE_DB,
    RealPrices,
    run_shadow_day,
    run_shadow_range,
)

BUY_AT = "2026-11-03T09:35:00+08:00"
KLINE_DDL = (
    "CREATE TABLE kline_2026 (code TEXT, date TEXT, open REAL, high REAL, low REAL, "
    "close REAL, volume INTEGER, amount REAL, turnover REAL DEFAULT 0, "
    "PRIMARY KEY (code, date))"
)
KLINE_ROWS = [
    ("600000", "20261102", 10.00),
    ("000001", "20261102", 20.00),
    ("300750", "20261102", 240.19),
    ("600000", "20261103", 11.00),
    ("000001", "20261103", 21.00),
    ("300750", "20261103", 242.00),
]


def build_kline(path: Path, rows=KLINE_ROWS, *, wal: bool = True) -> Path:
    """造一个 tiny kline 库（表名/日期格式与真实库一致：TEXT 'YYYYMMDD'）。"""
    con = sqlite3.connect(path)
    try:
        if wal:
            con.execute("PRAGMA journal_mode=WAL")
        con.execute(KLINE_DDL)
        con.executemany(
            "INSERT INTO kline_2026(code, date, close) VALUES(?,?,?)", rows
        )
        con.commit()
    finally:
        con.close()
    return path


class Q4TestCase(unittest.TestCase):
    """临时 company.db + inbox；live/shadow 各开一个簿。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="company-q4-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db = CompanyDB(self.root / "company.db", inbox_dir=self.root / "inbox")
        self.addCleanup(self.db.close)
        self.audit = AuditLog(self.db)
        self.inbox = CompanyInbox(self.db)
        self.paper = PaperAccount(self.db)
        self.live = LiveIntentBook(self.db)
        self.committee = Committee(self.db)
        self.paper.open_account("live-1", "100000", state="live", actor="tester")
        package_logger = logging.getLogger("backend.company")
        previous_level = package_logger.level
        package_logger.setLevel(logging.CRITICAL)
        self.addCleanup(package_logger.setLevel, previous_level)

    # ── 小工具 ──
    def submit(
        self,
        *,
        book: str = "live-1",
        code: str = "600000",
        side: str = "buy",
        qty: int = 100,
        price: str = "10.00",
        reason: str = "突破加仓",
        refs=(),
        actor: str = "pm",
        key: str = "li-key-1",
    ):
        return self.live.submit(book, code, side, qty, price, reason, refs, actor, key)

    def approved_intent(self, **kwargs):
        intent = self.submit(**kwargs)
        return self.live.approve(
            intent.intent_id, "alice", "同意", True, actor_kind="human"
        )

    def shadow_book(self, book: str = "shadow-1", capital: str = "100000"):
        return self.paper.open_account(book, capital, state="shadow", actor="tester")

    def kline(self, rows=KLINE_ROWS, *, name: str = "kline.db", wal: bool = True) -> Path:
        return build_kline(self.root / name, rows, wal=wal)


class LiveIntentTest(Q4TestCase):
    def test_submit_creates_pending_only(self) -> None:
        intent = self.submit()
        self.assertEqual(intent.status, "pending")
        self.assertEqual(intent.book, "live-1")
        self.assertEqual(intent.price, Decimal("10.00"))
        self.assertEqual(intent.notional, Decimal("1000.00"))
        self.assertEqual(intent.requested_by, "pm")
        self.assertIsNone(intent.decided_by)
        self.assertIsNone(intent.approved_order_ref)
        # 只落 live_intent：没有纸面意向/成交（本模块没有任何下单能力）
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM live_intent"), 1)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM order_intent"), 0)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM fill"), 0)
        self.assertEqual(self.audit.count(action="live_intent_submitted"), 1)
        entry = self.audit.list(10, action="live_intent_submitted")[0]
        self.assertEqual(len(entry.payload_sha256), 64)

    def test_book_not_live_rejected(self) -> None:
        self.paper.open_account("paper-1", "100000", actor="tester")
        with self.assertRaises(BookNotLiveError) as ctx:
            self.submit(book="paper-1")
        self.assertEqual(ctx.exception.code, "book_not_live")
        with self.assertRaises(UnknownBookError) as ctx:
            self.submit(book="ghost")
        self.assertEqual(ctx.exception.code, "book_not_registered")
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM live_intent"), 0)

    def test_submit_validation(self) -> None:
        cases = [
            {"side": "short", "field": "side"},
            {"qty": 150, "field": "qty"},
            {"qty": 0, "field": "qty"},
            {"qty": 100.5, "field": "qty"},
            {"price": "0", "field": "price"},
            {"price": "-1", "field": "price"},
            {"reason": "  ", "field": "reason"},
            {"code": "6000001", "field": "code"},
            {"code": "abc", "field": "code"},
        ]
        for case in cases:
            payload = dict(case)
            field = payload.pop("field")
            with self.subTest(case=case):
                with self.assertRaises(ValidationError) as ctx:
                    self.submit(**payload)
                self.assertEqual(ctx.exception.detail.get("field"), field)
        with self.assertRaises(ValidationError):
            self.submit(actor="")
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM live_intent"), 0)

    def test_submit_idempotency(self) -> None:
        first = self.submit()
        second = self.submit()
        third = self.submit(key="li-key-2")
        self.assertEqual(first.intent_id, second.intent_id)
        self.assertNotEqual(first.intent_id, third.intent_id)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM live_intent"), 2)
        self.assertEqual(self.audit.count(action="live_intent_submitted"), 2)

    def test_approve_requires_human_and_confirmation(self) -> None:
        intent = self.submit()
        with self.assertRaises(HumanRequiredError) as ctx:
            self.live.approve(intent.intent_id, "bot", "同意", True, actor_kind="system")
        self.assertEqual(ctx.exception.code, "human_required")
        with self.assertRaises(ConfirmationRequiredError) as ctx:
            self.live.approve(intent.intent_id, "alice", "同意", False, actor_kind="human")
        self.assertEqual(ctx.exception.code, "confirmation_required")
        with self.assertRaises(ValidationError):
            self.live.approve(intent.intent_id, "alice", "同意", True, actor_kind="robot")

        approved = self.live.approve(
            intent.intent_id, "alice", "同意，注意仓位", True, actor_kind="human"
        )
        self.assertEqual(approved.status, "approved")
        self.assertEqual(approved.decided_by, "alice")
        self.assertEqual(approved.decided_by_kind, "human")
        self.assertIsNotNone(approved.decided_at)
        self.assertEqual(approved.decision_note, "同意，注意仓位")
        # 重复批准幂等：不重复审计
        again = self.live.approve(
            intent.intent_id, "alice", "同意", True, actor_kind="human"
        )
        self.assertEqual(again.status, "approved")
        self.assertEqual(self.audit.count(action="live_intent_approved"), 1)

    def test_reject_flow_and_state_guard(self) -> None:
        intent = self.submit()
        with self.assertRaises(HumanRequiredError):
            self.live.reject(intent.intent_id, "bot", "驳回", True, actor_kind="system")
        rejected = self.live.reject(
            intent.intent_id, "alice", "集中度太高", True, actor_kind="human"
        )
        self.assertEqual(rejected.status, "rejected")
        self.assertEqual(rejected.decision_note, "集中度太高")
        self.assertEqual(
            self.live.reject(intent.intent_id, "alice", "x", True, actor_kind="human").status,
            "rejected",
        )
        self.assertEqual(self.audit.count(action="live_intent_rejected"), 1)
        with self.assertRaises(LiveIntentNotPendingError) as ctx:
            self.live.approve(intent.intent_id, "alice", "同意", True, actor_kind="human")
        self.assertEqual(ctx.exception.code, "live_intent_not_pending")
        with self.assertRaises(UnknownLiveIntentError):
            self.live.approve("li-nope", "alice", "同意", True, actor_kind="human")

    def test_record_execution_requires_approval(self) -> None:
        intent = self.submit()
        with self.assertRaises(LiveIntentNotApprovedError) as ctx:
            self.live.record_execution(
                intent.intent_id, "alice", "human", "BRK-1", True
            )
        self.assertEqual(ctx.exception.code, "live_intent_not_approved")
        with self.assertRaises(ConfirmationRequiredError):
            self.live.record_execution(
                intent.intent_id, "alice", "human", "BRK-1", False
            )
        with self.assertRaises(ValidationError):
            self.live.record_execution(intent.intent_id, "alice", "ghost", "BRK-1", True)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM fill"), 0)

    def test_record_execution_after_approve(self) -> None:
        intent = self.approved_intent()
        executed = self.live.record_execution(
            intent.intent_id, "alice", "human", "BRK-0001", True
        )
        self.assertEqual(executed.status, "recorded_executed")
        self.assertEqual(executed.approved_order_ref, "BRK-0001")
        self.assertEqual(
            self.live.record_execution(
                intent.intent_id, "alice", "human", "BRK-0001", True
            ).status,
            "recorded_executed",
        )
        self.assertEqual(self.audit.count(action="live_execution_recorded"), 1)
        with self.assertRaises(LiveIntentAlreadyExecutedError) as ctx:
            self.live.record_execution(
                intent.intent_id, "alice", "human", "BRK-0002", True
            )
        self.assertEqual(ctx.exception.code, "live_intent_already_executed")
        # 记录执行也绝不产生纸面成交
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM fill"), 0)

    def test_sql_bypass_blocked_by_trigger(self) -> None:
        intent = self.submit()
        # ① pending 直接改成 recorded_executed → 触发 RAISE(ABORT)
        with self.assertRaises(sqlite3.DatabaseError) as ctx:
            self.db.execute(
                "UPDATE live_intent SET status = 'recorded_executed' "
                "WHERE intent_id = ?",
                (intent.intent_id,),
            )
        self.assertIn("human approval", str(ctx.exception))
        # ② 绕过 API 手工改成 approved（没有人类字段）→ 状态迁移允许，但执行被拒
        self.db.execute(
            "UPDATE live_intent SET status = 'approved' WHERE intent_id = ?",
            (intent.intent_id,),
        )
        with self.assertRaises(sqlite3.DatabaseError) as ctx:
            self.db.execute(
                "UPDATE live_intent SET status = 'recorded_executed', "
                "approved_order_ref = 'FORGED' WHERE intent_id = ?",
                (intent.intent_id,),
            )
        self.assertIn("human approval", str(ctx.exception))
        # 空壳 approved 不被 API 当成“已批准”（必须有批准人/时间证据）
        with self.assertRaises(LiveIntentNotPendingError) as ctx:
            self.live.approve(intent.intent_id, "alice", "同意", True, actor_kind="human")
        self.assertEqual(ctx.exception.detail["reason"], "inconsistent_state")
        self.assertEqual(self.live.get(intent.intent_id).status, "approved")
        self.assertEqual(self.live.unauthorized_executions(), 0)

        # ③ 真实批准后，直接 SQL 只改 status（不带订单号）也会被拒
        second = self.submit(key="li-key-2")
        self.live.approve(second.intent_id, "alice", "同意", True, actor_kind="human")
        with self.assertRaises(sqlite3.DatabaseError) as ctx:
            self.db.execute(
                "UPDATE live_intent SET status = 'recorded_executed' "
                "WHERE intent_id = ?",
                (second.intent_id,),
            )
        self.assertIn("human approval", str(ctx.exception))
        self.assertEqual(self.live.get(second.intent_id).status, "approved")
        self.assertEqual(self.live.unauthorized_executions(), 0)

    def test_unauthorized_executions_zero_after_full_flow(self) -> None:
        intent = self.approved_intent()
        self.live.record_execution(intent.intent_id, "alice", "human", "BRK-1", True)
        self.assertEqual(self.live.unauthorized_executions(), 0)
        counts = self.live.counts()
        self.assertEqual(counts["recorded_executed"], 1)
        self.assertEqual(counts["pending"], 0)
        self.assertEqual(counts["total"], 1)
        self.assertEqual(counts["unauthorized"], 0)

    def test_immutable_payload_history_and_insert(self) -> None:
        intent = self.submit()
        with self.assertRaises(sqlite3.DatabaseError):
            self.db.execute(
                "UPDATE live_intent SET qty = 200 WHERE intent_id = ?",
                (intent.intent_id,),
            )
        with self.assertRaises(sqlite3.DatabaseError):
            self.db.execute(
                "DELETE FROM live_intent WHERE intent_id = ?", (intent.intent_id,)
            )
        with self.assertRaises(sqlite3.DatabaseError):
            self.db.execute(
                "INSERT INTO live_intent(intent_id, book, code, side, qty, price_fen, "
                "reason, status, requested_by, requested_at, idempotency_key) "
                "VALUES('li-x','live-1','600000','buy',100,1000,'r',"
                "'recorded_executed','pm',?, 'k-x')",
                (BUY_AT,),
            )
        self.assertEqual(self.live.get(intent.intent_id).qty, 100)

    def test_expire_and_list_filters(self) -> None:
        first = self.submit(key="k-1")
        second = self.submit(key="k-2", code="000001")
        expired = self.live.expire(first.intent_id, "ops", "超时", True, actor_kind="system")
        self.assertEqual(expired.status, "expired")
        self.assertEqual(
            self.live.expire(first.intent_id, "ops", "超时", True, actor_kind="system").status,
            "expired",
        )
        self.assertEqual(self.audit.count(action="live_intent_expired"), 1)
        self.assertEqual(
            [item.intent_id for item in self.live.list(status="pending")],
            [second.intent_id],
        )
        self.assertEqual(len(self.live.list(book="live-1")), 2)
        self.assertEqual(self.live.list(book="live-1", limit=1).__len__(), 1)
        with self.assertRaises(ValidationError):
            self.live.list(status="bogus")
        with self.assertRaises(LiveIntentNotPendingError):
            self.live.approve(first.intent_id, "alice", "x", True, actor_kind="human")


    def test_audit_chain_covers_every_live_write(self) -> None:
        intent = self.approved_intent()
        self.live.record_execution(intent.intent_id, "alice", "human", "BRK-1", True)
        actions = {entry.action for entry in self.audit.list(100)}
        for expected in (
            "account_opened",
            "live_intent_submitted",
            "live_intent_approved",
            "live_execution_recorded",
        ):
            self.assertIn(expected, actions)
        ok, error = self.audit.verify_chain()
        self.assertTrue(ok, msg=str(error))
        # 审计只存摘要：原始 reason / 备注不会出现在 audit 表里
        dumped = " ".join(
            str(value)
            for row in self.db.query("SELECT * FROM audit")
            for value in tuple(row)
        )
        self.assertNotIn("突破加仓", dumped)
        self.assertNotIn("同意，注意仓位", dumped)


class CommitteeTest(Q4TestCase):
    def test_majority_approve_with_dissent(self) -> None:
        decision = self.committee.open_decision(
            "加仓 600000", "live-1", ["pm", "risk", "quant"], "majority", "pm"
        )
        self.assertEqual(decision.status, "open")
        self.assertEqual(decision.member_ids(), ("pm", "risk", "quant"))
        self.committee.vote(decision.decision_id, "pm", "pm", "m1", "approve", "")
        self.committee.vote(decision.decision_id, "risk", "risk", "m2", "reject", "集中度超限")
        self.committee.vote(decision.decision_id, "quant", "quant", "m3", "approve", "信号成立")
        decided = self.committee.finalize(decision.decision_id, "alice", "human")
        self.assertEqual(decided.status, "decided")
        self.assertEqual(decided.result, "approve")
        self.assertEqual(len(decided.dissent), 1)
        self.assertEqual(decided.dissent[0].member_id, "risk")
        self.assertEqual(decided.dissent[0].rationale, "集中度超限")
        self.assertEqual(self.audit.count(action="committee_opened"), 1)
        self.assertEqual(self.audit.count(action="committee_vote_cast"), 3)
        self.assertEqual(self.audit.count(action="committee_finalized"), 1)

    def test_majority_no_quorum(self) -> None:
        decision = self.committee.open_decision(
            "加仓", "live-1", ["pm", "risk", "quant", "ops"], "majority", "pm"
        )
        self.committee.vote(decision.decision_id, "pm", "pm", "m", "approve", "")
        decided = self.committee.finalize(decision.decision_id, "alice", "human")
        self.assertEqual(decided.result, "no_quorum")
        self.assertEqual(decided.dissent, ())

    def test_majority_tie_rejects(self) -> None:
        decision = self.committee.open_decision("加仓", "live-1", ["pm", "risk"], "majority", "pm")
        self.committee.vote(decision.decision_id, "pm", "pm", "m", "approve", "")
        self.committee.vote(decision.decision_id, "risk", "risk", "m", "reject", "反对")
        self.assertEqual(
            self.committee.finalize(decision.decision_id, "alice", "human").result, "reject"
        )

    def test_unanimous_rule(self) -> None:
        with self.assertRaises(ValidationError):
            self.committee.open_decision("单人", "", ["pm"], "unanimous", "pm")
        two = self.committee.open_decision("加仓", "live-1", ["pm", "risk"], "unanimous", "pm")
        self.committee.vote(two.decision_id, "pm", "pm", "m", "approve", "")
        self.assertEqual(
            self.committee.finalize(two.decision_id, "alice", "human").result,
            "no_quorum",
        )
        three = self.committee.open_decision(
            "加仓", "live-1", ["pm", "risk", "quant"], "unanimous", "pm"
        )
        self.committee.vote(three.decision_id, "pm", "pm", "m", "approve", "")
        self.committee.vote(three.decision_id, "risk", "risk", "m", "approve", "")
        self.assertEqual(
            self.committee.finalize(three.decision_id, "alice", "human").result, "reject"
        )
        full = self.committee.open_decision("加仓", "live-1", ["pm", "risk"], "unanimous", "pm")
        self.committee.vote(full.decision_id, "pm", "pm", "m", "approve", "")
        self.committee.vote(full.decision_id, "risk", "risk", "m", "approve", "")
        self.assertEqual(
            self.committee.finalize(full.decision_id, "alice", "human").result, "approve"
        )

    def test_chair_requires_human_signature(self) -> None:
        decision = self.committee.open_decision("加仓", "live-1", ["pm", "risk"], "chair", "pm")
        self.committee.vote(decision.decision_id, "pm", "pm", "m", "approve", "")
        with self.assertRaises(HumanRequiredError) as ctx:
            self.committee.finalize(decision.decision_id, "bot", "system")
        self.assertEqual(ctx.exception.code, "human_required")
        self.assertEqual(self.committee.require(decision.decision_id).status, "open")
        decided = self.committee.finalize(decision.decision_id, "chair-alice", "human")
        self.assertEqual(decided.result, "approve")
        self.assertEqual(decided.chair_actor, "chair-alice")

        empty = self.committee.open_decision("空票", "live-1", ["pm", "risk"], "chair", "pm")
        self.assertEqual(
            self.committee.finalize(empty.decision_id, "chair-alice", "human").result,
            "no_quorum",
        )

    def test_vote_rules(self) -> None:
        decision = self.committee.open_decision("加仓", "live-1", ["pm", "risk"], "majority", "pm")
        with self.assertRaises(NotCommitteeMemberError):
            self.committee.vote(decision.decision_id, "outsider", "x", "m", "approve", "")
        with self.assertRaises(ValidationError):
            self.committee.vote(decision.decision_id, "pm", "pm", "m", "maybe", "x")
        with self.assertRaises(ValidationError):
            self.committee.vote(decision.decision_id, "pm", "pm", "m", "reject", "")
        self.committee.vote(decision.decision_id, "pm", "pm", "m", "abstain", "信息不足")
        with self.assertRaises(DuplicateVoteError) as ctx:
            self.committee.vote(decision.decision_id, "pm", "pm", "m", "reject", "改票")
        self.assertEqual(ctx.exception.code, "duplicate_vote")
        self.committee.finalize(decision.decision_id, "alice", "human")
        with self.assertRaises(CommitteeClosedError):
            self.committee.vote(decision.decision_id, "risk", "risk", "m", "reject", "反对")
        with self.assertRaises(UnknownCommitteeError):
            self.committee.vote("cd-nope", "pm", "pm", "m", "approve", "")

    def test_finalize_idempotent_and_immutable(self) -> None:
        decision = self.committee.open_decision("加仓", "live-1", ["pm", "risk"], "majority", "pm")
        self.committee.vote(decision.decision_id, "pm", "pm", "m", "approve", "")
        self.committee.vote(decision.decision_id, "risk", "risk", "m", "approve", "")
        first = self.committee.finalize(decision.decision_id, "alice", "human")
        second = self.committee.finalize(decision.decision_id, "bob", "human")
        self.assertEqual(first.result, second.result)
        self.assertEqual(first.decided_at, second.decided_at)
        self.assertEqual(self.audit.count(action="committee_finalized"), 1)
        with self.assertRaises(sqlite3.DatabaseError):
            self.db.execute(
                "UPDATE committee_decision SET result = 'reject' WHERE decision_id = ?",
                (decision.decision_id,),
            )
        with self.assertRaises(sqlite3.DatabaseError):
            self.db.execute(
                "UPDATE committee_vote SET vote = 'reject' WHERE decision_id = ?",
                (decision.decision_id,),
            )

    def test_summary_shape(self) -> None:
        decision = self.committee.open_decision("加仓", "live-1", ["pm", "risk"], "majority", "pm")
        self.committee.vote(decision.decision_id, "pm", "pm", "m", "approve", "")
        summary = self.committee.summary(decision.decision_id)
        self.assertEqual(summary["tally"]["approve"], 1)
        self.assertEqual(summary["tally"]["quorum_required"], 1)
        self.assertTrue(summary["tally"]["quorum_ok"])
        self.assertEqual(summary["absent"], ["risk"])
        self.assertEqual(summary["next"], "finalize")
        self.assertFalse(summary["approved"])
        self.assertEqual(summary["votes"][0]["member_id"], "pm")
        self.assertEqual(len(self.committee.list(status="open")), 1)
        with self.assertRaises(ValidationError):
            self.committee.list(status="bogus")


class LiveCommitteeIntegrationTest(Q4TestCase):
    def test_live_submit_requires_approved_committee(self) -> None:
        decision = self.committee.open_decision("加仓", "live-1", ["pm", "risk"], "majority", "pm")
        self.committee.vote(decision.decision_id, "pm", "pm", "m", "approve", "")
        with self.assertRaises(CommitteeNotApprovedError) as ctx:
            self.submit(refs=[f"committee:{decision.decision_id}"])
        self.assertEqual(ctx.exception.code, "committee_not_approved")
        self.assertEqual(ctx.exception.detail["reason"], "open")
        with self.assertRaises(CommitteeNotApprovedError) as ctx:
            self.submit(refs=["committee:cd-missing"])
        self.assertEqual(ctx.exception.detail["reason"], "not_found")
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM live_intent"), 0)

        self.committee.vote(decision.decision_id, "risk", "risk", "m", "approve", "")
        self.committee.finalize(decision.decision_id, "alice", "human")
        intent = self.submit(refs=[f"committee:{decision.decision_id}"])
        self.assertEqual(intent.status, "pending")
        self.assertEqual(intent.evidence_refs, (f"committee:{decision.decision_id}",))

    def test_live_submit_rejects_not_approved_committee(self) -> None:
        decision = self.committee.open_decision("加仓", "live-1", ["pm", "risk"], "majority", "pm")
        self.committee.vote(decision.decision_id, "pm", "pm", "m", "approve", "")
        self.committee.vote(decision.decision_id, "risk", "risk", "m", "reject", "反对")
        self.committee.finalize(decision.decision_id, "alice", "human")
        with self.assertRaises(CommitteeNotApprovedError) as ctx:
            self.submit(refs=[f"committee:{decision.decision_id}"])
        self.assertEqual(ctx.exception.detail["reason"], "reject")
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM live_intent"), 0)


class ShadowTest(Q4TestCase):
    def test_close_prices_reads_real_schema(self) -> None:
        path = self.kline()
        prices = RealPrices(path)
        self.addCleanup(prices.close)
        closes = prices.close_prices(["600000", "000001", "600000"], "2026-11-02")
        self.assertEqual(closes, {"600000": Decimal("10.00"), "000001": Decimal("20.00")})
        self.assertIsInstance(closes["600000"], Decimal)
        self.assertEqual(
            prices.close_prices(["300750"], "20261102"), {"300750": Decimal("240.19")}
        )
        # 缺行 / 缺表 → 缺价（不猜、不 fallback）
        self.assertEqual(prices.close_prices(["600999"], "2026-11-02"), {})
        self.assertEqual(prices.close_prices(["600000"], "2025-01-02"), {})
        with self.assertRaises(ValidationError):
            prices.close_prices(["6000001"], "2026-11-02")
        self.assertEqual(prices.table_name("2026-11-02"), "kline_2026")

    def test_run_shadow_day_nav_hand_calc(self) -> None:
        self.shadow_book()
        prices = RealPrices(self.kline())
        self.addCleanup(prices.close)
        run = run_shadow_day(
            self.db,
            "shadow-1",
            "2026-11-02",
            {"600000": "0.5", "000001": "0.25"},
            prices=prices,
        )
        # 手算：600000 → 5000 股 ×10 = 50000，费用 8+0.5+25 = 33.5
        #       000001 → 1200 股 ×20 = 24000，费用 5+0.24+12 = 17.24
        # cash = 100000 - 50033.5 - 24017.24 = 25949.26；nav = 99949.26
        self.assertEqual(run.status, "ok")
        self.assertEqual(run.nav, Decimal("99949.26"))
        self.assertEqual(run.ret, Decimal("-0.00050740"))
        self.assertEqual(run.fills_count, 2)
        self.assertEqual(run.prices["600000"], Decimal("10.00"))
        positions = {p.code: p.qty for p in self.paper.positions("shadow-1")}
        self.assertEqual(positions, {"600000": 5000, "000001": 1200})
        row = self.db.query_one(
            "SELECT * FROM shadow_run WHERE book='shadow-1' AND trade_date='2026-11-02'"
        )
        self.assertEqual(row["status"], "ok")
        self.assertEqual(int(row["nav_fen"]), 9994926)
        self.assertEqual(row["ret"], "-0.00050740")
        self.assertEqual(json.loads(row["prices_json"])["600000"], "10.00")
        day = self.db.query_one(
            "SELECT * FROM account_day WHERE book='shadow-1' AND trade_date='2026-11-02'"
        )
        self.assertEqual(int(day["nav_fen"]), 9994926)
        # 成交 note 标 shadow，trade_date 等于影子交易日
        intents = self.paper.list_intents("shadow-1", limit=10)
        self.assertTrue(all(item.note.startswith("shadow:") for item in intents))
        fills = self.paper.list_fills("shadow-1", limit=10)
        self.assertTrue(all(item.trade_date == "2026-11-02" for item in fills))
        # account-paper eod 事件照常发（扁平格式）
        rows = self.inbox.read("account")
        eod = [row for row in rows if row["event"] == "eod"]
        self.assertEqual(len(eod), 1)
        self.assertEqual(eod[0]["date"], "2026-11-02")
        self.assertEqual(eod[0]["thread"], "account:shadow-1:2026-11-02")
        self.assertEqual(eod[0]["nav_fen"], 9994926)
        self.assertEqual(self.audit.count(action="shadow_day_booked"), 1)

    def test_missing_price_books_nothing(self) -> None:
        self.shadow_book()
        # 只有 11-02 有行：11-03 的持仓缺价 → 整日不落账
        prices = RealPrices(self.kline([row for row in KLINE_ROWS if row[1] == "20261102"]))
        self.addCleanup(prices.close)
        with self.assertRaises(MissingPriceError) as ctx:
            run_shadow_day(
                self.db,
                "shadow-1",
                "2026-11-02",
                {"600000": "0.5"},
                codes=["600999"],
                prices=prices,
            )
        self.assertEqual(ctx.exception.code, "missing_price")
        self.assertEqual(ctx.exception.detail["missing"], ["600999"])
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM fill"), 0)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM account_day"), 0)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM shadow_run"), 0)
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM order_intent"), 0)
        self.assertEqual(self.paper.positions("shadow-1"), [])

        first = run_shadow_day(self.db, "shadow-1", "2026-11-02", {"600000": "0.5"}, prices=prices)
        self.assertEqual(first.status, "ok")
        fills_before = self.db.scalar("SELECT COUNT(*) FROM fill")
        with self.assertRaises(MissingPriceError) as ctx:
            run_shadow_day(self.db, "shadow-1", "2026-11-03", {"600000": "0.5"}, prices=prices)
        self.assertEqual(ctx.exception.detail["missing"], ["600000"])
        self.assertEqual(self.db.scalar("SELECT COUNT(*) FROM fill"), fills_before)
        self.assertEqual(
            self.db.scalar("SELECT COUNT(*) FROM account_day WHERE trade_date='2026-11-03'"), 0
        )
        self.assertEqual(
            self.db.scalar("SELECT COUNT(*) FROM shadow_run WHERE trade_date='2026-11-03'"), 0
        )

    def test_requires_shadow_book(self) -> None:
        self.paper.open_account("paper-1", "100000", actor="tester")
        prices = RealPrices(self.kline())
        self.addCleanup(prices.close)
        with self.assertRaises(BookNotShadowError) as ctx:
            run_shadow_day(self.db, "paper-1", "2026-11-02", None, prices=prices)
        self.assertEqual(ctx.exception.code, "book_not_shadow")
        with self.assertRaises(UnknownBookError):
            run_shadow_day(self.db, "ghost", "2026-11-02", None, prices=prices)
        self.shadow_book("no-account", "100")
        self.db.register_book("no-account-2", state="shadow", actor="tester")
        with self.assertRaises(Exception) as ctx:
            run_shadow_day(self.db, "no-account-2", "2026-11-02", None, prices=prices)
        self.assertEqual(getattr(ctx.exception, "code", None), "account_not_found")

    def test_range_continues_after_failed_day(self) -> None:
        self.shadow_book()
        prices = RealPrices(self.kline())
        self.addCleanup(prices.close)
        result = run_shadow_range(
            self.db,
            "shadow-1",
            ["2026-11-02", "2026-11-05", "2026-11-03"],
            {"600000": "0.5"},
            prices=prices,
        )
        self.assertEqual(result.dates, ("2026-11-02", "2026-11-03", "2026-11-05"))
        self.assertEqual(result.ok_count, 2)
        self.assertEqual(result.failed_count, 1)
        self.assertEqual(result.failed_dates, ("2026-11-05",))
        self.assertEqual([date for date, _ in result], ["2026-11-02", "2026-11-03"])
        self.assertEqual(len(result.nav_series), 2)
        failed_row = self.db.query_one(
            "SELECT * FROM shadow_run WHERE book='shadow-1' AND trade_date='2026-11-05'"
        )
        self.assertEqual(failed_row["status"], "failed")
        self.assertIsNone(failed_row["nav_fen"])
        self.assertIn("missing_price", failed_row["error"])
        self.assertEqual(self.audit.count(action="shadow_day_failed"), 1)
        # 区间重跑：NAV 序列单调可读、失败行不被成功日覆盖
        self.assertEqual(len(ShadowRunner(self.db, prices=prices).nav_series("shadow-1")), 2)

    def test_range_stop_on_error(self) -> None:
        self.shadow_book()
        prices = RealPrices(self.kline())
        self.addCleanup(prices.close)
        with self.assertRaises(MissingPriceError):
            run_shadow_range(
                self.db,
                "shadow-1",
                ["2026-11-02", "2026-11-05"],
                {"600000": "0.5"},
                stop_on_error=True,
                prices=prices,
            )
        self.assertEqual(
            self.db.scalar("SELECT COUNT(*) FROM shadow_run WHERE status='ok'"), 1
        )
        self.assertEqual(
            self.db.scalar("SELECT COUNT(*) FROM shadow_run WHERE status='failed'"), 1
        )

    def test_rebalance_sells_codes_outside_target(self) -> None:
        """weights 是完整目标组合：不在其中的持仓会被卖到 0。"""
        self.shadow_book()
        prices = RealPrices(self.kline())
        self.addCleanup(prices.close)
        runner = ShadowRunner(self.db, prices=prices)
        runner.run_day("shadow-1", "2026-11-02", {"600000": "0.5", "000001": "0.25"})
        self.assertEqual(
            {p.code: p.qty for p in self.paper.positions("shadow-1")},
            {"600000": 5000, "000001": 1200},
        )
        run = runner.run_day("shadow-1", "2026-11-03", {"600000": "0.5"})
        self.assertEqual(run.status, "ok")
        positions = {p.code: p.qty for p in self.paper.positions("shadow-1")}
        self.assertEqual(positions.get("000001", 0), 0)
        sells = [f for f in self.paper.list_fills("shadow-1", limit=20) if f.side == "sell"]
        self.assertTrue(any(f.code == "000001" and f.qty == 1200 for f in sells))
        self.assertGreater(run.nav, Decimal("99900"))

    def test_readonly_open_creates_no_sidecar(self) -> None:
        workdir = self.root / "wal"
        workdir.mkdir()
        db_path = build_kline(workdir / "tiny.db", wal=True)
        self.assertEqual(sorted(p.name for p in workdir.iterdir()), ["tiny.db"])
        before = {p.name for p in workdir.iterdir()}
        prices = RealPrices(db_path)
        try:
            closes = prices.close_prices(["600000"], "2026-11-02")
            self.assertEqual(closes, {"600000": Decimal("10.00")})
            # 只读连接不能写（query_only + mode=ro 双保险）
            with self.assertRaises(sqlite3.Error):
                prices.connection.execute(
                    "INSERT INTO kline_2026(code, date, close) VALUES('x', '20261102', 1)"
                )
            with self.assertRaises(sqlite3.Error):
                prices.connection.execute("CREATE TABLE hacked(x)")
        finally:
            prices.close()
        after = {p.name for p in workdir.iterdir()}
        self.assertEqual(before, after)  # 没有新增 -wal/-shm
        self.assertNotIn("tiny.db-wal", after)
        self.assertNotIn("tiny.db-shm", after)

    def test_negative_weight_and_leverage_rejected(self) -> None:
        self.shadow_book()
        prices = RealPrices(self.kline())
        self.addCleanup(prices.close)
        for bad in ({"600000": "-0.1"}, {"600000": "1.5"}, {"600000": "0.6", "000001": "0.6"}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValidationError):
                    run_shadow_day(self.db, "shadow-1", "2026-11-02", bad, prices=prices)

    def test_range_accepts_weights_function(self) -> None:
        """weights_fn(date) 逐日给出目标组合（可随日期变化）。"""
        self.shadow_book()
        prices = RealPrices(self.kline())
        self.addCleanup(prices.close)
        seen: list[str] = []

        def weights_for(date: str):
            seen.append(date)
            return {"600000": "0.5"} if date == "2026-11-02" else {"000001": "0.2"}

        result = run_shadow_range(
            self.db, "shadow-1", ["2026-11-02", "2026-11-03"], weights_for, prices=prices
        )
        self.assertEqual(seen, ["2026-11-02", "2026-11-03"])
        self.assertEqual(result.ok_count, 2)
        self.assertEqual(result.failed_count, 0)
        positions = {p.code: p.qty for p in self.paper.positions("shadow-1")}
        self.assertEqual(positions.get("600000", 0), 0)  # 第二天整仓换到 000001
        self.assertGreater(positions.get("000001", 0), 0)

    def test_missing_kline_db_raises(self) -> None:
        with self.assertRaises(PriceSourceError) as ctx:
            RealPrices(self.root / "nope.db")
        self.assertEqual(ctx.exception.code, "price_source_unavailable")


class MigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="company-q4-mig-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "company.db"

    def test_v1_database_is_migrated_and_data_survives(self) -> None:
        # 先造一个“Q3 库”：用当前代码建库后把 Q4 表删掉、版本号改回 v1。
        db = CompanyDB(self.path, inbox_dir=self.root / "inbox")
        try:
            paper = PaperAccount(db, emit_events=False)
            paper.open_account("alpha", "100000", actor="tester")
            intent = paper.submit_intent(
                "alpha", "600000", "buy", 100, "10.00", "q3-key", "tester"
            )
            paper.execute_intent(intent.intent_id, "10.00", "broker", at=BUY_AT)
            for table in ("committee_vote", "committee_decision", "live_intent", "shadow_run"):
                db.execute(f"DROP TABLE {table}")
            db.execute("UPDATE meta SET v = 'company-db-v1' WHERE k = 'schema_version'")
        finally:
            db.close()

        # 重新打开：自动迁移到 v2，并写 schema_migrated 审计
        migrated = CompanyDB(self.path, inbox_dir=self.root / "inbox")
        self.addCleanup(migrated.close)
        self.assertEqual(migrated.schema_version(), SCHEMA_VERSION)
        self.assertEqual(migrated.require_book("alpha")["state"], "paper")
        self.assertEqual(
            PaperAccount(migrated, emit_events=False).get_intent(intent.intent_id).status,
            "filled",
        )
        self.assertEqual(
            migrated.scalar("SELECT COUNT(*) FROM fill WHERE book = 'alpha'"), 1
        )
        tables = {
            row["name"]
            for row in migrated.query(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        for expected in ("live_intent", "committee_decision", "committee_vote", "shadow_run"):
            self.assertIn(expected, tables)
        triggers = {
            row["name"]
            for row in migrated.query(
                "SELECT name FROM sqlite_master WHERE type = 'trigger'"
            )
        }
        self.assertIn("live_intent_execution_requires_human", triggers)
        self.assertIn("live_intent_status_transition", triggers)
        entries = AuditLog(migrated).list(50, action="schema_migrated")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].object_id, "schema_version")
        ok, error = AuditLog(migrated).verify_chain()
        self.assertTrue(ok, msg=str(error))

    def test_unknown_schema_version_rejected(self) -> None:
        db = CompanyDB(self.path, inbox_dir=self.root / "inbox")
        db.execute("UPDATE meta SET v = 'company-db-v0' WHERE k = 'schema_version'")
        db.close()
        with self.assertRaises(SchemaVersionError) as ctx:
            CompanyDB(self.path, inbox_dir=self.root / "inbox")
        self.assertEqual(ctx.exception.code, "schema_version_mismatch")
        self.assertEqual(ctx.exception.detail["found"], "company-db-v0")


@unittest.skipUnless(DEFAULT_KLINE_DB.exists(), "仓库里没有 data/kline.db")
class RealKlineTest(unittest.TestCase):
    """真实行情库只读抽查：不新增 -wal/-shm、不写入（无库则 skip）。"""

    def test_real_kline_db_is_readonly(self) -> None:
        before = {
            suffix: Path(str(DEFAULT_KLINE_DB) + suffix).exists()
            for suffix in ("", "-wal", "-shm", "-journal")
        }
        prices = RealPrices(DEFAULT_KLINE_DB)
        try:
            closes = prices.close_prices(["600000", "000001"], "2026-11-02")
            self.assertTrue(all(value > 0 for value in closes.values()))
            self.assertTrue(all(isinstance(value, Decimal) for value in closes.values()))
            with self.assertRaises(sqlite3.Error):
                prices.connection.execute("CREATE TABLE should_fail(x)")
        finally:
            prices.close()
        after = {
            suffix: Path(str(DEFAULT_KLINE_DB) + suffix).exists()
            for suffix in ("", "-wal", "-shm", "-journal")
        }
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
