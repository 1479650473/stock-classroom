# -*- coding: utf-8 -*-
"""P3-b 的 unittest：工作台指标 → 模型指标 feed 的同步生产者。

范围（纯标准库；**临时工作台库 + 临时公司库 + 临时 feed/state**，
绝不打开仓库 ``data/``）：

1. **映射**：4 类指标、名字归一化（含 `strategy.` 前缀剥离）/别名顺序、
   segment 优先级、策略解析、value/state 方向、阈值覆盖、metric_map 覆盖；
2. **幂等**：同 run 二次 sync=0、新 run 才追加、同 run 改值不重复追加、
   状态文件损坏/属于另一个 feed 时回退、原子写；
3. **过滤**：非 finished 忽略、max_runs 截断、无指标 run 跳过、非数字 value 跳过；
4. **feed 行为**：不存在则创建目录、追加不覆盖、旧文件末尾缺换行时补分隔符；
5. **审计**：emitted>0 才写 ``model_metrics_sync``；
6. **调度器/CLI**：``Scheduler.sync_models``、close 链 ``model_sync`` 在
   ``model_check`` 之前、失败只记 issue、``--sync-model-metrics``；
7. **端到端**：sync 后 ``model_monitor.check()`` 读到事件并推进游标。

运行::

    cd D:\\小光工作区\\projects\\stock-classroom
    C:\\Python314\\python.exe -m unittest backend.company.tests.test_model_sync -v
"""
from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from backend.company import AuditLog, CompanyDB, CompanyInbox, model_monitor
from backend.company import model_metrics_source as source
from backend.company.scheduler import CadenceProvider, Scheduler, main

D = "2026-11-04"
NOW = datetime(2026, 11, 4, 16, 0)
INBOX_DIRNAME = "company_inbox"
FINISHED = "2026-11-04 15:00:00"

WORKBENCH_DDL = """
CREATE TABLE run (
  run_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  status TEXT NOT NULL,
  strategy_version TEXT,
  params_json TEXT,
  created_at TEXT,
  finished_at TEXT
);
CREATE TABLE run_metric (
  run_id TEXT NOT NULL,
  name TEXT NOT NULL,
  segment TEXT NOT NULL DEFAULT '',
  value REAL,
  definition_version TEXT,
  PRIMARY KEY (run_id, name, segment)
);
"""


