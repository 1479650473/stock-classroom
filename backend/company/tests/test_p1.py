# -*- coding: utf-8 -*-
"""P1：告警接入（alerts）+ 发件 outbox 重试 的 unittest（纯标准库）。

运行::

    cd D:\\小光工作区\\projects\\stock-classroom
    C:\\Python314\\python.exe -m unittest backend.company.tests.test_p1 -v

约定：

- 公司库一律临时目录（**绝不**打开仓库 ``data/company.db``）；
- 告警测试 **mock** ``backend.notify.push`` / ``list_items``，或用
  ``mock.patch.object(notify, "PATH", <临时文件>)``，绝不写真实 ``data/notifications.json``；
- 行情一律注入假 ``close_prices``，不读真实 7GB ``kline.db``；
- 发件失败用 ``mock.patch.object(CompanyInbox, "_append_event", side_effect=OSError)``
  模拟（磁盘满/权限/IO），而不是真的把目录弄坏。
"""
from __future__ import annotations

import io
import json
import logging
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest import mock

from backend import notify
from backend.company import (
    AuditLog,
    CompanyDB,
    CompanyInbox,
    InboxWriteError,
    PaperAccount,
    RiskEngine,
    SCHEMA_VERSION,
    Scheduler,
    TradingCalendar,
    ValidationError,
)
from backend.company import alerts, outbox
from backend.company.scheduler import CadenceProvider, main

REPO_ROOT = Path(__file__).resolve().parents[3]
PYTHON = sys.executable

D1 = "2026-11-02"  # 周一
D5 = "2026-11-06"  # 周五（now 固定在这一天 15:40）
NOW = datetime(2026, 11, 6, 15, 40)
HIGH_LIMITS = {
    "maxExposure": "10",
    "maxSingleWeight": "10",
    "maxDailyTurnover": "10",
}

#: 假行情：(code, date) → close。600000 在 D5 有价（close 阶段成功）。
PRICES: dict[tuple[str, str], str] = {
    ("600000", D1): "10.00",
    ("600000", D5): "11.00",
    ("000001", D5): "11.00",
    ("000002", D5): "3.20",
}


class FakePrices:
    """只有 ``close_prices(codes, trade_date)`` 的假行情源（与 RealPrices 同签名）。"""

    def __init__(self, rows: dict[tuple[str, str], str] | None = None) -> None:
        self.rows = dict(PRICES if rows is None else rows)
        self.calls = 0

    def close_prices(self, codes, trade_date):
        self.calls += 1
        date_text = str(trade_date)
        found: dict[str, Decimal] = {}
        for code in codes:
            value = self.rows.get((str(code), date_text))
            if value is not None:
                found[str(code)] = Decimal(str(value))
        return found


class RecordingInbox:
    """只记录调用的假 inbox（验证 flush 的调用次数与事件内容）。"""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0
        self.events: list[tuple[str, dict]] = []

    def _append_event(self, kind, event) -> None:
        self.calls += 1
        if self.fail:
            raise OSError("disk full（模拟）")
        self.events.append((kind, dict(event)))


def make_cadence(payload=None):
    return CadenceProvider(fetcher=lambda: ({} if payload is None else payload), cache_seconds=0)


def make_event(seq: int = 7, *, kind: str = "risk", book: str = "alpha") -> dict:
    """一条合法的 inbox 信封（seq/id/at/type/thread 全在，和 _build_event 产出同形）。"""
    return {
        "seq": seq,
        "id": f"{kind}-{seq}",
        "schema": "company-inbox-v1",
        "source": "stock-classroom/company",
        "inbox_kind": kind,
        "type": "risk.drawdown",
        "thread": f"risk:{book}:drawdown",
        "at": "2026-11-06T15:30:00+08:00",
        "book": book,
        "protocol_version": "wb-proto-v0",
        "kind": "drawdown",
        "level": "breach",
        "metric": "maxDrawdown",
        "value": 0.11,
        "limit": 0.1,
    }


class QuietCompanyCase(unittest.TestCase):
    """把 ``backend.company`` 的 logger 压到 CRITICAL，避免预期失败刷屏。"""

    def quiet(self) -> None:
        package_logger = logging.getLogger("backend.company")
        previous = package_logger.level
        package_logger.setLevel(logging.CRITICAL)
        self.addCleanup(package_logger.setLevel, previous)


