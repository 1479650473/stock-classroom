# -*- coding: utf-8 -*-
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.native_harness.autonomy import CompanyAutonomy


class FakeManager:
    def __init__(self) -> None:
        self.status = "idle"
        self.prompts: list[str] = []

    def group_state(self) -> dict:
        return {"status": self.status}

    def group_prompt(self, text: str) -> dict:
        self.prompts.append(text)
        return {"accepted": True, "request_id": "test"}


class CompanyAutonomyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="company-autonomy-test-")
        self.addCleanup(self.tmp.cleanup)
        self.manager = FakeManager()
        self.service = CompanyAutonomy(
            lambda: self.manager,
            Path(self.tmp.name) / "autonomy.json",
            auto_start=False,
        )

    def test_run_once_sends_next_agenda(self) -> None:
        self.service.start(loop=False)
        result = self.service.run_once()
        self.assertTrue(result["sent"])
        self.assertEqual(len(self.manager.prompts), 1)
        self.assertIn("公司自主运行", self.manager.prompts[0])
        state = self.service.snapshot()
        self.assertEqual(state["sent"], 1)
        self.assertEqual(state["runs_today"], 1)
        self.assertEqual(state["cursor"], 1)

    def test_skips_when_group_running(self) -> None:
        self.service.start(loop=False)
        self.manager.status = "running"
        result = self.service.run_once()
        self.assertFalse(result["sent"])
        self.assertEqual(result["reason"], "group_busy")
        self.assertEqual(self.manager.prompts, [])

    def test_stop_blocks_and_force_allows(self) -> None:
        self.service.stop()
        blocked = self.service.run_once()
        self.assertFalse(blocked["sent"])
        self.assertEqual(blocked["reason"], "disabled")
        forced = self.service.run_once(force=True)
        self.assertTrue(forced["sent"])

    def test_daily_limit(self) -> None:
        self.service.start(loop=False)
        self.service.update(max_runs_per_day=1)
        self.assertTrue(self.service.run_once()["sent"])
        result = self.service.run_once()
        self.assertFalse(result["sent"])
        self.assertEqual(result["reason"], "daily_limit")

    def test_persists_state(self) -> None:
        self.service.start(loop=False)
        self.service.update(interval_seconds=120)
        reloaded = CompanyAutonomy(
            lambda: self.manager,
            Path(self.tmp.name) / "autonomy.json",
            auto_start=False,
        )
        self.assertTrue(reloaded.snapshot()["enabled"])
        self.assertEqual(reloaded.snapshot()["interval_seconds"], 120)


if __name__ == "__main__":
    unittest.main()
