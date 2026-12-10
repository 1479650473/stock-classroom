# -*- coding: utf-8 -*-
"""P1 可观测 API 测试：看门狗状态 + 公司类告警聚合。

覆盖：

- ``GET /api/agent_runtime/watchdog``：未安装 → installed=false；已安装字段齐全；
  手动停止标记；快照异常 → 502 信封。
- ``GET /api/company/alerts``：只返回 ``kind=company``；limit 截断/夹取；
  ``unread_only`` 透传；异常 → 503 ``company_alerts_unavailable``（不是 500）。

运行::

    cd D:\\小光工作区\\projects\\stock-classroom
    C:\\Python314\\python.exe -m unittest backend.api.tests.test_p1_api -v
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from flask import Flask

from backend.agent_runtime import watchdog as watchdog_module
from backend.api.blueprints import agent_runtime as runtime_bp
from backend.api.blueprints import company as company_bp

#: watchdog_status 的公开契约字段（顺序无关）。
WATCHDOG_FIELDS = {
    "installed",
    "running",
    "auto_start",
    "interval",
    "failures_before_restart",
    "max_restarts_per_hour",
    "startup_grace",
    "last_result",
    "recent_restarts_count",
    "manual_stop",
}

LAST_RESULT = {
    "action": "restart",
    "reason": "运行时进程在但健康连续失败 3 次，已重启",
    "running": False,
    "ready": False,
    "pid": 4321,
    "failures": 0,
    "failures_before_restart": 3,
    "restarts_last_hour": 1,
    "auto_start": True,
    "manual_stop": False,
    "at": "2026-11-04T00:40:00+08:00",
}


def alert(**overrides):
    """构造一条通知中心记录（默认是公司类未读 warn）。"""
    item = {
        "id": 1,
        "ts": "2026-11-04 00:40:00",
        "kind": "company",
        "level": "warn",
        "title": "看门狗已重启运行时",
        "detail": "运行时进程在但健康连续失败 3 次，已重启",
        "read": False,
        "extra": {"code": "WATCHDOG_EVENT", "action": "restart"},
    }
    item.update(overrides)
    return item


class FakeWatchdog:
    """``_WATCHDOG`` 替身：字段与 RuntimeWatchdog 同名，足以驱动只读快照。"""

    def __init__(self, *, state_dir: Path, restarts: int = 0) -> None:
        self.manager = SimpleNamespace(config=SimpleNamespace(state_dir=state_dir))
        self.running = True
        self.auto_start = True
        self.interval = 15.0
        self.failures_before_restart = 4
        self.max_restarts_per_hour = 6
        self.startup_grace = 90.0
        self.last_result = dict(LAST_RESULT)
        self._restarts = restarts

    def _recent_restarts(self) -> int:
        return self._restarts


class WatchdogStatusApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        app = Flask(__name__)
        app.config.update(TESTING=True)
        app.register_blueprint(runtime_bp.bp)
        cls.client = app.test_client()

    def setUp(self) -> None:
        watchdog_module._reset_watchdog_for_tests()
        self.addCleanup(watchdog_module._reset_watchdog_for_tests)
        temporary = tempfile.TemporaryDirectory(prefix="p1-watchdog-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_not_installed_returns_installed_false(self) -> None:
        response = self.client.get("/api/agent_runtime/watchdog")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["code"], 0)
        self.assertEqual(body["data"], {"installed": False})

    def test_installed_reports_full_fields(self) -> None:
        fake = FakeWatchdog(state_dir=self.root / "state", restarts=2)
        with mock.patch.object(watchdog_module, "_WATCHDOG", fake):
            response = self.client.get("/api/agent_runtime/watchdog")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(set(data), WATCHDOG_FIELDS)
        self.assertTrue(data["installed"])
        self.assertTrue(data["running"])
        self.assertTrue(data["auto_start"])
        self.assertEqual(data["interval"], 15.0)
        self.assertEqual(data["failures_before_restart"], 4)
        self.assertEqual(data["max_restarts_per_hour"], 6)
        self.assertEqual(data["startup_grace"], 90.0)
        self.assertEqual(data["last_result"], LAST_RESULT)
        self.assertEqual(data["recent_restarts_count"], 2)
        self.assertFalse(data["manual_stop"])

    def test_manual_stop_marker_is_reported(self) -> None:
        state_dir = self.root / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "manual-stop").write_text("stop\n", encoding="utf-8")
        fake = FakeWatchdog(state_dir=state_dir)
        with mock.patch.object(watchdog_module, "_WATCHDOG", fake):
            data = self.client.get("/api/agent_runtime/watchdog").get_json()["data"]
        self.assertTrue(data["manual_stop"])

    def test_status_failure_returns_502_envelope(self) -> None:
        with mock.patch(
            "backend.agent_runtime.watchdog.watchdog_status",
            side_effect=RuntimeError("快照炸了"),
        ):
            response = self.client.get("/api/agent_runtime/watchdog")
        self.assertEqual(response.status_code, 502)
        body = response.get_json()
        self.assertEqual(body["data"], None)
        self.assertEqual(body["error"]["code"], "agent_runtime_watchdog_failed")
        self.assertTrue(body["error"]["retriable"])


class CompanyAlertsApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        app = Flask(__name__)
        app.config.update(TESTING=True)
        app.register_blueprint(company_bp.bp)
        cls.client = app.test_client()

    def test_filters_company_kind_and_counts_scoped_unread(self) -> None:
        items = [
            alert(id=5, read=False, level="error"),
            alert(id=4, kind="daily", read=False),  # 其它 kind：不返回、不计数
            alert(id=3, read=True),
            alert(id=2, kind="job", read=False),
            alert(id=1, read=False),
        ]
        with mock.patch("backend.notify.list_items", return_value=items) as listing:
            response = self.client.get("/api/company/alerts")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["code"], 0)
        data = body["data"]
        self.assertEqual([item["id"] for item in data["items"]], [5, 3, 1])
        self.assertEqual(data["unread"], 2, "unread 只统计 kind=company 且未读")
        listing.assert_called_once_with(limit=300, unread_only=False)

    def test_limit_truncates_list_but_not_unread_count(self) -> None:
        items = [alert(id=index, read=False) for index in range(10, 0, -1)]
        with mock.patch("backend.notify.list_items", return_value=items):
            data = self.client.get("/api/company/alerts?limit=2").get_json()["data"]
        self.assertEqual([item["id"] for item in data["items"]], [10, 9])
        self.assertEqual(data["unread"], 10, "未读数按过滤后的全量算，不受 limit 截断")

    def test_limit_defaults_and_clamps(self) -> None:
        items = [alert(id=index, read=True) for index in range(210, 0, -1)]
        with mock.patch("backend.notify.list_items", return_value=items):
            default = self.client.get("/api/company/alerts").get_json()["data"]
            self.assertEqual(len(default["items"]), 50)
            low = self.client.get("/api/company/alerts?limit=0").get_json()["data"]
            self.assertEqual(len(low["items"]), 1)
            high = self.client.get("/api/company/alerts?limit=9999").get_json()["data"]
            self.assertEqual(len(high["items"]), 200)
            broken = self.client.get("/api/company/alerts?limit=NaN").get_json()["data"]
            self.assertEqual(len(broken["items"]), 50)

    def test_unread_only_is_forwarded(self) -> None:
        items = [alert(id=1, read=False)]
        with mock.patch("backend.notify.list_items", return_value=items) as listing:
            data = self.client.get(
                "/api/company/alerts?unread_only=true"
            ).get_json()["data"]
        self.assertEqual(data["unread"], 1)
        listing.assert_called_once_with(limit=300, unread_only=True)

    def test_notify_failure_returns_503_not_500(self) -> None:
        with mock.patch(
            "backend.notify.list_items",
            side_effect=RuntimeError("notifications.json 损坏"),
        ):
            response = self.client.get("/api/company/alerts")
        self.assertEqual(response.status_code, 503)
        body = response.get_json()
        self.assertEqual(body["data"], None)
        self.assertEqual(body["error"]["code"], "company_alerts_unavailable")
        self.assertTrue(body["error"]["retriable"])

    def test_missing_kind_and_non_dict_rows_are_ignored(self) -> None:
        items = [
            {"id": 2, "title": "no-kind", "read": False},
            "not-a-dict",
            alert(id=1, read=False),
        ]
        with mock.patch("backend.notify.list_items", return_value=items):
            data = self.client.get("/api/company/alerts").get_json()["data"]
        self.assertEqual([item["id"] for item in data["items"]], [1])
        self.assertEqual(data["unread"], 1)

    def test_empty_notifications_is_200_with_empty_list(self) -> None:
        with mock.patch("backend.notify.list_items", return_value=[]):
            response = self.client.get("/api/company/alerts")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"], {"items": [], "unread": 0})


if __name__ == "__main__":
    unittest.main()