# ══════════════════════════════════════════════════════════════════
# 1) alerts：复用 backend.notify
# ══════════════════════════════════════════════════════════════════
class AlertsTest(QuietCompanyCase):
    def setUp(self) -> None:
        self.quiet()
        # P4 起 emit 会先查静默：把静默文件固定到临时路径，测试不受开发机状态影响
        temporary = tempfile.TemporaryDirectory(prefix="company-alert-silence-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        silence_env = mock.patch.dict(
            os.environ, {alerts.SILENCE_PATH_ENV: str(self.root / "alert_silence.json")}
        )
        silence_env.start()
        self.addCleanup(silence_env.stop)
        alerts._reset_silence_cache()
        self.addCleanup(alerts._reset_silence_cache)

    def test_alert_codes_and_levels_are_stable(self) -> None:
        self.assertEqual(alerts.LEVELS, ("info", "warn", "error"))
        self.assertEqual(
            set(alerts.ALERT_CODES),
            {
                alerts.SCHEDULE_FAILED,
                alerts.SCHEDULE_PARTIAL,
                alerts.OUTBOX_FAILED,
                alerts.RISK_EMIT_FAILED,
                alerts.LIVE_INTENT_EXPIRED,
                alerts.WATCHDOG_EVENT,
                alerts.MODEL_METRIC_BREACH,
                alerts.MODEL_METRIC_RECOVERED,
            },
        )
        self.assertEqual(
            alerts.ALERT_CODES,
            (
                "SCHEDULE_FAILED",
                "SCHEDULE_PARTIAL",
                "OUTBOX_FAILED",
                "RISK_EMIT_FAILED",
                "LIVE_INTENT_EXPIRED",
                "WATCHDOG_EVENT",
                "MODEL_METRIC_BREACH",
                "MODEL_METRIC_RECOVERED",
            ),
        )

    def test_emit_calls_notify_push_with_code_and_extra(self) -> None:
        with mock.patch("backend.notify.push", return_value={"id": 1}) as push:
            result = alerts.emit(
                "warn",
                alerts.SCHEDULE_PARTIAL,
                "部分失败",
                "详情",
                extra={"phase": "close"},
            )
        self.assertTrue(result["ok"])
        push.assert_called_once_with(
            "company",
            "部分失败",
            level="warn",
            detail="详情",
            key="SCHEDULE_PARTIAL",
            throttle_seconds=notify.DEFAULT_THROTTLE_S,
            extra={"code": "SCHEDULE_PARTIAL", "phase": "close"},
        )

    def test_emit_passes_through_key_and_throttle(self) -> None:
        with mock.patch("backend.notify.push", return_value={}) as push:
            alerts.emit("info", alerts.LIVE_INTENT_EXPIRED, "t", key="live:1",
                        throttle_seconds=0)
            self.assertEqual(push.call_args.kwargs["key"], "live:1")
            self.assertEqual(push.call_args.kwargs["throttle_seconds"], 0)
            alerts.emit("error", alerts.SCHEDULE_FAILED, "t", throttle_seconds=7)
            self.assertEqual(push.call_args.kwargs["throttle_seconds"], 7)
            self.assertEqual(push.call_args.kwargs["key"], "SCHEDULE_FAILED")

    def test_emit_swallows_notify_exceptions(self) -> None:
        with mock.patch("backend.notify.push", side_effect=RuntimeError("boom")):
            result = alerts.emit("error", alerts.OUTBOX_FAILED, "标题")
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], "OUTBOX_FAILED")
        self.assertIn("RuntimeError", result["error"])

    def test_emit_normalizes_level_and_empty_fields(self) -> None:
        with mock.patch("backend.notify.push", return_value={}) as push:
            result = alerts.emit("BOGUS", "", "")
        self.assertTrue(result["ok"])
        self.assertEqual(result["level"], "info")
        self.assertEqual(result["code"], "UNKNOWN")
        self.assertEqual(result["key"], "UNKNOWN")
        self.assertEqual(push.call_args.args[1], "UNKNOWN")  # title 缺省用 code

    def test_list_alerts_filters_company_kind(self) -> None:
        items = [
            {"kind": "company", "id": 3, "title": "c3"},
            {"kind": "daily", "id": 2, "title": "d2"},
            {"kind": "company", "id": 1, "title": "c1"},
        ]
        with mock.patch("backend.notify.list_items", return_value=items) as lister:
            got = alerts.list_alerts(limit=10)
        self.assertEqual([item["id"] for item in got], [3, 1])
        self.assertFalse(lister.call_args.kwargs["unread_only"])
        # limit 生效
        with mock.patch("backend.notify.list_items", return_value=items):
            self.assertEqual(len(alerts.list_alerts(limit=1)), 1)

    def test_unread_count_filters_company_kind(self) -> None:
        items = [
            {"kind": "company", "id": 2, "read": False},
            {"kind": "daily", "id": 1, "read": False},
        ]
        with mock.patch("backend.notify.list_items", return_value=items) as lister:
            self.assertEqual(alerts.unread_count(), 1)
        self.assertTrue(lister.call_args.kwargs["unread_only"])

    def test_level_for_status_mapping(self) -> None:
        self.assertEqual(alerts.level_for_status("failed"), "error")
        self.assertEqual(alerts.level_for_status("partial"), "warn")
        self.assertEqual(alerts.level_for_status("ok"), "info")
        self.assertEqual(alerts.level_for_status("skipped"), "info")
        self.assertEqual(alerts.level_for_status(None), "info")


class AlertsStorageTest(QuietCompanyCase):
    """真实走 `backend.notify`（PATH 指向临时文件），证明「复用同一存储」。"""

    def setUp(self) -> None:
        self.quiet()
        temporary = tempfile.TemporaryDirectory(prefix="company-alerts-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        patcher = mock.patch.object(notify, "PATH", str(self.root / "notifications.json"))
        patcher.start()
        self.addCleanup(patcher.stop)
        notify._last.clear()
        self.addCleanup(notify._last.clear)
        # 静默文件同样隔离（P4）：默认路径在真实 data/ 下，不能让它影响 emit 用例
        silence_env = mock.patch.dict(
            os.environ, {alerts.SILENCE_PATH_ENV: str(self.root / "alert_silence.json")}
        )
        silence_env.start()
        self.addCleanup(silence_env.stop)
        alerts._reset_silence_cache()
        self.addCleanup(alerts._reset_silence_cache)

    def test_emit_lands_in_notify_store_with_company_kind(self) -> None:
        first = alerts.emit("error", alerts.SCHEDULE_FAILED, "调度失败", "detail",
                            throttle_seconds=0)
        self.assertTrue(first["ok"])
        self.assertTrue((self.root / "notifications.json").is_file())
        items = json.loads((self.root / "notifications.json").read_text(encoding="utf-8"))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["kind"], "company")
        self.assertEqual(items[0]["level"], "error")
        self.assertEqual(items[0]["title"], "调度失败")
        self.assertEqual(items[0]["detail"], "detail")
        self.assertEqual(items[0]["extra"]["code"], alerts.SCHEDULE_FAILED)
        self.assertFalse(items[0]["read"])

    def test_list_and_unread_stay_company_only(self) -> None:
        alerts.emit("info", alerts.LIVE_INTENT_EXPIRED, "过期 1", throttle_seconds=0)
        notify.push("daily", "别的模块", level="info", detail="", key="other",
                    throttle_seconds=0)
        self.assertEqual(alerts.unread_count(), 1)
        listed = alerts.list_alerts(limit=10)
        self.assertEqual([item["title"] for item in listed], ["过期 1"])
        notify.mark_read()
        self.assertEqual(alerts.unread_count(), 0)
        self.assertEqual(alerts.list_alerts(limit=10, unread_only=True), [])