# ══════════════════════════════════════════════════════════════════
# 夹具
# ══════════════════════════════════════════════════════════════════
class Workbench:
    """最小工作台库（run / run_metric），只用于产出指标行。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.con = sqlite3.connect(path)
        self.con.executescript(WORKBENCH_DDL)
        self.con.commit()

    def close(self) -> None:
        try:
            self.con.close()
        except sqlite3.Error:  # pragma: no cover - 已关闭
            pass

    def add_run(
        self,
        run_id: str,
        *,
        status: str = "succeeded",
        kind: str = "backtest",
        strategy_version: object = "S-REV",
        params_json: object = None,
        finished_at: object = FINISHED,
        created_at: object = None,
    ) -> None:
        self.con.execute(
            "INSERT INTO run(run_id,kind,status,strategy_version,params_json,"
            "created_at,finished_at) VALUES(?,?,?,?,?,?,?)",
            (
                run_id,
                kind,
                status,
                strategy_version,
                params_json,
                finished_at if created_at is None else created_at,
                finished_at,
            ),
        )
        self.con.commit()

    def add_metric(
        self, run_id: str, name: object, value: object, segment: object = ""
    ) -> None:
        self.con.execute(
            "INSERT INTO run_metric(run_id,name,segment,value,definition_version) "
            "VALUES(?,?,?,?,?)",
            (run_id, name, segment, value, "wb-metrics-v0"),
        )
        self.con.commit()

    def add_metrics(self, run_id: str, *rows: tuple[object, object, object]) -> None:
        for name, value, segment in rows:
            self.add_metric(run_id, name, value, segment)


class SyncCase(unittest.TestCase):
    """临时工作台 + 临时公司库 + 静音日志 + mock 告警。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="company-model-sync-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.company_path = self.root / "company.db"
        self.db = CompanyDB(self.company_path, inbox_dir=self.root / INBOX_DIRNAME)
        self.addCleanup(self.db.close)
        self.workbench_path = self.root / "workbench.db"
        self.wb = Workbench(self.workbench_path)
        self.addCleanup(self.wb.close)
        self.feed = self.root / model_monitor.FEED_FILENAME
        self.state = self.root / source.STATE_FILENAME
        self.inbox_dir = self.root / INBOX_DIRNAME

        # 保证测试不受外部环境变量影响（真实 feed/workbench 路径）。
        self._saved_env: dict[str, str | None] = {}
        for name in (source.WORKBENCH_ENV, model_monitor.FEED_ENV, source.STATE_ENV):
            self._saved_env[name] = os.environ.pop(name, None)
        self.addCleanup(self._restore_env)

        package_logger = logging.getLogger("backend.company")
        previous = package_logger.level
        package_logger.setLevel(logging.CRITICAL)
        self.addCleanup(package_logger.setLevel, previous)

        patcher = mock.patch("backend.company.alerts.emit", return_value={"ok": True})
        self.alert = patcher.start()
        self.addCleanup(patcher.stop)

    def _restore_env(self) -> None:
        for name, value in self._saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    # ── 调用 / 读取辅助 ──
    def sync(self, **kwargs):
        kwargs.setdefault("workbench_db", self.workbench_path)
        kwargs.setdefault("now", NOW)
        return source.sync(self.db, **kwargs)

    def feed_rows(self) -> list[dict]:
        if not self.feed.exists():
            return []
        return [
            json.loads(line)
            for line in self.feed.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def rows_by_metric(self) -> dict[str, dict]:
        return {str(row["metric"]): row for row in self.feed_rows()}

    def state_data(self) -> dict:
        return json.loads(self.state.read_text(encoding="utf-8"))

    def audit(self, action: str = source.AUDIT_ACTION):
        return AuditLog(self.db).list(50, action=action)

    def model_events(self) -> list[dict]:
        path = self.inbox_dir / "model-monitor.jsonl"
        if not path.exists():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


class AlwaysOpenCalendar:
    """close 门控用的最小日历（恒为交易日；无影子簿所以不取价）。"""

    def is_trading_day(self, day) -> bool:
        return True

    def close_prices(self, codes, trade_date):
        return {}

    def close(self) -> None:
        pass


# ══════════════════════════════════════════════════════════════════
# 1) 路径 / 缺失
# ══════════════════════════════════════════════════════════════════
class PathTest(SyncCase):
    def test_paths_follow_db_and_env(self) -> None:
        self.assertEqual(source.sync_feed_path(self.db), self.feed)
        self.assertEqual(source.state_path(self.db), self.state)
        custom_feed = self.root / "custom" / "feed.jsonl"
        custom_state = self.root / "custom" / "state.json"
        custom_wb = self.root / "custom" / "workbench.db"
        with mock.patch.dict(
            os.environ,
            {
                model_monitor.FEED_ENV: str(custom_feed),
                source.STATE_ENV: str(custom_state),
                source.WORKBENCH_ENV: str(custom_wb),
            },
        ):
            self.assertEqual(source.sync_feed_path(self.db), custom_feed)
            self.assertEqual(source.state_path(self.db), custom_state)
            self.assertEqual(source.workbench_path(), custom_wb)


class MissingWorkbenchTest(SyncCase):
    def test_missing_workbench_is_not_an_error(self) -> None:
        self.wb.close()
        self.workbench_path.unlink()
        result = self.sync()
        self.assertEqual(result["runs"], 0)
        self.assertEqual(result["emitted"], 0)
        self.assertEqual(result["skipped"], 0)
        self.assertTrue(result["missing"])
        self.assertEqual(result["feed"], str(self.feed))
        self.assertEqual(result["state"], str(self.state))
        self.assertFalse(self.feed.exists())
        self.assertFalse(self.state.exists())
        self.assertEqual(self.audit(), [])

    def test_empty_workbench_returns_zero_runs(self) -> None:
        result = self.sync()
        self.assertEqual(result["runs"], 0)
        self.assertEqual(result["emitted"], 0)
        self.assertFalse(result["missing"])
        self.assertFalse(self.feed.exists())


# ══════════════════════════════════════════════════════════════════
# 2) 映射 / 方向 / 策略
# ══════════════════════════════════════════════════════════════════
class MappingTest(SyncCase):
    def test_four_metrics_feed_rows(self) -> None:
        self.wb.add_run("r1")
        self.wb.add_metrics(
            "r1",
            ("rank_ic", 0.03, "overall"),          # ic → recovered（0.03 >= 0.02）
            ("ic-decay", 0.10, ""),                # decay → recovered（0.10 <= 0.20）
            ("PSI", 0.12, ""),                     # drift → breach（0.12 > 0.10）
            ("live_vs_backtest_gap", 0.05, ""),    # gap → recovered
        )
        result = self.sync()
        self.assertEqual(result["runs"], 1)
        self.assertEqual(result["emitted"], 4)
        self.assertEqual(result["skipped"], 0)
        rows = self.rows_by_metric()
        self.assertEqual(set(rows), set(source.METRICS))
        self.assertEqual(rows["ic"]["id"], "wb:r1:ic")
        self.assertEqual(rows["ic"]["strategy"], "S-REV")
        self.assertEqual(rows["ic"]["value"], 0.03)
        self.assertEqual(rows["ic"]["threshold"], source.DEFAULT_THRESHOLDS["ic"])
        self.assertEqual(rows["ic"]["state"], "recovered")
        self.assertEqual(rows["ic"]["detail"], "workbench run r1 (backtest)")
        self.assertTrue(str(rows["ic"]["at"]).startswith("2026-11-04T15:00:00"))
        self.assertEqual(rows["decay"]["threshold"], 0.20)
        self.assertEqual(rows["decay"]["state"], "recovered")
        self.assertEqual(rows["drift"]["state"], "breach")
        self.assertEqual(rows["live_backtest_gap"]["state"], "recovered")
        self.assertEqual(
            rows["live_backtest_gap"]["threshold"],
            source.DEFAULT_THRESHOLDS["live_backtest_gap"],
        )

    def test_name_normalization_and_alias_order(self) -> None:
        self.wb.add_run("r1")
        self.wb.add_metrics(
            "r1",
            (" IC_Mean ", 0.03, ""),
            ("rank-ic", 0.01, ""),
        )
        result = self.sync()
        self.assertEqual(result["emitted"], 1)
        # 别名表里 ic_mean 在 rank_ic 之前 → 取 ic_mean 的 0.03
        self.assertEqual(self.feed_rows()[0]["value"], 0.03)

    def test_workbench_strategy_prefix_is_stripped(self) -> None:
        """workbench 写入的指标名是 ``strategy.<name>``；匹配前必须剥前缀。"""
        self.wb.add_run("r1")
        self.wb.add_metrics(
            "r1",
            ("strategy.ic", 0.008, "overall"),
            ("strategy.sharpe", 1.2, "overall"),
            ("bench.ic", 0.9, "overall"),
        )
        result = self.sync()
        self.assertEqual(result["emitted"], 1, result)
        rows = self.rows_by_metric()
        self.assertEqual(set(rows), {"ic"})
        self.assertEqual(rows["ic"]["value"], 0.008)
        self.assertEqual(rows["ic"]["state"], "breach")

    def test_segment_priority(self) -> None:
        self.wb.add_run("r1")
        self.wb.add_metrics(
            "r1",
            ("ic", 0.01, "train"),
            ("ic", 0.03, "overall"),
            ("psi", 0.20, "test"),
            ("psi", 0.05, "all"),
            ("decay", 0.10, "train"),
            ("decay", 0.40, "validation"),
        )
        result = self.sync()
        self.assertEqual(result["emitted"], 3)
        rows = self.rows_by_metric()
        self.assertEqual(rows["ic"]["value"], 0.03)     # overall 优先
        self.assertEqual(rows["drift"]["value"], 0.05)  # all 也属于总体
        self.assertEqual(rows["decay"]["value"], 0.10)  # 没有总体段 → 取第一行

    def test_strategy_fallbacks(self) -> None:
        self.wb.add_run(
            "r1",
            strategy_version=None,
            params_json='{"strategy": "S-PARAM"}',
            finished_at="2026-11-04 15:01:00",
        )
        self.wb.add_run(
            "r2",
            strategy_version="",
            params_json="{not json",
            kind="signal_eval",
            finished_at="2026-11-04 15:02:00",
        )
        self.wb.add_run(
            "r3",
            strategy_version=None,
            params_json=None,
            kind="",
            finished_at="2026-11-04 15:03:00",
        )
        for run_id in ("r1", "r2", "r3"):
            self.wb.add_metric(run_id, "ic", 0.03)
        result = self.sync()
        self.assertEqual(result["emitted"], 3)
        strategies = {row["strategy"] for row in self.feed_rows()}
        self.assertEqual(strategies, {"S-PARAM", "signal_eval", "unknown"})

    def test_state_direction_uses_threshold(self) -> None:
        self.wb.add_run("r1")
        self.wb.add_metrics(
            "r1",
            ("ic", 0.02, ""),             # 等于阈值 → recovered
            ("decay", 0.50, ""),          # 高于阈值 → breach
            ("drift", 0.10, ""),          # 等于阈值 → recovered
            ("live_backtest_gap", 0.1000001, ""),  # 高于阈值 → breach
        )
        self.sync()
        rows = self.rows_by_metric()
        self.assertEqual(rows["ic"]["state"], "recovered")
        self.assertEqual(rows["decay"]["state"], "breach")
        self.assertEqual(rows["drift"]["state"], "recovered")
        self.assertEqual(rows["live_backtest_gap"]["state"], "breach")

    def test_threshold_override(self) -> None:
        self.wb.add_run("r1")
        self.wb.add_metrics("r1", ("ic", 0.03, ""), ("psi", 0.15, ""))
        self.sync(thresholds={"ic": 0.05, "drift": "bad"})
        rows = self.rows_by_metric()
        self.assertEqual(rows["ic"]["threshold"], 0.05)
        self.assertEqual(rows["ic"]["state"], "breach")
        # 非法阈值忽略 → drift 仍是默认 0.10
        self.assertEqual(rows["drift"]["threshold"], 0.10)

    def test_metric_map_override(self) -> None:
        self.wb.add_run("r1")
        self.wb.add_metrics("r1", ("custom_ic", 0.01, ""), ("ic", 0.5, ""))
        result = self.sync(metric_map={"ic": ["custom_ic"]})
        self.assertEqual(result["emitted"], 1)
        row = self.feed_rows()[0]
        self.assertEqual(row["metric"], "ic")
        self.assertEqual(row["value"], 0.01)

    def test_at_falls_back_to_now(self) -> None:
        self.wb.add_run("r1", finished_at=None)
        self.wb.add_metric("r1", "ic", 0.03)
        self.sync()
        row = self.feed_rows()[0]
        self.assertTrue(str(row["at"]).startswith("2026-11-04T16:00:00"))


# ══════════════════════════════════════════════════════════════════
# 3) 幂等 / 状态文件
# ══════════════════════════════════════════════════════════════════
class IdempotencyTest(SyncCase):
    def seed_r1(self) -> None:
        self.wb.add_run("r1")
        self.wb.add_metrics(
            "r1",
            ("ic", 0.01, ""),
            ("decay", 0.30, ""),
            ("psi", 0.20, ""),
            ("gap", 0.20, ""),
        )

    def test_second_sync_is_noop(self) -> None:
        self.seed_r1()
        first = self.sync()
        self.assertEqual(first["emitted"], 4)
        self.assertEqual(first["skipped"], 0)
        before = self.feed.read_text(encoding="utf-8")
        second = self.sync()
        self.assertEqual(second["emitted"], 0)
        self.assertEqual(second["skipped"], 4)
        self.assertEqual(self.feed.read_text(encoding="utf-8"), before)
        state = self.state_data()
        self.assertEqual(state["version"], source.STATE_VERSION)
        self.assertEqual(len(state["pairs"]), 4)
        pair = state["pairs"]["S-REV|ic"]
        self.assertEqual(pair["feed_id"], "wb:r1:ic")
        self.assertEqual(pair["run_id"], "r1")

    def test_new_run_appends_only_new(self) -> None:
        self.wb.add_run("r1", finished_at="2026-11-04 15:00:00")
        self.wb.add_metric("r1", "ic", 0.03)
        self.assertEqual(self.sync()["emitted"], 1)
        self.wb.add_run("r2", finished_at="2026-11-04 15:10:00")
        self.wb.add_metric("r2", "ic", 0.01)
        result = self.sync()
        self.assertEqual(result["emitted"], 1)
        # 每个 (strategy|metric) 只取最新运行；旧 run 不参与候选，所以不算 skipped。
        self.assertEqual(result["skipped"], 0)
        rows = self.feed_rows()
        self.assertEqual([row["id"] for row in rows], ["wb:r1:ic", "wb:r2:ic"])
        self.assertEqual(rows[-1]["state"], "breach")
        self.assertEqual(self.state_data()["pairs"]["S-REV|ic"]["run_id"], "r2")

    def test_same_run_value_change_is_not_reappended(self) -> None:
        self.wb.add_run("r1")
        self.wb.add_metric("r1", "ic", 0.03)
        self.assertEqual(self.sync()["emitted"], 1)
        # 同一 run 的 feed id 不变 → 视为已写过（feed 只追加，不支持原地修正）
        self.wb.con.execute(
            "UPDATE run_metric SET value = 0.001 WHERE run_id='r1' AND name='ic'"
        )
        self.wb.con.commit()
        result = self.sync()
        self.assertEqual(result["emitted"], 0)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(len(self.feed_rows()), 1)

    def test_corrupt_state_falls_back_to_empty(self) -> None:
        self.seed_r1()
        self.assertEqual(self.sync()["emitted"], 4)
        self.state.write_text("{ not json", encoding="utf-8")
        result = self.sync()
        self.assertEqual(result["emitted"], 4)
        self.assertEqual(len(self.feed_rows()), 8)
        self.assertIn("pairs", self.state_data())

    def test_state_from_other_feed_is_ignored(self) -> None:
        self.seed_r1()
        self.state.write_text(
            json.dumps(
                {
                    "version": 1,
                    "feed": str(self.root / "other.jsonl"),
                    "pairs": {"S-REV|ic": {"feed_id": "wb:r1:ic", "run_id": "r1"}},
                }
            ),
            encoding="utf-8",
        )
        result = self.sync()
        self.assertEqual(result["emitted"], 4)

    def test_state_written_atomically(self) -> None:
        self.seed_r1()
        self.sync()
        leftovers = [path for path in self.root.iterdir() if ".tmp." in path.name]
        self.assertEqual(leftovers, [])
        state = self.state_data()
        self.assertEqual(state["feed"], str(self.feed))
        self.assertTrue(state["updated_at"].startswith("2026-11-04T16:00:00"))

    def test_state_file_not_written_when_nothing_emitted(self) -> None:
        self.assertEqual(self.sync()["emitted"], 0)
        self.assertFalse(self.state.exists())


# ══════════════════════════════════════════════════════════════════
# 4) run 过滤 / 坏值
# ══════════════════════════════════════════════════════════════════
class RunFilterTest(SyncCase):
    def test_non_finished_runs_ignored(self) -> None:
        for index, status in enumerate(("running", "failed", "interrupted", "ok")):
            run_id = f"bad{index}"
            self.wb.add_run(run_id, status=status, finished_at=f"2026-11-04 15:0{index}:00")
            self.wb.add_metric(run_id, "ic", 0.01)
        self.wb.add_run(
            "good",
            status="DONE",
            strategy_version="S-GOOD",
            finished_at="2026-11-04 15:10:00",
        )
        self.wb.add_metric("good", "ic", 0.03)
        result = self.sync()
        self.assertEqual(result["runs"], 1)
        self.assertEqual(result["emitted"], 1)
        self.assertEqual(self.feed_rows()[0]["strategy"], "S-GOOD")

    def test_max_runs_truncates(self) -> None:
        for index in range(1, 6):
            run_id = f"r{index}"
            self.wb.add_run(
                run_id,
                strategy_version=f"S{index}",
                finished_at=f"2026-11-04 15:0{index}:00",
            )
            self.wb.add_metric(run_id, "ic", 0.01)
        result = self.sync(max_runs=2)
        self.assertEqual(result["runs"], 2)
        self.assertEqual(result["emitted"], 2)
        self.assertEqual({row["strategy"] for row in self.feed_rows()}, {"S4", "S5"})

    def test_run_without_mapped_metric_is_skipped(self) -> None:
        self.wb.add_run("r1", strategy_version="S-NOMETRIC")
        self.wb.add_metric("r1", "sharpe", 1.5)
        self.wb.add_run("r2", strategy_version="S-OK")
        self.wb.add_metric("r2", "ic", 0.03)
        result = self.sync()
        self.assertEqual(result["runs"], 2)
        self.assertEqual(result["emitted"], 1)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual([row["strategy"] for row in self.feed_rows()], ["S-OK"])

    def test_non_numeric_value_is_skipped(self) -> None:
        self.wb.add_run("r1")
        self.wb.add_metric("r1", "ic", "n/a")
        result = self.sync()
        self.assertEqual(result["emitted"], 0)
        self.assertEqual(result["skipped"], 1)
        self.assertFalse(self.feed.exists())

    def test_missing_run_table_returns_zero(self) -> None:
        self.wb.con.execute("DROP TABLE run_metric")
        self.wb.con.execute("DROP TABLE run")
        self.wb.con.commit()
        result = self.sync()
        self.assertEqual(result["runs"], 0)
        self.assertEqual(result["emitted"], 0)
        self.assertFalse(result["missing"])


# ══════════════════════════════════════════════════════════════════
# 5) feed 追加 / 审计 / 只读
# ══════════════════════════════════════════════════════════════════
class FeedTest(SyncCase):
    def test_append_preserves_existing_rows(self) -> None:
        external = {
            "id": "external:1",
            "at": "2026-11-01T15:00:00+08:00",
            "strategy": "S-EXT",
            "metric": "ic",
            "value": 0.5,
            "threshold": 0.02,
            "state": "recovered",
        }
        self.feed.write_text(json.dumps(external) + "\n", encoding="utf-8")
        self.wb.add_run("r1")
        self.wb.add_metric("r1", "ic", 0.01)
        result = self.sync()
        self.assertEqual(result["emitted"], 1)
        rows = self.feed_rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["id"], "external:1")
        self.assertEqual(rows[1]["id"], "wb:r1:ic")

    def test_partial_last_line_gets_separator(self) -> None:
        self.feed.write_text('{"id":"external:1"}', encoding="utf-8")  # 缺换行
        self.wb.add_run("r1")
        self.wb.add_metric("r1", "ic", 0.01)
        self.sync()
        lines = [
            line
            for line in self.feed.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(lines), 2)
        for line in lines:
            json.loads(line)  # 两行都是完整 JSON

    def test_feed_directory_created(self) -> None:
        nested = self.root / "nested" / "deeper" / "metrics.jsonl"
        self.wb.add_run("r1")
        self.wb.add_metric("r1", "ic", 0.01)
        result = self.sync(feed_path=nested)
        self.assertEqual(result["emitted"], 1)
        self.assertTrue(nested.is_file())

    def test_audit_only_when_emitted(self) -> None:
        self.sync()
        self.assertEqual(self.audit(), [])
        self.wb.add_run("r1")
        self.wb.add_metric("r1", "ic", 0.01)
        self.sync()
        entries = self.audit()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].actor, source.AUDIT_ACTOR)
        self.assertEqual(entries[0].object_type, "model_metrics")
        self.assertEqual(entries[0].object_id, model_monitor.FEED_FILENAME)
        ok, error = AuditLog(self.db).verify_chain()
        self.assertTrue(ok, msg=str(error))
        self.sync()  # 第二次 emitted=0 → 不重复审计
        self.assertEqual(len(self.audit()), 1)

    def test_workbench_is_not_modified(self) -> None:
        self.wb.add_run("r1")
        self.wb.add_metric("r1", "ic", 0.01)
        before = self.workbench_path.read_bytes()
        self.sync()
        self.assertEqual(self.workbench_path.read_bytes(), before)
        sidecars = [
            path.name
            for path in self.root.iterdir()
            if path.name.startswith("workbench.db-")
        ]
        self.assertEqual(sidecars, [])


