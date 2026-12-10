# -*- coding: utf-8 -*-
"""P3 的 unittest：模型监控事件生产者（``model_monitor``）+ outbox 终态重放。

范围（纯标准库；**临时公司库 + 临时指标文件**，绝不打开仓库 ``data/``）：

1. **model_monitor**：缺文件/空文件、坏行跳过、正常事件与游标、重启不重复、
   状态机（同状态不重发 / state 变化 / breach 恶化 / recovered）、多策略互不串状态、
   半行不消费、文件截断自愈、告警（mock ``alerts.emit``）、v4 → v5 迁移；
2. **scheduler 集成**：close 链末尾 ``model_check`` 的 detail、feed 缺失仍 ok、
   check 抛错只让 phase 变 ``partial``、``Scheduler.check_models`` 便捷方法；
3. **outbox 终态重放**：``list_failed`` / ``replay_failed``（全部、指定 id、不存在 id、
   pending 不受影响、发件失败留在 pending、``outbox_replayed`` 审计）；
4. **CLI**：``--outbox-list`` / ``--outbox-replay --id`` / ``--check-models``。

运行::

    cd D:\\小光工作区\\projects\\stock-classroom
    C:\\Python314\\python.exe -m unittest backend.company.tests.test_p3 -v
"""
from __future__ import annotations

import contextlib
import io
import json
import logging
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from backend.company import (
    AuditLog,
    CompanyDB,
    CompanyInbox,
    SCHEMA_VERSION,
)
from backend.company import alerts, model_monitor, outbox
from backend.company.scheduler import CadenceProvider, Scheduler, main

D = "2026-11-04"
NOW = datetime(2026, 11, 4, 16, 0)
INBOX_DIRNAME = "company_inbox"  # 与 CompanyDB 的默认目录一致（CLI 打开同一库时指向同一 inbox）


# ══════════════════════════════════════════════════════════════════
# 夹具
# ══════════════════════════════════════════════════════════════════
def metric(
    *,
    id: str = "m1",
    at: str = "2026-11-04T15:10:00+08:00",
    strategy: str = "S-REV",
    name: str = "ic",
    value: float = 0.008,
    threshold: float = 0.02,
    state: str = "breach",
    detail: str | None = "IC 低于阈值",
) -> dict:
    """造一条指标记录（字段名与 feed 契约一致）。"""
    row = {
        "id": id,
        "at": at,
        "strategy": strategy,
        "metric": name,
        "value": value,
        "threshold": threshold,
        "state": state,
    }
    if detail is not None:
        row["detail"] = detail
    return row


def json_line(row: object) -> str:
    return json.dumps(row, ensure_ascii=False)