# ══════════════════════════════════════════════════════════════════
# 2) outbox：enqueue / flush / 计数
# ══════════════════════════════════════════════════════════════════
class OutboxTestCase(QuietCompanyCase):
    def setUp(self) -> None:
        self.quiet()
        temporary = tempfile.TemporaryDirectory(prefix="company-outbox-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db = CompanyDB(self.root / "company.db", inbox_dir=self.root / "inbox")
        self.addCleanup(self.db.close)
        self.audit = AuditLog(self.db)
        self.inbox = CompanyInbox(self.db)

    def row(self, outbox_id: int = 1):
        return self.db.query_one("SELECT * FROM outbox WHERE id = ?", (outbox_id,))


class OutboxEnqueueTest(OutboxTestCase):
    def test_enqueue_writes_pending_row_and_audit(self) -> None:
        event = make_event(7)
        outbox_id = outbox.enqueue(
            self.db, "risk", event, OSError("disk full"),
            now="2026-11-06T15:00:00+08:00",
        )
        self.assertEqual(outbox_id, 1)
        row = self.row(outbox_id)
        self.assertEqual(row["kind"], "risk")
        self.assertEqual(row["status"], outbox.PENDING)
        self.assertEqual(int(row["attempts"]), 0)
        self.assertEqual(row["next_attempt_at"], "2026-11-06T15:00:00+08:00")
        self.assertEqual(row["created_at"], "2026-11-06T15:00:00+08:00")
        self.assertIn("OSError", row["last_error"])
        self.assertEqual(json.loads(row["payload_json"])["seq"], 7)
        self.assertEqual(outbox.pending_count(self.db), 1)
        self.assertEqual(outbox.failed_count(self.db), 0)
        entries = self.audit.list(10, action=outbox.AUDIT_ENQUEUED)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].actor, "outbox")
        self.assertEqual(entries[0].object_id, "1")

    def test_enqueue_serializes_decimals_to_json_numbers(self) -> None:
        event = make_event(1)
        event["value"] = Decimal("0.12345678")
        outbox_id = outbox.enqueue(self.db, "risk", event, "")
        payload = json.loads(self.row(outbox_id)["payload_json"])
        self.assertIsInstance(payload["value"], float)
        self.assertAlmostEqual(payload["value"], 0.12345678)

    def test_enqueue_rejects_bad_kind_and_event(self) -> None:
        with self.assertRaises(ValidationError):
            outbox.enqueue(self.db, "bogus", make_event(1), "")
        with self.assertRaises(ValidationError):
            outbox.enqueue(self.db, "risk", ["not", "a", "mapping"], "")  # type: ignore[arg-type]
        self.assertEqual(outbox.pending_count(self.db), 0)