# ══════════════════════════════════════════════════════════════════
# 6) 调度器 / CLI
# ══════════════════════════════════════════════════════════════════
class SchedulerSyncTest(SyncCase):
    def make_scheduler(self, *, now: object = NOW) -> Scheduler:
        scheduler = Scheduler(
            db=self.db,
            calendar=AlwaysOpenCalendar(),
            cadence=CadenceProvider(
                fetcher=lambda: {}, cache_seconds=0, empty_falls_back=False
            ),
            now=now,
        )
        self.addCleanup(scheduler.close)
        return scheduler

    def test_sync_models_returns_dict(self) -> None:
        self.wb.add_run("r1")
        self.wb.add_metric("r1", "ic", 0.01)
        scheduler = self.make_scheduler()
        result = scheduler.sync_models(workbench_db=self.workbench_path)
        self.assertEqual(result["runs"], 1)
        self.assertEqual(result["emitted"], 1)
        self.assertNotIn("error", result)

    def test_sync_models_missing_workbench_is_not_error(self) -> None:
        scheduler = self.make_scheduler()
        result = scheduler.sync_models(
            workbench_db=self.root / "nope.db"
        )
        self.assertTrue(result["missing"])
        self.assertNotIn("error", result)

    def test_close_chain_syncs_before_check(self) -> None:
        self.wb.add_run("r1")
        self.wb.add_metrics(
            "r1",
            ("ic", 0.01, ""),
            ("decay", 0.30, ""),
            ("psi", 0.20, ""),
            ("gap", 0.20, ""),
        )
        scheduler = self.make_scheduler()
        with mock.patch.dict(
            os.environ, {source.WORKBENCH_ENV: str(self.workbench_path)}
        ):
            result = scheduler.run_phase("close", trade_date=D)
        self.assertEqual(result.status, "ok")
        actions = [step.action for step in result.steps]
        self.assertIn("model_sync", actions)
        self.assertEqual(actions[-2:], ["model_sync", "model_check"])
        self.assertIn("model_sync: runs=1 emitted=4 skipped=0", result.detail)
        self.assertIn("model_check: read=4 emitted=4", result.detail)
        self.assertEqual(len(self.model_events()), 4)

    def test_close_chain_sync_failure_is_issue(self) -> None:
        scheduler = self.make_scheduler()
        with mock.patch(
            "backend.company.model_metrics_source.sync",
            side_effect=RuntimeError("workbench broken"),
        ):
            result = scheduler.run_phase("close", trade_date=D)
        self.assertEqual(result.status, "partial")
        sync_step = [step for step in result.steps if step.action == "model_sync"]
        self.assertEqual(len(sync_step), 1)
        self.assertEqual(sync_step[0].status, "failed")
        self.assertIn("workbench broken", result.detail)
        # model_check 仍然执行（feed 缺失是正常情况）
        check_step = [step for step in result.steps if step.action == "model_check"]
        self.assertEqual(len(check_step), 1)
        self.assertEqual(check_step[0].status, "ok")


