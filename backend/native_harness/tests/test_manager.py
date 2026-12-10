# -*- coding: utf-8 -*-
"""原生 Harness Python 管理器测试（使用 fake engine，不联网/不依赖 Node）。"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from backend.native_harness.manager import (
    HarnessCommandError,
    HarnessManager,
    HarnessUnavailable,
    resolve_api_key,
)

FAKE = Path(__file__).with_name("fake_engine.py")


class ManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="native-harness-test-")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name) / "state"
        self.manager = HarnessManager(
            command=[sys.executable, str(FAKE)],
            home=self.home,
            start_timeout=10.0,
        )
        self.addCleanup(self.manager.stop)

    def test_start_state_prompt_and_messages(self) -> None:
        info = self.manager.start()
        self.assertEqual(info["engine"], "fake-native-harness")
        self.assertTrue(self.manager.alive)

        state = self.manager.state()
        self.assertEqual(state["status"], "idle")
        self.assertEqual(state["model"], "deepseek-flash")

        events = self.manager.subscribe()
        ack = self.manager.prompt("你好，主管")
        self.assertTrue(ack["accepted"])

        seen: list[dict] = []
        deadline = time.time() + 5.0
        while time.time() < deadline:
            event = events.get(timeout=2.0)
            seen.append(event)
            if event.get("type") == "status" and event.get("status") == "idle":
                break
        kinds = [event.get("type") for event in seen]
        self.assertIn("assistant_delta", kinds)
        self.assertIn("message", kinds)
        self.assertIn("assistant_end", kinds)

        page = self.manager.messages(0, 20)
        self.assertEqual([item["role"] for item in page["items"]], ["user", "assistant"])
        self.assertEqual(page["message_count"], 2)

    def test_busy_is_reported_by_engine(self) -> None:
        # fake engine 立即完成；这里验证命令错误映射（未知命令）。
        self.manager.start()
        with self.assertRaises(HarnessCommandError) as captured:
            self.manager.send("no-such-command")
        self.assertEqual(captured.exception.code, "harness_unknown_command")

    def test_stop_and_unavailable(self) -> None:
        self.manager.start()
        self.manager.stop()
        self.assertFalse(self.manager.alive)
        with self.assertRaises(HarnessUnavailable):
            # state() 是惰性启动入口；显式 send 才反映“已停止”
            self.manager.send("state")

    def test_start_timeout_when_process_exits(self) -> None:
        manager = HarnessManager(
            command=[sys.executable, "-c", "import sys; sys.exit(2)"],
            home=self.home,
            start_timeout=1.0,
        )
        with self.assertRaises(HarnessUnavailable):
            manager.start()

    def test_prompt_text_validation(self) -> None:
        self.manager.start()
        with self.assertRaises(HarnessCommandError) as captured:
            self.manager.prompt("   ")
        self.assertEqual(captured.exception.code, "harness_invalid_text")

    def test_interrupt_and_recent_events(self) -> None:
        self.manager.start()
        result = self.manager.interrupt()
        self.assertEqual(result["interrupted"], False)
        self.manager.prompt("x")
        time.sleep(0.2)
        self.assertTrue(self.manager.recent_events(10))


class ApiKeyResolutionTests(unittest.TestCase):
    def test_explicit_env_wins(self) -> None:
        with mock.patch.dict(os.environ, {"SC_HARNESS_API_KEY": "sk-test"}, clear=False):
            self.assertEqual(resolve_api_key(), "sk-test")

    def test_reads_project_runtime_credentials(self) -> None:
        with tempfile.TemporaryDirectory(prefix="native-harness-key-") as temporary:
            root = Path(temporary)
            home = root / "dsh_home"
            home.mkdir(parents=True)
            (home / ".credentials.yaml").write_text(
                "version: 1\nrefs:\n  DEEPSEEK_API_KEY: sk-project\n",
                encoding="utf-8",
            )
            env = {
                "SC_HARNESS_API_KEY": "",
                "DEEPSEEK_API_KEY": "",
                "SC_HARNESS_CREDENTIALS": "",
                "SC_AGENT_RUNTIME_HOME": str(root),
            }
            for name in env:
                os.environ.pop(name, None)
            with mock.patch.dict(os.environ, env, clear=False):
                self.assertEqual(resolve_api_key(), "sk-project")


if __name__ == "__main__":
    unittest.main()