class OutboxFlushTest(OutboxTestCase):
    def test_flush_delivers_with_same_seq_id_and_audit(self) -> None:
        event = make_event(42)
        outbox_id = outbox.enqueue(self.db, "risk", event, OSError("x"),
                                   now="2026-11-06T15:00:00+08:00")
        summary = outbox.flush(self.db, self.inbox, now="2026-11-06T15:40:00+08:00")
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(summary["pending"], 0)
        row = self.row(outbox_id)
        self.assertEqual(row["status"], outbox.SENT)
        self.assertEqual(int(row["attempts"]), 0)  # 成功补发不算失败次数
        self.assertEqual(row["last_error"], "")
        lines = self.inbox.read("risk")
        self.assertEqual(len(lines), 1)  # 恰好一次
        self.assertEqual(lines[0]["seq"], 42)
        self.assertEqual(lines[0]["id"], "risk-42")
        self.assertEqual(lines[0]["book"], "alpha")
        self.assertEqual(len(self.audit.list(10, action=outbox.AUDIT_DELIVERED)), 1)
        ok, error = self.audit.verify_chain()
        self.assertTrue(ok, msg=str(error))

    def test_flush_failure_backs_off_and_keeps_pending(self) -> None:
        event = make_event(5)
        outbox_id = outbox.enqueue(self.db, "risk", event, OSError("x"),
                                   now="2026-11-06T15:00:00+08:00")
        fake = RecordingInbox(fail=True)
        summary = outbox.flush(self.db, fake, now="2026-11-06T15:00:00+08:00")
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(fake.calls, 1)
        row = self.row(outbox_id)
        self.assertEqual(row["status"], outbox.PENDING)
        self.assertEqual(int(row["attempts"]), 1)
        self.assertEqual(row["next_attempt_at"], "2026-11-06T15:00:30+08:00")
        self.assertIn("disk full", row["last_error"])
        self.assertEqual(outbox.pending_count(self.db), 1)

    def test_flush_skips_rows_whose_backoff_is_not_reached(self) -> None:
        outbox_id = outbox.enqueue(self.db, "risk", make_event(6), OSError("x"),
                                   now="2026-11-06T15:00:00+08:00")
        outbox.flush(self.db, RecordingInbox(fail=True), now="2026-11-06T15:00:00+08:00")
        # 30 秒退避未到 → 不进 due 集合（不会被调用）
        fake = RecordingInbox()
        summary = outbox.flush(self.db, fake, now="2026-11-06T15:00:10+08:00")
        self.assertEqual((summary["sent"], summary["skipped"]), (0, 0))
        self.assertEqual(fake.events, [])
        self.assertEqual(int(self.row(outbox_id)["attempts"]), 1)
        # 退避到期 → 成功
        summary = outbox.flush(self.db, fake, now="2026-11-06T15:00:31+08:00")
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(len(fake.events), 1)
        self.assertEqual(int(self.row(outbox_id)["attempts"]), 1)

    def test_backoff_grows_with_attempts(self) -> None:
        outbox_id = outbox.enqueue(self.db, "risk", make_event(8), OSError("x"),
                                   now="2026-11-06T15:00:00+08:00")
        fake = RecordingInbox(fail=True)
        outbox.flush(self.db, fake, now="2026-11-06T15:00:00+08:00")
        # 第 1 次失败 → 30s
        self.assertEqual(
            self.row(outbox_id)["next_attempt_at"], "2026-11-06T15:00:30+08:00"
        )
        outbox.flush(self.db, fake, now="2026-11-06T15:00:31+08:00")
        row = self.row(outbox_id)
        self.assertEqual(int(row["attempts"]), 2)
        # 第 2 次失败 → 60s
        self.assertEqual(row["next_attempt_at"], "2026-11-06T15:01:31+08:00")

    def test_attempts_ten_marks_failed_and_alerts(self) -> None:
        outbox_id = outbox.enqueue(self.db, "account", make_event(9, kind="account"),
                                   OSError("x"), now="2026-11-06T15:00:00+08:00")
        self.db.execute("UPDATE outbox SET attempts = 9 WHERE id = ?", (outbox_id,))
        with mock.patch("backend.company.alerts.emit") as emit:
            summary = outbox.flush(self.db, RecordingInbox(fail=True),
                                   now="2026-11-06T15:00:00+08:00")
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["sent"], 0)
        row = self.row(outbox_id)
        self.assertEqual(row["status"], outbox.FAILED)
        self.assertEqual(int(row["attempts"]), 10)
        self.assertEqual(outbox.pending_count(self.db), 0)
        self.assertEqual(outbox.failed_count(self.db), 1)
        emit.assert_called_once()
        self.assertEqual(emit.call_args.args[1], alerts.OUTBOX_FAILED)
        self.assertEqual(emit.call_args.args[0], "error")
        self.assertEqual(emit.call_args.kwargs["extra"]["kind"], "account")
        self.assertEqual(emit.call_args.kwargs["extra"]["attempts"], 10)
        # 终态不再重试
        summary = outbox.flush(self.db, RecordingInbox(), now="2026-11-07T15:00:00+08:00")
        self.assertEqual((summary["sent"], summary["failed"], summary["skipped"]), (0, 0, 0))
        self.assertEqual(self.audit.count(action=outbox.AUDIT_FAILED), 1)

    def test_sent_rows_are_never_resent(self) -> None:
        outbox.enqueue(self.db, "risk", make_event(3), OSError("x"),
                       now="2026-11-06T15:00:00+08:00")
        self.assertEqual(
            outbox.flush(self.db, self.inbox, now="2026-11-06T15:40:00+08:00")["sent"], 1
        )
        again = outbox.flush(self.db, self.inbox, now="2026-11-06T16:40:00+08:00")
        self.assertEqual((again["sent"], again["failed"], again["pending"]), (0, 0, 0))
        self.assertEqual(len(self.inbox.read("risk")), 1)

    def test_two_flushes_only_write_once(self) -> None:
        outbox.enqueue(self.db, "risk", make_event(4), OSError("x"),
                       now="2026-11-06T15:00:00+08:00")
        fake = RecordingInbox()
        first = outbox.flush(self.db, fake, now="2026-11-06T15:40:00+08:00")
        second = outbox.flush(self.db, fake, now="2026-11-06T15:40:00+08:00")
        self.assertEqual((first["sent"], second["sent"]), (1, 0))
        self.assertEqual(len(fake.events), 1)

    def test_flush_respects_limit_and_due_order(self) -> None:
        for seq, at in ((1, "2026-11-06T15:00:00+08:00"),
                        (2, "2026-11-06T15:10:00+08:00"),
                        (3, "2026-11-06T15:20:00+08:00")):
            outbox.enqueue(self.db, "risk", make_event(seq), OSError("x"), now=at)
        fake = RecordingInbox()
        summary = outbox.flush(self.db, fake, now="2026-11-06T15:40:00+08:00", limit=2)
        self.assertEqual(summary["sent"], 2)
        self.assertEqual(summary["pending"], 1)
        self.assertEqual([event["seq"] for _kind, event in fake.events], [1, 2])

    def test_flush_does_not_redeliver_failed_rows(self) -> None:
        outbox_id = outbox.enqueue(self.db, "risk", make_event(10), OSError("x"),
                                   now="2026-11-06T15:00:00+08:00")
        self.db.execute(
            "UPDATE outbox SET status = 'failed', attempts = 10 WHERE id = ?", (outbox_id,)
        )
        fake = RecordingInbox()
        summary = outbox.flush(self.db, fake, now="2026-11-06T15:40:00+08:00")
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(fake.events, [])