class BaseCase(unittest.TestCase):
    """临时库 + 临时 inbox + 静音日志 + mock 告警。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="company-p3-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "company.db"
        self.inbox_dir = self.root / INBOX_DIRNAME
        self.db = CompanyDB(self.path, inbox_dir=self.inbox_dir)
        self.addCleanup(self.db.close)
        self.inbox = CompanyInbox(self.db)
        self.feed = self.root / model_monitor.FEED_FILENAME

        package_logger = logging.getLogger("backend.company")
        previous = package_logger.level
        package_logger.setLevel(logging.CRITICAL)
        self.addCleanup(package_logger.setLevel, previous)

        patcher = mock.patch("backend.company.alerts.emit", return_value={"ok": True})
        self.alert = patcher.start()
        self.addCleanup(patcher.stop)

    # ── feed 写入 ──
    def write_rows(self, *rows: object) -> None:
        text = "".join(json_line(row) + "\n" for row in rows)
        self.feed.write_text(text, encoding="utf-8")

    def append_rows(self, *rows: object) -> None:
        with open(self.feed, "a", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json_line(row) + "\n")

    def append_text(self, text: str) -> None:
        with open(self.feed, "a", encoding="utf-8") as handle:
            handle.write(text)

    # ── 断言辅助 ──
    def cursor(self):
        return self.db.query_one(
            "SELECT * FROM model_metric_cursor WHERE source = ?",
            (model_monitor.source_key(self.feed),),
        )

    def model_events(self) -> list[dict]:
        return self.inbox.read("model")

    def check(self, **kwargs):
        kwargs.setdefault("now", NOW)
        return model_monitor.check(self.db, self.inbox, **kwargs)


# ══════════════════════════════════════════════════════════════════
# 1) feed 读取与游标
# ══════════════════════════════════════════════════════════════════
class FeedReadTest(BaseCase):
    def test_missing_feed_returns_zero_without_error(self) -> None:
        result = model_monitor.check(self.db, self.inbox, now=NOW)
        self.assertEqual(result["read"], 0)
        self.assertEqual(result["emitted"], 0)
        self.assertEqual(result["skipped"], 0)
        self.assertEqual(result["offset"], 0)
        self.assertTrue(result["missing"])
        self.assertFalse(self.feed.exists())
        self.assertEqual(self.model_events(), [])
        self.assertIsNone(self.cursor())

    def test_empty_feed_reads_zero_and_creates_cursor(self) -> None:
        self.feed.write_text("", encoding="utf-8")
        entries, offset = model_monitor.read_feed(self.feed)
        self.assertEqual((list(entries), offset), ([], 0))
        self.assertFalse(entries.missing)
        result = self.check()
        self.assertFalse(result.get("missing"))
        self.assertEqual(result["read"], 0)
        self.assertEqual(result["offset"], 0)
        row = self.cursor()
        self.assertIsNotNone(row)
        self.assertEqual(int(row["offset"]), 0)

    def test_bad_lines_are_skipped(self) -> None:
        good = metric()
        self.feed.write_text(
            "not json\n"
            + "[]\n"
            + json_line({k: v for k, v in metric(id="m2").items() if k != "state"}) + "\n"
            + json_line(metric(id="m3", name="sharpe")) + "\n"
            + json_line(metric(id="m4", state="watch")) + "\n"
            + json_line(metric(id="m5", value="abc")) + "\n"
            + json_line(good) + "\n",
            encoding="utf-8",
        )
        result = self.check()
        self.assertEqual(result["read"], 1)
        self.assertEqual(result["emitted"], 1)
        self.assertEqual(result["skipped"], 6)
        self.assertEqual(result["offset"], self.feed.stat().st_size)
        self.assertEqual(len(self.model_events()), 1)

    def test_valid_entry_emits_event_and_advances_cursor(self) -> None:
        self.write_rows(metric())
        result = self.check()
        self.assertEqual(result["read"], 1)
        self.assertEqual(result["emitted"], 1)
        self.assertEqual(result["skipped"], 0)
        self.assertEqual(result["offset"], self.feed.stat().st_size)
        events = self.model_events()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event["strategy"], "S-REV")
        self.assertEqual(event["metric"], "ic")
        self.assertEqual(event["state"], "breach")
        self.assertAlmostEqual(event["value"], 0.008)
        self.assertAlmostEqual(event["threshold"], 0.02)
        self.assertEqual(event["id"], "model-1")
        self.assertEqual(event["type"], "model.breach")
        self.assertEqual(event["thread"], "model:S-REV:ic")
        self.assertEqual(event["book"], "")
        self.assertEqual(event["feed_id"], "m1")
        row = self.cursor()
        self.assertEqual(int(row["offset"]), self.feed.stat().st_size)
        self.assertEqual(json.loads(row["last_state"]), {"S-REV|ic": "breach"})
        self.assertIn("S-REV|ic", json.loads(row["last_value"]))
        # 发件仍走 inbox 的 event_emitted 审计
        self.assertEqual(AuditLog(self.db).count(action="event_emitted"), 1)

    def test_restart_does_not_replay(self) -> None:
        self.write_rows(metric())
        self.assertEqual(self.check()["emitted"], 1)
        first_offset = self.feed.stat().st_size
        self.db.close()
        self.db = CompanyDB(self.path, inbox_dir=self.inbox_dir)
        self.addCleanup(self.db.close)
        self.inbox = CompanyInbox(self.db)
        result = self.check()
        self.assertEqual(result["read"], 0)
        self.assertEqual(result["emitted"], 0)
        self.assertEqual(result["offset"], first_offset)
        self.assertEqual(len(self.model_events()), 1)

    def test_partial_tail_line_is_not_consumed(self) -> None:
        first = json_line(metric(id="m1"))
        second = json_line(
            metric(id="m2", state="recovered", value=0.03, at="2026-11-04T15:11:00+08:00")
        )
        self.feed.write_bytes((first + "\n" + second[:10]).encode("utf-8"))
        result = self.check()
        self.assertEqual(result["read"], 1)
        self.assertEqual(result["emitted"], 1)
        self.assertEqual(result["offset"], len((first + "\n").encode("utf-8")))  # 只消费完整行
        self.append_text(second[10:] + "\n")
        result = self.check()
        self.assertEqual(result["read"], 1)
        self.assertEqual(result["emitted"], 1)
        self.assertEqual(result["offset"], self.feed.stat().st_size)
        self.assertEqual([event["state"] for event in self.model_events()],
                         ["breach", "recovered"])

    def test_truncated_feed_is_rescanned(self) -> None:
        self.write_rows(metric(id="m1", detail="x" * 200))
        self.assertEqual(self.check()["emitted"], 1)
        # 重写成一个更短的文件：offset > size → 从 0 重扫
        self.feed.write_text(
            json_line(metric(id="m2", state="recovered", value=0.03)) + "\n",
            encoding="utf-8",
        )
        result = self.check()
        self.assertEqual(result["read"], 1)
        self.assertEqual(result["emitted"], 1)
        self.assertEqual(result["offset"], self.feed.stat().st_size)
        self.assertEqual([event["state"] for event in self.model_events()],
                         ["breach", "recovered"])

    def test_read_feed_returns_tuple_and_metadata(self) -> None:
        self.write_rows(metric(), {"id": "bad"})
        entries, offset = model_monitor.read_feed(self.feed)
        self.assertIsInstance(entries, list)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries.skipped, 1)
        self.assertEqual(offset, self.feed.stat().st_size)
        # 显式 offset=0 与默认一致；offset=size 读不到东西
        self.assertEqual(model_monitor.read_feed(self.feed, offset)[1], offset)

    def test_env_override_and_explicit_path(self) -> None:
        other = self.root / "elsewhere.jsonl"
        other.write_text(json_line(metric(id="env-1")) + "\n", encoding="utf-8")
        with mock.patch.dict("os.environ", {model_monitor.FEED_ENV: str(other)}):
            self.assertEqual(model_monitor.default_path(self.db), other)
            result = model_monitor.check(self.db, self.inbox, now=NOW)
        self.assertEqual(result["emitted"], 1)
        self.assertEqual(self.model_events()[0]["feed_id"], "env-1")

        explicit = self.root / "explicit.jsonl"
        explicit.write_text(json_line(metric(id="ex-1", state="recovered",
                                             value=0.05)) + "\n", encoding="utf-8")
        result = model_monitor.check(self.db, self.inbox, path=explicit, now=NOW)
        self.assertEqual(result["emitted"], 1)
        self.assertEqual(self.model_events()[-1]["feed_id"], "ex-1")


# ══════════════════════════════════════════════════════════════════
# 2) 状态机 / 去重
# ══════════════════════════════════════════════════════════════════
class StateMachineTest(BaseCase):
    def test_same_state_and_value_is_not_repeated(self) -> None:
        self.write_rows(metric(id="m1"), metric(id="m2"))
        result = self.check()
        self.assertEqual(result["read"], 2)
        self.assertEqual(result["emitted"], 1)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(len(self.model_events()), 1)

    def test_state_change_emits(self) -> None:
        self.write_rows(
            metric(id="m1", state="breach"),
            metric(id="m2", state="recovered", value=0.03, at="2026-11-04T15:11:00+08:00"),
        )
        result = self.check()
        self.assertEqual(result["emitted"], 2)
        self.assertEqual([event["state"] for event in self.model_events()],
                         ["breach", "recovered"])

    def test_breach_worsening_emits(self) -> None:
        self.write_rows(
            metric(id="m1", value=0.008),
            metric(id="m2", value=0.004, at="2026-11-04T15:11:00+08:00"),
        )
        result = self.check()
        self.assertEqual(result["emitted"], 2)
        self.assertAlmostEqual(self.model_events()[-1]["value"], 0.004)

    def test_breach_improving_is_skipped(self) -> None:
        self.write_rows(
            metric(id="m1", value=0.008),
            metric(id="m2", value=0.012, at="2026-11-04T15:11:00+08:00"),
        )
        result = self.check()
        self.assertEqual(result["read"], 2)
        self.assertEqual(result["emitted"], 1)
        self.assertEqual(result["skipped"], 1)

    def test_repeated_recovered_is_skipped(self) -> None:
        self.write_rows(
            metric(id="m1", state="breach"),
            metric(id="m2", state="recovered", value=0.03, at="2026-11-04T15:11:00+08:00"),
            metric(id="m3", state="recovered", value=0.04, at="2026-11-04T15:12:00+08:00"),
        )
        result = self.check()
        self.assertEqual(result["emitted"], 2)
        self.assertEqual(result["skipped"], 1)

    def test_upward_metric_severity_works(self) -> None:
        # drift 越高越差：0.30 → 0.40 是恶化（发），0.40 → 0.35 是改善（不发）
        self.write_rows(
            metric(id="m1", name="drift", value=0.30, threshold=0.25),
            metric(id="m2", name="drift", value=0.40, threshold=0.25,
                   at="2026-11-04T15:11:00+08:00"),
        )
        self.assertEqual(self.check()["emitted"], 2)
        self.write_rows(
            metric(id="m3", name="drift", value=0.35, threshold=0.25,
                   at="2026-11-04T15:12:00+08:00")
        )
        # 文件变短 → 从头重扫；m3 与上次 0.40 比是改善 → 不发
        result = self.check()
        self.assertEqual(result["read"], 1)
        self.assertEqual(result["emitted"], 0)
        self.assertEqual(result["skipped"], 1)

    def test_multiple_strategies_keep_independent_state(self) -> None:
        self.write_rows(
            metric(id="a1", strategy="S-A", value=0.008),
            metric(id="b1", strategy="S-B", value=0.009),
        )
        self.assertEqual(self.check()["emitted"], 2)
        self.append_rows(
            metric(id="a2", strategy="S-A", value=0.008,
                   at="2026-11-04T15:11:00+08:00"),
            metric(id="b2", strategy="S-B", state="recovered", value=0.05,
                   at="2026-11-04T15:11:00+08:00"),
        )
        result = self.check()
        self.assertEqual(result["read"], 2)
        self.assertEqual(result["emitted"], 1)  # 只有 B 的 recovered
        self.assertEqual(result["skipped"], 1)  # A 状态/值都没变
        self.assertEqual(self.model_events()[-1]["thread"], "model:S-B:ic")

    def test_value_text_is_stored_in_cursor(self) -> None:
        self.write_rows(metric(value=0.008))
        self.check()
        row = self.cursor()
        self.assertEqual(json.loads(row["last_value"]), {"S-REV|ic": "0.008"})


# ══════════════════════════════════════════════════════════════════
# 3) 告警
# ══════════════════════════════════════════════════════════════════
class AlertTest(BaseCase):
    def test_first_breach_is_warn(self) -> None:
        self.write_rows(metric())
        result = self.check()
        self.assertEqual(result["alerts"], 1)
        self.alert.assert_called_once()
        call = self.alert.call_args
        self.assertEqual(call.args[0], "warn")
        self.assertEqual(call.args[1], alerts.MODEL_METRIC_BREACH)
        self.assertEqual(call.kwargs["key"], "S-REV:ic")
        self.assertEqual(call.kwargs["extra"]["state"], "breach")
        self.assertEqual(call.kwargs["extra"]["feed_id"], "m1")
        self.assertEqual(call.kwargs["throttle_seconds"], 0)

    def test_worsening_breach_is_error(self) -> None:
        self.write_rows(
            metric(id="m1", value=0.008),
            metric(id="m2", value=0.004, at="2026-11-04T15:11:00+08:00"),
        )
        self.check()
        self.assertEqual(self.alert.call_count, 2)
        self.assertEqual(self.alert.call_args_list[0].args[0], "warn")
        self.assertEqual(self.alert.call_args_list[1].args[0], "error")
        self.assertEqual(
            self.alert.call_args_list[1].kwargs["extra"]["value"], 0.004
        )

    def test_recovered_is_info(self) -> None:
        self.write_rows(metric(id="m1", state="recovered", value=0.03))
        self.check()
        call = self.alert.call_args
        self.assertEqual(call.args[0], "info")
        self.assertEqual(call.args[1], alerts.MODEL_METRIC_RECOVERED)

    def test_no_alert_when_deduped(self) -> None:
        self.write_rows(metric(id="m1"), metric(id="m2"))
        result = self.check()
        self.assertEqual(result["emitted"], 1)
        self.assertEqual(self.alert.call_count, 1)

    def test_alert_failure_does_not_break_emission(self) -> None:
        self.alert.side_effect = RuntimeError("notify down")
        self.write_rows(metric())
        result = self.check()
        self.assertEqual(result["emitted"], 1)
        self.assertEqual(result["alerts"], 0)
        self.assertEqual(len(self.model_events()), 1)


# ══════════════════════════════════════════════════════════════════
# 4) schema v4 → v5 迁移
# ══════════════════════════════════════════════════════════════════
class CursorMigrationTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="company-p3-mig-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "company.db"
        self.inbox_dir = self.root / INBOX_DIRNAME
        self.feed = self.root / model_monitor.FEED_FILENAME
        package_logger = logging.getLogger("backend.company")
        previous = package_logger.level
        package_logger.setLevel(logging.CRITICAL)
        self.addCleanup(package_logger.setLevel, previous)
        # 迁移用例也会跑一次 model_monitor.check（feed 是 breach）→ 必须静音告警，
        # 否则会写真实 data/notifications.json。
        patcher = mock.patch("backend.company.alerts.emit", return_value={"ok": True})
        self.alert = patcher.start()
        self.addCleanup(patcher.stop)

    def _tables(self, db: CompanyDB) -> set[str]:
        return {
            str(row["name"])
            for row in db.query("SELECT name FROM sqlite_master WHERE type = 'table'")
        }

    def _seed_v4(self) -> None:
        db = CompanyDB(self.path, inbox_dir=self.inbox_dir)
        try:
            db.execute(
                "INSERT INTO schedule_run(run_key, phase, trade_date, status, detail, "
                "started_at, finished_at, actor, attempt) "
                "VALUES(?,'close',?,'ok','v4-detail','a','b','scheduler',2)",
                (f"close:{D}", D),
            )
            event = {
                "seq": 1,
                "id": "model-1",
                "at": "2026-11-03T15:10:00+08:00",
                "book": "",
                "type": "model.breach",
                "thread": "model:S-REV:ic",
                "strategy": "S-REV",
                "metric": "ic",
                "value": 0.008,
                "threshold": 0.02,
                "state": "breach",
            }
            outbox.enqueue(db, "model", event, OSError("old disk full"))
            # 模拟 P1 的 v4 库：没有游标表，版本号是 v4
            db.execute("DROP TABLE model_metric_cursor")
            db.execute("UPDATE meta SET v = 'company-db-v4' WHERE k = 'schema_version'")
        finally:
            db.close()

    def test_v4_database_migrates_to_v5_and_keeps_data(self) -> None:
        self._seed_v4()
        migrated = CompanyDB(self.path, inbox_dir=self.inbox_dir)
        try:
            self.assertEqual(migrated.schema_version(), "company-db-v5")
            self.assertEqual(SCHEMA_VERSION, "company-db-v5")
            tables = self._tables(migrated)
            self.assertIn("model_metric_cursor", tables)
            columns = {
                str(row["name"])
                for row in migrated.query("PRAGMA table_info(model_metric_cursor)")
            }
            self.assertTrue(
                {"source", "offset", "updated_at", "last_state", "last_value"}
                <= columns
            )
            # 旧数据保留
            row = migrated.query_one(
                "SELECT * FROM schedule_run WHERE run_key = ?", (f"close:{D}",)
            )
            self.assertEqual(row["detail"], "v4-detail")
            self.assertEqual(int(row["attempt"]), 2)
            self.assertEqual(migrated.scalar("SELECT COUNT(*) FROM outbox"), 1)
            self.assertEqual(outbox.failed_count(migrated), 0)
            self.assertEqual(outbox.pending_count(migrated), 1)
            # 迁移审计一条 + 哈希链完整
            entries = AuditLog(migrated).list(50, action="schema_migrated")
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].object_id, "schema_version")
            ok, error = AuditLog(migrated).verify_chain()
            self.assertTrue(ok, msg=str(error))
            # 新表马上可用
            self.feed.write_text(
                json_line(metric(id="m1")) + "\n", encoding="utf-8"
            )
            result = model_monitor.check(migrated, now=NOW)
            self.assertEqual(result["emitted"], 1)
            self.assertIsNotNone(
                migrated.query_one(
                    "SELECT * FROM model_metric_cursor WHERE source = ?",
                    (model_monitor.source_key(self.feed),),
                )
            )
        finally:
            migrated.close()

    def test_reopen_after_migration_is_idempotent(self) -> None:
        self._seed_v4()
        first = CompanyDB(self.path, inbox_dir=self.inbox_dir)
        self.assertEqual(len(AuditLog(first).list(50, action="schema_migrated")), 1)
        first.close()
        again = CompanyDB(self.path, inbox_dir=self.inbox_dir)
        try:
            self.assertEqual(again.schema_version(), SCHEMA_VERSION)
            self.assertEqual(len(AuditLog(again).list(50, action="schema_migrated")), 1)
            self.assertIn("model_metric_cursor", self._tables(again))
            self.assertEqual(again.scalar("SELECT COUNT(*) FROM outbox"), 1)
        finally:
            again.close()


# ══════════════════════════════════════════════════════════════════
# 5) outbox 终态重放
# ══════════════════════════════════════════════════════════════════
def outbox_event(seq: int, *, kind: str = "model") -> dict:
    return {
        "seq": seq,
        "id": f"{kind}-{seq}",
        "at": "2026-11-04T15:10:00+08:00",
        "book": "",
        "type": "model.breach",
        "thread": "model:S-REV:ic",
        "strategy": "S-REV",
        "metric": "ic",
        "value": 0.008,
        "threshold": 0.02,
        "state": "breach",
    }


class OutboxReplayTest(BaseCase):
    def seed_failed(self, seq: int = 1) -> int:
        outbox_id = outbox.enqueue(
            self.db, "model", outbox_event(seq), OSError("disk full")
        )
        self.db.execute(
            "UPDATE outbox SET status = 'failed', attempts = 10, last_error = 'boom' "
            "WHERE id = ?",
            (outbox_id,),
        )
        return outbox_id

    def test_list_failed_empty(self) -> None:
        self.assertEqual(outbox.list_failed(self.db), [])

    def test_list_failed_returns_row_summary(self) -> None:
        outbox_id = self.seed_failed(7)
        rows = outbox.list_failed(self.db)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["id"], outbox_id)
        self.assertEqual(row["kind"], "model")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 10)
        self.assertEqual(row["last_error"], "boom")
        self.assertEqual(row["event_id"], "model-7")
        self.assertEqual(row["seq"], 7)

    def test_replay_failed_resets_and_sends(self) -> None:
        outbox_id = self.seed_failed(1)
        summary = outbox.replay_failed(self.db, self.inbox, now=NOW)
        self.assertEqual(summary["replayed"], 1)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(summary["pending"], 0)
        self.assertEqual(summary["errors"], [])
        row = self.db.query_one("SELECT * FROM outbox WHERE id = ?", (outbox_id,))
        self.assertEqual(row["status"], "sent")
        self.assertEqual(int(row["attempts"]), 0)
        self.assertEqual(row["last_error"], "")
        events = self.model_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["id"], "model-1")

    def test_replay_only_selected_ids(self) -> None:
        first = self.seed_failed(1)
        second = self.seed_failed(2)
        summary = outbox.replay_failed(
            self.db, self.inbox, ids=[second], now=NOW
        )
        self.assertEqual(summary["replayed"], 1)
        self.assertEqual(summary["sent"], 1)
        statuses = {
            int(row["id"]): str(row["status"])
            for row in self.db.query("SELECT id, status FROM outbox ORDER BY id")
        }
        self.assertEqual(statuses[first], "failed")
        self.assertEqual(statuses[second], "sent")
        self.assertEqual([event["id"] for event in self.model_events()], ["model-2"])

    def test_replay_unknown_id_is_ignored(self) -> None:
        self.seed_failed(1)
        summary = outbox.replay_failed(self.db, self.inbox, ids=[999], now=NOW)
        self.assertEqual(summary["replayed"], 0)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(summary["pending"], 0)
        self.assertEqual(summary["errors"], [])
        self.assertEqual(len(outbox.list_failed(self.db)), 1)
        self.assertEqual(self.model_events(), [])
        self.assertEqual(AuditLog(self.db).count(action="outbox_replayed"), 0)

    def test_replay_does_not_touch_pending(self) -> None:
        failed_id = self.seed_failed(1)
        pending_id = outbox.enqueue(
            self.db, "model", outbox_event(2), OSError("x")
        )
        self.db.execute(
            "UPDATE outbox SET next_attempt_at = '2030-01-01T00:00:00+08:00' "
            "WHERE id = ?",
            (pending_id,),
        )
        summary = outbox.replay_failed(self.db, self.inbox, now=NOW)
        self.assertEqual(summary["replayed"], 1)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(summary["pending"], 1)
        row = self.db.query_one("SELECT * FROM outbox WHERE id = ?", (failed_id,))
        self.assertEqual(row["status"], "sent")
        self.assertEqual(len(self.model_events()), 1)

    def test_replay_writes_audit(self) -> None:
        outbox_id = self.seed_failed(1)
        outbox.replay_failed(self.db, self.inbox, now=NOW)
        entries = AuditLog(self.db).list(50, action="outbox_replayed")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].actor, outbox.AUDIT_ACTOR)
        self.assertEqual(entries[0].object_type, "outbox")
        self.assertEqual(entries[0].object_id, str(outbox_id))
        ok, error = AuditLog(self.db).verify_chain()
        self.assertTrue(ok, msg=str(error))

    def test_replay_failure_leaves_pending(self) -> None:
        outbox_id = self.seed_failed(1)
        with mock.patch.object(
            self.inbox, "_append_event", side_effect=OSError("still locked")
        ):
            summary = outbox.replay_failed(self.db, self.inbox, now=NOW)
        self.assertEqual(summary["replayed"], 1)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(summary["pending"], 1)
        self.assertEqual(len(summary["errors"]), 1)
        row = self.db.query_one("SELECT * FROM outbox WHERE id = ?", (outbox_id,))
        self.assertEqual(row["status"], "pending")
        self.assertEqual(int(row["attempts"]), 1)
        self.assertIn("still locked", row["last_error"])
        self.assertEqual(self.model_events(), [])

    def test_replay_sends_nothing_again_when_already_sent(self) -> None:
        self.seed_failed(1)
        outbox.replay_failed(self.db, self.inbox, now=NOW)
        summary = outbox.replay_failed(self.db, self.inbox, now=NOW)
        self.assertEqual(summary["replayed"], 0)
        self.assertEqual(summary["sent"], 0)
        self.assertEqual(len(self.model_events()), 1)


# ══════════════════════════════════════════════════════════════════
# 6) 调度器集成
# ══════════════════════════════════════════════════════════════════
class AlwaysOpenCalendar:
    """close 门控用的最小日历（工作日/交易日 = 恒 True；没有影子簿就不取价）。"""

    def is_trading_day(self, day) -> bool:
        return True

    def close_prices(self, codes, trade_date):
        return {}

    def close(self) -> None:
        pass


class SchedulerModelCheckTest(BaseCase):
    def setUp(self) -> None:
        super().setUp()
        self.calendar = AlwaysOpenCalendar()

    def make_scheduler(self) -> Scheduler:
        scheduler = Scheduler(
            db=self.db,
            calendar=self.calendar,
            cadence=CadenceProvider(
                fetcher=lambda: {}, cache_seconds=0, empty_falls_back=False
            ),
            now=NOW,
        )
        self.addCleanup(scheduler.close)
        return scheduler

    def test_check_models_method_returns_dict(self) -> None:
        self.write_rows(metric())
        scheduler = self.make_scheduler()
        result = scheduler.check_models()
        self.assertEqual(result["read"], 1)
        self.assertEqual(result["emitted"], 1)
        self.assertEqual(result["offset"], self.feed.stat().st_size)
        self.assertNotIn("error", result)

    def test_close_phase_calls_model_check(self) -> None:
        self.write_rows(metric())
        scheduler = self.make_scheduler()
        result = scheduler.run_phase("close", trade_date=D)
        self.assertEqual(result.status, "ok")
        self.assertIn("model_check: read=1 emitted=1", result.detail)
        self.assertEqual(result.steps[-1].action, "model_check")
        self.assertEqual(result.steps[-1].status, "ok")
        self.assertEqual(len(self.model_events()), 1)
        row = self.db.query_one(
            "SELECT * FROM schedule_run WHERE run_key = ?", (f"close:{D}",)
        )
        self.assertIn("model_check: read=1 emitted=1", row["detail"])

    def test_close_phase_with_missing_feed_is_ok(self) -> None:
        scheduler = self.make_scheduler()
        result = scheduler.run_phase("close", trade_date=D)
        self.assertEqual(result.status, "ok")
        self.assertIn("model_check: read=0 emitted=0", result.detail)
        self.assertIn("missing=true", result.detail)
        self.assertEqual(self.model_events(), [])

    def test_close_phase_model_failure_is_partial(self) -> None:
        scheduler = self.make_scheduler()
        with mock.patch(
            "backend.company.model_monitor.check", side_effect=RuntimeError("feed broken")
        ):
            result = scheduler.run_phase("close", trade_date=D)
        self.assertEqual(result.status, "partial")
        self.assertIn("model_check", result.detail)
        self.assertIn("feed broken", result.detail)
        self.assertEqual(result.steps[-1].action, "model_check")
        self.assertEqual(result.steps[-1].status, "failed")


# ══════════════════════════════════════════════════════════════════
# 7) CLI（--outbox-list / --outbox-replay / --check-models）
# ══════════════════════════════════════════════════════════════════
class CliTest(BaseCase):
    def seed_failed(self, seq: int = 1) -> int:
        outbox_id = outbox.enqueue(
            self.db, "model", outbox_event(seq), OSError("disk full")
        )
        self.db.execute(
            "UPDATE outbox SET status = 'failed', attempts = 10, last_error = 'boom' "
            "WHERE id = ?",
            (outbox_id,),
        )
        return outbox_id

    def run_cli(self, argv: list[str]) -> tuple[int, str]:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = main(argv + ["--db", str(self.path)])
        return code, buffer.getvalue()

    def test_cli_outbox_list(self) -> None:
        self.seed_failed(1)
        code, output = self.run_cli(["--outbox-list"])
        self.assertEqual(code, 0)
        self.assertIn("outbox: pending=0 failed=1", output)
        self.assertIn("failed kind=model", output)
        self.assertIn("event=model-1", output)

    def test_cli_outbox_replay_all(self) -> None:
        self.seed_failed(1)
        code, output = self.run_cli(["--outbox-replay"])
        self.assertEqual(code, 0)
        self.assertIn("outbox replay: replayed=1 sent=1 pending=0", output)
        self.assertEqual([event["id"] for event in self.model_events()], ["model-1"])

    def test_cli_outbox_replay_selected_id(self) -> None:
        self.seed_failed(1)
        second = self.seed_failed(2)
        code, output = self.run_cli(["--outbox-replay", "--id", str(second)])
        self.assertEqual(code, 0)
        self.assertIn("replayed=1 sent=1", output)
        self.assertEqual([event["id"] for event in self.model_events()], ["model-2"])

    def test_cli_outbox_replay_missing_id(self) -> None:
        self.seed_failed(1)
        code, output = self.run_cli(["--outbox-replay", "--id", "999"])
        self.assertEqual(code, 0)
        self.assertIn("replayed=0 sent=0", output)
        self.assertEqual(self.model_events(), [])

    def test_cli_check_models(self) -> None:
        self.write_rows(metric())
        code, output = self.run_cli(["--check-models"])
        self.assertEqual(code, 0)
        self.assertIn("model_check: read=1 emitted=1 skipped=0", output)
        self.assertEqual(len(self.model_events()), 1)

    def test_cli_check_models_without_feed(self) -> None:
        code, output = self.run_cli(["--check-models"])
        self.assertEqual(code, 0)
        self.assertIn("model_check: read=0 emitted=0", output)
        self.assertIn("feed missing", output)


if __name__ == "__main__":  # pragma: no cover - 手动运行
    unittest.main()