class CliSyncTest(SyncCase):
    def run_cli(self, argv: list[str]) -> tuple[int, str]:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = main(argv + ["--db", str(self.company_path)])
        return code, buffer.getvalue()

    def test_cli_sync_model_metrics(self) -> None:
        self.wb.add_run("r1")
        self.wb.add_metrics(
            "r1",
            ("ic", 0.01, ""),
            ("decay", 0.30, ""),
            ("psi", 0.20, ""),
            ("gap", 0.20, ""),
        )
        code, output = self.run_cli(
            ["--sync-model-metrics", "--workbench-db", str(self.workbench_path)]
        )
        self.assertEqual(code, 0)
        self.assertIn("model_sync: runs=1 emitted=4 skipped=0", output)
        self.assertEqual(len(self.feed_rows()), 4)

    def test_cli_sync_model_metrics_missing_workbench(self) -> None:
        code, output = self.run_cli(
            [
                "--sync-model-metrics",
                "--workbench-db",
                str(self.root / "missing-workbench.db"),
            ]
        )
        self.assertEqual(code, 0)
        self.assertIn("model_sync: runs=0 emitted=0 skipped=0 missing=true", output)


# ══════════════════════════════════════════════════════════════════
# 7) 与 P3 消费端的端到端
# ══════════════════════════════════════════════════════════════════
class EndToEndTest(SyncCase):
    def test_sync_then_monitor_check(self) -> None:
        self.wb.add_run("r1")
        self.wb.add_metrics(
            "r1",
            ("ic", 0.01, ""),
            ("decay", 0.30, ""),
            ("psi", 0.20, ""),
            ("gap", 0.20, ""),
        )
        synced = self.sync()
        self.assertEqual(synced["emitted"], 4)

        inbox = CompanyInbox(self.db)
        first = model_monitor.check(self.db, inbox=inbox)
        self.assertNotIn("error", first)
        self.assertEqual(first["read"], 4)
        self.assertEqual(first["emitted"], 4)
        self.assertEqual(first["skipped"], 0)
        self.assertEqual(first["offset"], self.feed.stat().st_size)
        events = self.model_events()
        self.assertEqual(len(events), 4)
        self.assertEqual(
            {event["feed_id"] for event in events},
            {"wb:r1:ic", "wb:r1:decay", "wb:r1:drift", "wb:r1:live_backtest_gap"},
        )
        self.assertTrue(all(event["state"] == "breach" for event in events))

        second = model_monitor.check(self.db, inbox=inbox)
        self.assertEqual(second["read"], 0)
        self.assertEqual(second["emitted"], 0)
        self.assertEqual(len(self.model_events()), 4)


if __name__ == "__main__":
    unittest.main()