# ══════════════════════════════════════════════════════════════════
# 3) inbox × outbox 集成（真实 CompanyInbox）
# ══════════════════════════════════════════════════════════════════
class InboxOutboxIntegrationTest(QuietCompanyCase):
    def setUp(self) -> None:
        self.quiet()
        temporary = tempfile.TemporaryDirectory(prefix="company-p1-inbox-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db = CompanyDB(self.root / "company.db", inbox_dir=self.root / "inbox")
        self.addCleanup(self.db.close)
        self.audit = AuditLog(self.db)
        self.inbox = CompanyInbox(self.db)
        self.paper = PaperAccount(self.db)
        self.risk = RiskEngine(self.db, paper=self.paper)

    # ── 小工具 ──
    def open_book(self, book: str = "alpha") -> str:
        self.paper.open_account(book, "100000")
        return book

    def buy(self, book: str = "alpha", *, at: str = D1 + "T09:35:00") -> None:
        intent = self.paper.submit_intent(
            book, "600000", "buy", 1000, "10.00", f"{book}-buy", "tester"
        )
        self.paper.execute_intent(intent.intent_id, "10.00", "tester", at=at)

    def make_drawdown(self, book: str = "alpha") -> None:
        self.open_book(book)
        self.buy(book)
        self.paper.end_of_day(
            book, "2026-11-03", {"600000": "8.00"}, at="2026-11-03T15:00:00+08:00"
        )
        self.risk.set_book_limits(
            book, {"maxDrawdown": "0.02", **HIGH_LIMITS}
        )

    def stored_event(self, outbox_id: int = 1) -> dict:
        row = self.db.query_one("SELECT * FROM outbox WHERE id = ?", (outbox_id,))
        return json.loads(row["payload_json"])

    # ── 用例 ──
    def test_normal_emit_writes_once_and_leaves_outbox_empty(self) -> None:
        seq = self.inbox.emit_account_event(
            "alpha", "eod", {"nav": 100000.0}, at="2026-11-03T15:00:00+08:00"
        )
        self.assertEqual(seq, 1)
        self.assertEqual(len(self.inbox.read("account")), 1)
        self.assertEqual(outbox.pending_count(self.db), 0)

    def test_append_event_mapping_is_byte_identical(self) -> None:
        event = self.inbox._build_event(
            "alpha", "account", {"nav": 100000.0},
            event_type="account.eod", at="2026-11-03T15:00:00+08:00",
        )
        envelope = self.inbox._envelope(event)
        self.inbox._append_event("account", event)      # 正常路径（InboxEvent）
        self.inbox._append_event("account", envelope)   # outbox 路径（Mapping）
        lines = (self.root / "inbox" / "account-paper.jsonl").read_text(
            encoding="utf-8"
        ).splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], lines[1])  # 逐字节一致 → seq/id 原样写回
        parsed = json.loads(lines[1])
        self.assertEqual(parsed["seq"], event.seq)
        self.assertEqual(parsed["id"], event.event_id)

    def test_risk_emit_failure_enqueues_alerts_then_flush_delivers(self) -> None:
        self.make_drawdown("alpha")
        with mock.patch.object(
            CompanyInbox, "_append_event", side_effect=OSError("disk full")
        ), mock.patch("backend.company.alerts.emit") as emit:
            results = self.risk.evaluate_and_emit(
                "alpha", as_of="2026-11-03T15:05:00+08:00"
            )
        self.assertEqual(len(results), 1)
        _event, seq = results[0]
        self.assertIsNone(seq)
        self.assertEqual(outbox.pending_count(self.db), 1)
        self.assertEqual(self.inbox.read("risk"), [])  # 文件里确实没有
        codes = [call.args[1] for call in emit.call_args_list]
        self.assertIn(alerts.RISK_EMIT_FAILED, codes)
        alert_call = [c for c in emit.call_args_list if c.args[1] == alerts.RISK_EMIT_FAILED][0]
        self.assertEqual(alert_call.args[0], "error")
        self.assertEqual(alert_call.kwargs["extra"]["book"], "alpha")
        # event_emitted 审计仍在（seq 已分配），outbox 存的是同一个信封
        self.assertGreaterEqual(self.audit.count(action="event_emitted"), 1)
        stored = self.stored_event()
        # 恢复后补发：seq/id 不变 + 恰好一行
        summary = outbox.flush(self.db, self.inbox, now="2026-11-06T15:40:00+08:00")
        self.assertEqual(summary["sent"], 1)
        rows = self.inbox.read("risk")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["seq"], stored["seq"])
        self.assertEqual(rows[0]["id"], stored["id"])
        self.assertEqual(outbox.pending_count(self.db), 0)

    def test_paper_eod_failure_enqueues_then_flush_delivers(self) -> None:
        self.open_book("alpha")
        self.buy("alpha")
        with mock.patch.object(
            CompanyInbox, "_append_event", side_effect=OSError("disk full")
        ):
            report = self.paper.end_of_day(
                "alpha", "2026-11-03", {"600000": "11.00"},
                at="2026-11-03T15:00:00+08:00",
            )
        self.assertFalse(report.emitted)
        self.assertIsNone(report.event_seq)
        self.assertEqual(report.nav, Decimal("100989.90"))  # 账本已提交
        self.assertEqual(outbox.pending_count(self.db), 1)
        stored = self.stored_event()
        self.assertEqual(stored["type"], "account.eod")
        summary = outbox.flush(self.db, self.inbox, now="2026-11-06T15:40:00+08:00")
        self.assertEqual(summary["sent"], 1)
        eod = [row for row in self.inbox.read("account") if row["type"] == "account.eod"]
        self.assertEqual(len(eod), 1)
        self.assertEqual(eod[0]["seq"], stored["seq"])
        self.assertEqual(eod[0]["nav_fen"], 10098990)

    def test_one_book_emit_failure_does_not_stop_other_books(self) -> None:
        self.make_drawdown("alpha")
        self.make_drawdown("beta")
        original = CompanyInbox._append_event

        def _book_of(event) -> str:
            if hasattr(event, "book"):
                return str(event.book)
            return str((event or {}).get("book") or "")

        def selective(inbox_self, kind, event):
            if _book_of(event) == "alpha":
                raise OSError("alpha 磁盘满")
            return original(inbox_self, kind, event)

        with mock.patch.object(CompanyInbox, "_append_event", new=selective), \
                mock.patch("backend.company.alerts.emit") as emit:
            for book in ("alpha", "beta"):
                self.risk.evaluate_and_emit(book, as_of="2026-11-03T15:05:00+08:00")
        risk_books = [row["book"] for row in self.inbox.read("risk")]
        self.assertIn("beta", risk_books)
        self.assertNotIn("alpha", risk_books)
        self.assertEqual(outbox.pending_count(self.db), 1)
        self.assertEqual([c.args[1] for c in emit.call_args_list],
                         [alerts.RISK_EMIT_FAILED])
        summary = outbox.flush(self.db, self.inbox, now="2026-11-06T15:40:00+08:00")
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(
            sorted(row["book"] for row in self.inbox.read("risk")), ["alpha", "beta"]
        )

    def test_pending_survives_database_reopen(self) -> None:
        outbox.enqueue(self.db, "risk", make_event(11), OSError("x"),
                       now="2026-11-06T15:00:00+08:00")
        path, inbox_dir = self.db.path, self.db.inbox_dir
        self.db.close()
        reopened = CompanyDB(path, inbox_dir=inbox_dir)
        self.addCleanup(reopened.close)
        self.assertEqual(outbox.pending_count(reopened), 1)
        reopened_inbox = CompanyInbox(reopened)
        summary = outbox.flush(reopened, reopened_inbox, now="2026-11-06T15:40:00+08:00")
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(len(reopened_inbox.read("risk")), 1)

    def test_emit_failure_keeps_event_audit_and_raises_original(self) -> None:
        # 打底层写文件函数：_append_event 会包成 InboxWriteError，emit 仍先入队再抛
        with mock.patch("backend.company.inbox._append_line", side_effect=OSError("io")):
            with self.assertRaises(InboxWriteError):
                self.inbox.emit_account_event(
                    "alpha", "eod", {"nav": 1.0}, at="2026-11-03T15:00:00+08:00"
                )
        self.assertEqual(outbox.pending_count(self.db), 1)
        self.assertEqual(self.audit.count(action="event_emitted"), 1)


