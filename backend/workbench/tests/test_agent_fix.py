# -*- coding: utf-8 -*-
"""agent 任务系统的低风险安全修复回归测试。

修复项（2026-11-03）：
  `backend/agent/jobs.py:144` 原先把 SQL 函数 `datetime('now','localtime')`
  当作**字符串参数**写进 `started_at` 列 → 该列存的是字面量文本，耗时统计不可用。
  已改为 Python 生成的真实本地时间（与 finished_at 的格式一致）。

本测试真跑一遍 submit_job（stub runner），断言：
  · 状态最终为 succeeded
  · started_at / finished_at 都是真实时间戳（不是 SQL 字面量）
  · finished_at >= started_at
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


class TestAgentJobsStartedAt(unittest.TestCase):
    def setUp(self):
        from backend.agent import store
        self.store = store
        self.tmp = tempfile.mkdtemp(prefix="agent_jobs_test_")
        self._old_path = store.DB_PATH
        store.DB_PATH = os.path.join(self.tmp, "agent.db")
        store.ensure_schema()

    def tearDown(self):
        self.store.DB_PATH = self._old_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fetch(self, job_id):
        con = self.store.get_conn()
        try:
            return dict(con.execute("SELECT * FROM agent_jobs WHERE job_id=?",
                                    (job_id,)).fetchone())
        finally:
            con.close()

    def test_started_at_is_real_timestamp(self):
        from backend.agent import jobs
        res = jobs.submit_job(
            "backtest", {"x": 1}, lambda payload: {"ok": True},
            agent_token_id=1, agent_id="agent-test")
        job_id = res["job_id"] if isinstance(res, dict) else res
        self.assertTrue(job_id)
        row = None
        for _ in range(100):
            row = self._fetch(job_id)
            if row and row["status"] in ("succeeded", "failed"):
                break
            time.sleep(0.05)
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "succeeded", row)
        # 核心回归：started_at 不能是 SQL 字面量
        self.assertNotIn("datetime(", str(row["started_at"]))
        self.assertRegex(str(row["started_at"]), TS_RE)
        if row.get("finished_at"):
            self.assertRegex(str(row["finished_at"]), TS_RE)
            self.assertGreaterEqual(str(row["finished_at"]), str(row["started_at"]))

    def test_failed_job_records_timestamps(self):
        from backend.agent import jobs

        def boom(payload):
            raise RuntimeError("boom")

        res = jobs.submit_job("backtest", {}, boom,
                                 agent_token_id=1, agent_id="agent-test")
        job_id = res["job_id"] if isinstance(res, dict) else res
        row = None
        for _ in range(100):
            row = self._fetch(job_id)
            if row and row["status"] in ("succeeded", "failed"):
                break
            time.sleep(0.05)
        self.assertEqual(row["status"], "failed")
        self.assertIn("boom", str(row.get("error")))
        self.assertNotIn("datetime(", str(row["started_at"]))
        self.assertRegex(str(row["started_at"]), TS_RE)


if __name__ == "__main__":
    unittest.main(verbosity=2)