# ══════════════════════════════════════════════════════════════════
# 4) 调度器集成：先 flush、状态告警、过期告警、CLI
# ══════════════════════════════════════════════════════════════════
class SchedulerP1TestCase(QuietCompanyCase):
    def setUp(self) -> None:
        self.quiet()
        temporary = tempfile.TemporaryDirectory(prefix="company-p1-sched-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db = CompanyDB(self.root / "company.db", inbox_dir=self.root / "inbox")
        self.addCleanup(self.db.close)
        self.audit = AuditLog(self.db)
        self.inbox = CompanyInbox(self.db)
        self.paper = PaperAccount(self.db)
        self.risk = RiskEngine(self.db, paper=self.paper)
        self.prices = FakePrices()
        self.calendar = TradingCalendar(self.prices, today="2026-12-31")
        self.addCleanup(self.calendar.close)
        self.scheduler = self.make_scheduler()

    def make_scheduler(self, *, calendar=None, now=NOW):
        scheduler = Scheduler(
            db=self.db,
            calendar=self.calendar if calendar is None else calendar,
            cadence=make_cadence(),
            now=now,
            report_dir=self.root / "reports",
        )
        self.addCleanup(scheduler.close)
        return scheduler

    def open_book(self, book: str = "alpha") -> str:
        self.paper.open_account(book, "100000")
        return book

    def buy(self, book: str = "alpha", *, at: str = D1 + "T09:35:00") -> None:
        intent = self.paper.submit_intent(
            book, "600000", "buy", 1000, "10.00", f"{book}-buy", "tester"
        )
        self.paper.execute_intent(intent.intent_id, "10.00", "tester", at=at)

    def enqueue_due(self, seq: int = 21) -> int:
        return outbox.enqueue(self.db, "risk", make_event(seq), OSError("x"),
                              now="2026-11-06T00:30:00+08:00")

    def pending_intent(self, *, requested_at: str, key: str = "k1") -> str:
        intent_id = f"li-{key}"
        self.db.execute(
            "INSERT INTO live_intent(intent_id, book, code, side, qty, price_fen, "
            "reason, evidence_refs_json, status, requested_by, requested_at, "
            "idempotency_key) VALUES(?,?, '600000','buy',100,1000,'test','[]',"
            "'pending','pm',?,?)",
            (intent_id, "live-1", requested_at, key),
        )
        return intent_id


class SchedulerOutboxTest(SchedulerP1TestCase):
    def test_run_due_flushes_outbox_before_phases(self) -> None:
        self.open_book("alpha")
        self.buy("alpha")  # D1 买，D5 有价 → close 能成功
        self.enqueue_due()
        results = self.scheduler.run_due()
        self.assertTrue(results)
        self.assertEqual(outbox.pending_count(self.db), 0)
        self.assertEqual(len(self.inbox.read("risk")), 1)
        self.assertTrue(
            all("outbox: sent=1 pending=0" in result.detail for result in results),
            msg=[result.detail for result in results],
        )

    def test_run_due_flushes_even_when_nothing_is_due(self) -> None:
        self.enqueue_due()
        early = self.make_scheduler(now=datetime(2026, 11, 6, 7, 0))
        results = early.run_due()  # 07:00 没有任何 phase 到点
        self.assertEqual(results, [])
        self.assertEqual(outbox.pending_count(self.db), 0)
        self.assertEqual(len(self.inbox.read("risk")), 1)

    def test_run_phase_detail_includes_outbox_note(self) -> None:
        self.enqueue_due()
        result = self.scheduler.run_phase("close", trade_date=D5)
        self.assertIn("outbox: sent=1 pending=0", result.detail)
        self.assertEqual(outbox.pending_count(self.db), 0)

    def test_dry_run_print_due_does_not_flush(self) -> None:
        self.enqueue_due()
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            self.scheduler.print_due()
        self.assertEqual(outbox.pending_count(self.db), 1)
        self.assertEqual(self.inbox.read("risk"), [])

    def test_flush_outbox_public_method(self) -> None:
        self.enqueue_due()
        summary = self.scheduler.flush_outbox()
        self.assertEqual((summary["sent"], summary["pending"]), (1, 0))
        self.assertEqual(len(self.inbox.read("risk")), 1)


class SchedulerAlertTest(SchedulerP1TestCase):
    def test_failed_phase_emits_error_alert(self) -> None:
        with mock.patch.object(
            Scheduler, "_run_actions", side_effect=RuntimeError("kaboom")
        ), mock.patch("backend.company.alerts.emit") as emit:
            result = self.scheduler.run_phase("close", trade_date=D5)
        self.assertEqual(result.status, "failed")
        emit.assert_called_once()
        self.assertEqual(emit.call_args.args[0], "error")
        self.assertEqual(emit.call_args.args[1], alerts.SCHEDULE_FAILED)
        self.assertEqual(emit.call_args.kwargs["key"], f"close:{D5}")
        self.assertEqual(emit.call_args.kwargs["extra"]["phase"], "close")

    def test_partial_phase_emits_warn_alert(self) -> None:
        # 600000 在 D5 没有收盘价 → eod_paper skipped → 整体 partial
        calendar = TradingCalendar(
            FakePrices({("600000", D1): "10.00", ("000001", D5): "11.00"}),
            today="2026-12-31",
        )
        self.addCleanup(calendar.close)
        scheduler = self.make_scheduler(calendar=calendar)
        self.open_book("alpha")
        self.buy("alpha")
        with mock.patch("backend.company.alerts.emit") as emit:
            result = scheduler.run_phase("close", trade_date=D5)
        self.assertEqual(result.status, "partial")
        emit.assert_called_once()
        self.assertEqual(emit.call_args.args[0], "warn")
        self.assertEqual(emit.call_args.args[1], alerts.SCHEDULE_PARTIAL)
        self.assertIn("missing_price", result.detail)

    def test_ok_phase_emits_no_alert(self) -> None:
        self.open_book("alpha")
        self.buy("alpha")
        with mock.patch("backend.company.alerts.emit") as emit:
            result = self.scheduler.run_phase("close", trade_date=D5)
        self.assertEqual(result.status, "ok")
        emit.assert_not_called()

    def test_weekly_success_emits_no_alert(self) -> None:
        with mock.patch("backend.company.alerts.emit") as emit:
            result = self.scheduler.run_phase("weekly", trade_date=D5)
        self.assertEqual(result.status, "ok")
        emit.assert_not_called()

    def test_live_intent_expiry_emits_info_alert(self) -> None:
        self.pending_intent(requested_at="2026-11-04T10:00:00+08:00")
        with mock.patch("backend.company.alerts.emit") as emit:
            result = self.scheduler.run_phase("pre_open", trade_date=D5)
        self.assertEqual(result.status, "ok")
        self.assertIn("expired=1", result.detail)
        calls = [c for c in emit.call_args_list if c.args[1] == alerts.LIVE_INTENT_EXPIRED]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].args[0], "info")
        self.assertEqual(calls[0].kwargs["extra"]["count"], 1)


# ══════════════════════════════════════════════════════════════════
# 5) schema v3 → v5 迁移（P1 的 v3→v4 并入当前版本）
# ══════════════════════════════════════════════════════════════════
class OutboxMigrationTest(QuietCompanyCase):
    def setUp(self) -> None:
        self.quiet()
        temporary = tempfile.TemporaryDirectory(prefix="company-p1-mig-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "company.db"
        self.inbox_dir = self.root / "inbox"

    def _tables(self, db: CompanyDB) -> set[str]:
        return {
            str(row["name"])
            for row in db.query("SELECT name FROM sqlite_master WHERE type = 'table'")
        }

    def _seed_v3(self) -> str:
        db = CompanyDB(self.path, inbox_dir=self.inbox_dir)
        paper = PaperAccount(db, emit_events=False)
        paper.open_account("alpha", "100000", actor="tester")
        intent = paper.submit_intent("alpha", "600000", "buy", 100, "10.00", "v3-key",
                                     "tester")
        paper.execute_intent(intent.intent_id, "10.00", "broker", at="2026-11-03T09:35:00")
        db.execute(
            "INSERT INTO schedule_run(run_key, phase, trade_date, status, detail, "
            "started_at, finished_at, actor, attempt) "
            "VALUES(?,'close',?,'ok','v3-detail','a','b','scheduler',3)",
            (f"close:{D5}", D5),
        )
        db.execute("DROP TABLE outbox")
        db.execute("UPDATE meta SET v = 'company-db-v3' WHERE k = 'schema_version'")
        db.close()
        return intent.intent_id

    def test_v3_database_migrates_to_v5_and_keeps_data(self) -> None:
        intent_id = self._seed_v3()
        migrated = CompanyDB(self.path, inbox_dir=self.inbox_dir)
        try:
            self.assertEqual(migrated.schema_version(), "company-db-v5")
            self.assertEqual(SCHEMA_VERSION, "company-db-v5")
            # 旧数据仍可读
            self.assertEqual(migrated.require_book("alpha")["state"], "paper")
            self.assertEqual(
                PaperAccount(migrated, emit_events=False).get_intent(intent_id).status,
                "filled",
            )
            row = migrated.query_one(
                "SELECT * FROM schedule_run WHERE run_key = ?", (f"close:{D5}",)
            )
            self.assertEqual(row["detail"], "v3-detail")
            self.assertEqual(int(row["attempt"]), 3)
            # 新表存在且可用
            self.assertIn("outbox", self._tables(migrated))
            self.assertEqual(migrated.scalar("SELECT COUNT(*) FROM outbox"), 0)
            outbox.enqueue(migrated, "risk", make_event(1), OSError("x"))
            self.assertEqual(outbox.pending_count(migrated), 1)
            # 迁移审计恰好一条 + 哈希链完整
            entries = AuditLog(migrated).list(50, action="schema_migrated")
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].object_id, "schema_version")
            ok, error = AuditLog(migrated).verify_chain()
            self.assertTrue(ok, msg=str(error))
        finally:
            migrated.close()

    def test_reopen_after_migration_is_idempotent(self) -> None:
        self._seed_v3()
        first = CompanyDB(self.path, inbox_dir=self.inbox_dir)
        self.assertEqual(len(AuditLog(first).list(50, action="schema_migrated")), 1)
        first.close()
        again = CompanyDB(self.path, inbox_dir=self.inbox_dir)
        try:
            self.assertEqual(again.schema_version(), SCHEMA_VERSION)
            self.assertEqual(len(AuditLog(again).list(50, action="schema_migrated")), 1)
            self.assertIn("outbox", self._tables(again))
        finally:
            again.close()

    def test_outbox_check_constraints(self) -> None:
        db = CompanyDB(self.path, inbox_dir=self.inbox_dir)
        self.addCleanup(db.close)
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO outbox(kind, payload_json, next_attempt_at, created_at, "
                "updated_at) VALUES('bogus','{}','x','x','x')"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO outbox(kind, payload_json, status, next_attempt_at, "
                "created_at, updated_at) VALUES('risk','{}','bogus','x','x','x')"
            )


# ══════════════════════════════════════════════════════════════════
# 6) CLI：--flush-outbox
# ══════════════════════════════════════════════════════════════════
class FlushOutboxCliTest(QuietCompanyCase):
    def setUp(self) -> None:
        self.quiet()
        temporary = tempfile.TemporaryDirectory(prefix="company-p1-cli-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db_path = self.root / "company.db"
        # 用默认 inbox 目录（<db parent>/company_inbox），CLI 新建的 Scheduler 也用它
        self.db = CompanyDB(self.db_path)
        self.addCleanup(self.db.close)
        self.inbox = CompanyInbox(self.db)
        # 历史时间戳 → 无论「真实今天」是哪天，CLI（now=None）都会把它当到期
        outbox.enqueue(self.db, "risk", make_event(31), OSError("x"),
                       now="2020-01-01T00:00:00+08:00")

    def test_main_flush_outbox_prints_counts(self) -> None:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = main(["--flush-outbox", "--db", str(self.db_path)])
        output = buffer.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("outbox: sent=1 pending=0", output)
        self.assertEqual(outbox.pending_count(self.db), 0)
        self.assertEqual(len(self.inbox.read("risk")), 1)

    def test_module_cli_flush_outbox_subprocess(self) -> None:
        env = os.environ.copy()
        env.update(
            {
                "PYTHONPATH": str(REPO_ROOT),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
        )
        for key in ("SC_COMPANY_DB", "SC_COMPANY_INBOX"):
            env.pop(key, None)
        process = subprocess.run(
            [PYTHON, "-m", "backend.company.scheduler", "--flush-outbox",
             "--db", str(self.db_path)],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(process.returncode, 0,
                         msg=f"stdout={process.stdout}\nstderr={process.stderr}")
        self.assertIn("outbox: sent=1 pending=0", process.stdout)
        self.assertEqual(len(self.inbox.read("risk")), 1)


if __name__ == "__main__":
    unittest.main()
