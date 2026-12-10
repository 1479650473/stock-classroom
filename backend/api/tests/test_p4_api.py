# -*- coding: utf-8 -*-
"""P4 测试：公司告警「已读 / 静默」的 HTTP 契约 + emit 静默语义。

覆盖：

- ``POST /api/company/alerts/read``：只动 ``kind=company``；``ids`` 缺省 = 全部；
  ``all=true`` 优先；显式空数组不动作；无桌面通道 400；通知存储故障 503
  （``company_alerts_unavailable``，与 ``GET /alerts`` 同码）；非法 ids 400。
- ``POST /api/company/alerts/silence`` / ``GET /api/company/alerts/silence``：
  设置 / 取消（0/负数）/ 非法 minutes 400 / 非法 codes 400 / 过期与坏文件回退为
  ``active=false`` / 写盘失败 503 / 写端无通道 400（读端不需要通道）。
- 静默语义（``backend.company.alerts``）：``emit`` 静默时不调用
  ``notify.push``；``codes`` 限定只挡对应告警码；坏文件 fail-open（记 warning）；
  2s 缓存命中；原子写不留临时文件。

约定（与 test_p1_api / test_p1 一致）：

- 告警存储一律 **mock** ``backend.notify.list_items`` / ``mark_read`` / ``push``，
  绝不写真实 ``data/notifications.json``；
- 静默文件通过 ``SC_COMPANY_ALERT_SILENCE`` 注入临时路径，绝不写真实
  ``data/company_alert_silence.json``；
- 过期场景直接写 ``until`` 为过去的文件（不 sleep），缓存用
  ``alerts._reset_silence_cache()`` 显式失效。

运行::

    cd D:\\小光工作区\\projects\\stock-classroom
    C:\\Python314\\python.exe -m unittest backend.api.tests.test_p4_api -v
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from flask import Flask

from backend import notify
from backend.api.blueprints import company as company_bp
from backend.company import alerts

#: 静默写端需要的桌面通道头（Flask test client 的 environ 写法）。
DESKTOP_HEADER = {"HTTP_X_COMPANY_CHANNEL": "desktop"}


def alert(**overrides):
    """构造一条通知中心记录（默认是公司类未读 warn）。"""
    item = {
        "id": 1,
        "ts": "2026-11-04 03:30:00",
        "kind": "company",
        "level": "warn",
        "title": "看门狗已重启运行时",
        "detail": "运行时进程在但健康连续失败 3 次，已重启",
        "read": False,
        "extra": {"code": "WATCHDOG_EVENT", "action": "restart"},
    }
    item.update(overrides)
    return item


def fake_notify_store(items):
    """``notify.list_items`` 替身：``unread_only`` 过滤 + 最新在前（与真实实现同义）。"""

    def _list_items(limit=50, unread_only=False):
        rows = [item for item in items if not item.get("read")] if unread_only else list(items)
        return list(reversed(rows))[: max(1, int(limit))]

    return _list_items


def make_client(*, desktop: bool = True):
    app = Flask(__name__)
    app.config.update(TESTING=True)
    app.register_blueprint(company_bp.bp)
    client = app.test_client()
    if desktop:
        client.environ_base.update(DESKTOP_HEADER)
    return client


class _SilenceEnvCase(unittest.TestCase):
    """把静默文件与进程内缓存隔离到临时目录（绝不碰真实 data/）。"""

    def setUp(self) -> None:
        saved = os.environ.get(alerts.SILENCE_PATH_ENV)
        self.addCleanup(self._restore_env, saved)
        temporary = tempfile.TemporaryDirectory(prefix="p4-alert-silence-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "alert_silence.json"
        os.environ[alerts.SILENCE_PATH_ENV] = str(self.path)
        alerts._reset_silence_cache()
        self.addCleanup(alerts._reset_silence_cache)

    @staticmethod
    def _restore_env(saved: str | None) -> None:
        if saved is None:
            os.environ.pop(alerts.SILENCE_PATH_ENV, None)
        else:
            os.environ[alerts.SILENCE_PATH_ENV] = saved

    def write_silence(self, *, minutes: int, codes=None) -> dict:
        """直接写一份静默文件（过期用例用：``minutes`` 可为负数）。"""
        current = datetime.now().astimezone()
        payload = {
            "until": (current + timedelta(minutes=minutes)).isoformat(timespec="seconds"),
            "codes": codes,
            "at": current.isoformat(timespec="seconds"),
        }
        self.path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        alerts._reset_silence_cache()
        return payload


# ══════════════════════════════════════════════════════════════════
# 1) POST /api/company/alerts/read
# ══════════════════════════════════════════════════════════════════
class AlertsReadApiTest(_SilenceEnvCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = make_client()
        self.bare = make_client(desktop=False)

    def test_read_requires_desktop_channel(self) -> None:
        with mock.patch("backend.notify.mark_read") as mark:
            response = self.bare.post("/api/company/alerts/read", json={"all": True})
        self.assertEqual(response.status_code, 400)
        body = response.get_json()
        self.assertEqual(body["data"], None)
        self.assertEqual(body["error"]["code"], "company_human_channel_required")
        mark.assert_not_called()

    def test_read_all_marks_only_company_unread(self) -> None:
        store = [
            alert(id=1),                                     # company 未读（最旧）
            {"id": 2, "kind": "job", "read": False, "level": "info"},
            alert(id=3, read=True),                          # company 已读 → 不算
            {"id": 4, "kind": "daily", "read": False, "level": "warn"},
            alert(id=5),                                     # company 未读（最新）
        ]
        with mock.patch(
            "backend.notify.list_items", side_effect=fake_notify_store(store)
        ) as lister, mock.patch("backend.notify.mark_read", return_value=2) as mark:
            response = self.client.post("/api/company/alerts/read", json={"all": True})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data, {"marked": 2, "unread": 0})
        self.assertEqual(mark.call_args.args[0], [5, 1], "只把 company 未读 id 交给 mark_read")
        self.assertEqual(lister.call_args.kwargs["unread_only"], True)
        self.assertEqual(lister.call_args.kwargs["limit"], notify.MAX_KEEP)

    def test_read_defaults_to_all_when_ids_missing(self) -> None:
        store = [alert(id=7), alert(id=5), alert(id=3)]
        with mock.patch(
            "backend.notify.list_items", side_effect=fake_notify_store(store)
        ), mock.patch("backend.notify.mark_read", return_value=3) as mark:
            data = self.client.post("/api/company/alerts/read", json={}).get_json()["data"]
        self.assertEqual(data, {"marked": 3, "unread": 0})
        self.assertEqual(mark.call_args.args[0], [3, 5, 7])
        self.assertEqual(len(mark.call_args.args[0]), 3, "缺省 = 全部 company 未读")

    def test_read_ids_only_marks_given_company_ids(self) -> None:
        store = [alert(id=3), alert(id=5), alert(id=7), {"id": 4, "kind": "daily", "read": False}]
        with mock.patch(
            "backend.notify.list_items", side_effect=fake_notify_store(store)
        ), mock.patch("backend.notify.mark_read", return_value=1) as mark:
            data = self.client.post(
                "/api/company/alerts/read", json={"ids": [5, 4, 999]}
            ).get_json()["data"]
        self.assertEqual(data, {"marked": 1, "unread": 2}, "daily 的 4 与非存在 999 被忽略")
        self.assertEqual(mark.call_args.args[0], [5])

    def test_read_accepts_numeric_string_ids(self) -> None:
        store = [alert(id=5)]
        with mock.patch(
            "backend.notify.list_items", side_effect=fake_notify_store(store)
        ), mock.patch("backend.notify.mark_read", return_value=1) as mark:
            data = self.client.post(
                "/api/company/alerts/read", json={"ids": ["5"]}
            ).get_json()["data"]
        self.assertEqual(data["marked"], 1)
        self.assertEqual(mark.call_args.args[0], [5])

    def test_read_explicit_empty_ids_is_noop(self) -> None:
        store = [alert(id=5), alert(id=3)]
        with mock.patch(
            "backend.notify.list_items", side_effect=fake_notify_store(store)
        ), mock.patch("backend.notify.mark_read") as mark:
            data = self.client.post(
                "/api/company/alerts/read", json={"ids": []}
            ).get_json()["data"]
        self.assertEqual(data, {"marked": 0, "unread": 2}, "空选择不等于全部")
        mark.assert_not_called()

    def test_read_without_company_unread_never_calls_mark_read(self) -> None:
        # 关键回归：notify.mark_read([]) 的语义是"全部已读"，不能在无目标时调用
        store = [
            {"id": 2, "kind": "job", "read": False, "level": "info"},
            {"id": 1, "kind": "daily", "read": False, "level": "warn"},
        ]
        with mock.patch(
            "backend.notify.list_items", side_effect=fake_notify_store(store)
        ), mock.patch("backend.notify.mark_read") as mark:
            data = self.client.post("/api/company/alerts/read", json={}).get_json()["data"]
        self.assertEqual(data, {"marked": 0, "unread": 0})
        mark.assert_not_called()

    def test_read_all_true_wins_over_ids(self) -> None:
        store = [alert(id=3), alert(id=5), alert(id=7)]
        with mock.patch(
            "backend.notify.list_items", side_effect=fake_notify_store(store)
        ), mock.patch("backend.notify.mark_read", return_value=3) as mark:
            data = self.client.post(
                "/api/company/alerts/read", json={"ids": [3], "all": True}
            ).get_json()["data"]
        self.assertEqual(data, {"marked": 3, "unread": 0})
        self.assertEqual(mark.call_args.args[0], [7, 5, 3])

    def test_read_rejects_bad_body_and_ids(self) -> None:
        cases = [
            ([1, 2], "body"),                 # JSON 数组不是 object
            ({"ids": 5}, "ids"),              # 不是数组
            ({"ids": "5"}, "ids"),            # 字符串不是数组
            ({"ids": [True]}, "ids"),         # bool 不是 id
            ({"ids": [1.5]}, "ids"),          # 小数不是 id
            ({"ids": ["abc"]}, "ids"),        # 非数字串
            ({"ids": [-1]}, "ids"),           # 非正整数
            ({"ids": list(range(1, company_bp.ALERT_READ_MAX_IDS + 2))}, "ids"),  # 超量
        ]
        for payload, field in cases:
            with self.subTest(payload=str(payload)[:40], field=field):
                response = self.client.post("/api/company/alerts/read", json=payload)
                self.assertEqual(response.status_code, 400)
                body = response.get_json()
                self.assertEqual(body["error"]["code"], "company_invalid_argument")
                self.assertEqual(body["error"]["details"]["field"], field)

    def test_read_notify_failure_returns_503(self) -> None:
        with mock.patch(
            "backend.notify.list_items", side_effect=RuntimeError("notifications.json 损坏")
        ):
            response = self.client.post("/api/company/alerts/read", json={"all": True})
        self.assertEqual(response.status_code, 503)
        body = response.get_json()
        self.assertEqual(body["data"], None)
        self.assertEqual(body["error"]["code"], "company_alerts_unavailable")
        self.assertTrue(body["error"]["retriable"])

    def test_read_mark_failure_returns_503(self) -> None:
        store = [alert(id=5)]
        with mock.patch(
            "backend.notify.list_items", side_effect=fake_notify_store(store)
        ), mock.patch("backend.notify.mark_read", side_effect=OSError("磁盘满")):
            response = self.client.post("/api/company/alerts/read", json={"all": True})
        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.get_json()["error"]["code"], "company_alerts_unavailable"
        )


# ══════════════════════════════════════════════════════════════════
# 2) POST/GET /api/company/alerts/silence
# ══════════════════════════════════════════════════════════════════
class AlertSilenceApiTest(_SilenceEnvCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = make_client()
        self.bare = make_client(desktop=False)

    def test_get_before_any_silence_is_inactive_200(self) -> None:
        response = self.client.get("/api/company/alerts/silence")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["code"], 0)
        self.assertEqual(
            response.get_json()["data"],
            {
                "ok": True,
                "active": False,
                "until": None,
                "codes": None,
                "remaining_seconds": 0,
                "at": None,
            },
        )
        self.assertFalse(self.path.exists(), "只读端点不建文件")

    def test_post_requires_desktop_channel(self) -> None:
        response = self.bare.post("/api/company/alerts/silence", json={"minutes": 60})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json()["error"]["code"], "company_human_channel_required"
        )
        self.assertFalse(self.path.exists())

    def test_post_sets_state_and_get_reflects_it(self) -> None:
        response = self.client.post(
            "/api/company/alerts/silence",
            json={"minutes": 60, "codes": [alerts.MODEL_METRIC_BREACH]},
        )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertTrue(data["ok"])
        self.assertTrue(data["active"])
        self.assertEqual(data["codes"], [alerts.MODEL_METRIC_BREACH])
        self.assertGreaterEqual(data["remaining_seconds"], 3500)
        self.assertLessEqual(data["remaining_seconds"], 3600)
        self.assertIsNotNone(alerts._parse_iso(data["until"]))
        self.assertIsNotNone(alerts._parse_iso(data["at"]))
        # GET 同一份状态（remaining_seconds 会随秒数走，单独放宽比较）
        fetched = self.client.get("/api/company/alerts/silence").get_json()["data"]
        self.assertTrue(fetched["active"])
        self.assertEqual(fetched["until"], data["until"])
        self.assertEqual(fetched["codes"], data["codes"])
        self.assertEqual(fetched["at"], data["at"])
        # 文件契约：until / at / codes；原子写不留临时文件
        stored = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(set(stored), {"until", "at", "codes"})
        self.assertEqual(stored["codes"], [alerts.MODEL_METRIC_BREACH])
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_post_zero_or_negative_cancels(self) -> None:
        self.client.post("/api/company/alerts/silence", json={"minutes": 30})
        self.assertTrue(self.path.exists())
        for minutes in (0, -5):
            with self.subTest(minutes=minutes):
                self.client.post("/api/company/alerts/silence", json={"minutes": 30})
                data = self.client.post(
                    "/api/company/alerts/silence", json={"minutes": minutes}
                ).get_json()["data"]
                self.assertTrue(data["ok"])
                self.assertFalse(data["active"])
                self.assertIsNone(data["until"])
                self.assertEqual(data["remaining_seconds"], 0)
                self.assertFalse(self.path.exists(), "取消静默 = 删除文件（幂等）")

    def test_post_rejects_invalid_minutes(self) -> None:
        cases = [
            {},
            {"minutes": None},
            {"minutes": True},
            {"minutes": 1.5},
            {"minutes": "abc"},
            {"minutes": alerts.MAX_SILENCE_MINUTES + 1},
        ]
        for payload in cases:
            with self.subTest(payload=str(payload)):
                response = self.client.post("/api/company/alerts/silence", json=payload)
                self.assertEqual(response.status_code, 400)
                body = response.get_json()
                self.assertEqual(body["error"]["code"], "company_invalid_argument")
                self.assertEqual(body["error"]["details"]["field"], "minutes")
        self.assertFalse(self.path.exists(), "非法请求不落文件")

    def test_post_rejects_invalid_codes(self) -> None:
        for codes in ("MODEL_METRIC_BREACH", [1], [{"code": "x"}]):
            with self.subTest(codes=str(codes)):
                response = self.client.post(
                    "/api/company/alerts/silence", json={"minutes": 10, "codes": codes}
                )
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.get_json()["error"]["details"]["field"], "codes"
                )
        self.assertFalse(self.path.exists())

    def test_get_expired_silence_reports_inactive(self) -> None:
        self.write_silence(minutes=-5)
        data = self.client.get("/api/company/alerts/silence").get_json()["data"]
        self.assertFalse(data["active"])
        self.assertIsNone(data["until"])
        self.assertEqual(data["remaining_seconds"], 0)

    def test_get_corrupt_file_falls_back_to_unsilenced(self) -> None:
        self.path.write_text("{ not json", encoding="utf-8")
        alerts._reset_silence_cache()
        with self.assertLogs("backend.company.alerts", level="WARNING"):
            response = self.client.get("/api/company/alerts/silence")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.get_json()["data"]["active"])

    def test_post_io_failure_returns_503(self) -> None:
        with mock.patch.object(alerts, "silence", side_effect=OSError("disk full")):
            response = self.client.post(
                "/api/company/alerts/silence", json={"minutes": 60}
            )
        self.assertEqual(response.status_code, 503)
        body = response.get_json()
        self.assertEqual(body["error"]["code"], "company_alert_silence_unavailable")
        self.assertTrue(body["error"]["retriable"])


# ══════════════════════════════════════════════════════════════════
# 3) emit / is_silenced 语义（模块级，不经 HTTP）
# ══════════════════════════════════════════════════════════════════
class AlertSilenceEmitTest(_SilenceEnvCase):
    def test_emit_is_not_pushed_while_silenced(self) -> None:
        alerts.silence(60)
        with mock.patch("backend.notify.push") as push:
            result = alerts.emit("error", alerts.SCHEDULE_FAILED, "调度失败", "详情")
        self.assertTrue(result["ok"])
        self.assertTrue(result["silenced"])
        self.assertIsNotNone(result["until"])
        push.assert_not_called()

    def test_emit_pushes_again_after_unsilence(self) -> None:
        alerts.silence(60)
        alerts.unsilence()
        with mock.patch("backend.notify.push", return_value={}) as push:
            result = alerts.emit("warn", alerts.SCHEDULE_PARTIAL, "部分失败")
        self.assertTrue(result["ok"])
        self.assertNotIn("silenced", result)
        push.assert_called_once()

    def test_is_silenced_honours_code_scope(self) -> None:
        state = alerts.silence(60, codes=[alerts.MODEL_METRIC_BREACH])
        self.assertEqual(state["codes"], [alerts.MODEL_METRIC_BREACH])
        self.assertTrue(alerts.is_silenced(alerts.MODEL_METRIC_BREACH))
        self.assertFalse(alerts.is_silenced(alerts.SCHEDULE_FAILED))
        self.assertTrue(alerts.is_silenced(), "不给 code 时代表'有静默生效'")
        with mock.patch("backend.notify.push", return_value={}) as push:
            alerts.emit("warn", alerts.SCHEDULE_FAILED, "别的码")
            alerts.emit("warn", alerts.MODEL_METRIC_BREACH, "越界")
        self.assertEqual(push.call_count, 1)
        self.assertEqual(
            push.call_args.kwargs["extra"]["code"], alerts.SCHEDULE_FAILED
        )

    def test_unscoped_silence_covers_every_code(self) -> None:
        state = alerts.silence(60)
        self.assertIsNone(state["codes"])
        self.assertTrue(alerts.is_silenced())
        self.assertTrue(alerts.is_silenced(alerts.SCHEDULE_FAILED))
        self.assertTrue(alerts.is_silenced("ANY_FUTURE_CODE"))

    def test_expired_silence_does_not_block_emit(self) -> None:
        self.write_silence(minutes=-1)
        self.assertFalse(alerts.is_silenced(alerts.SCHEDULE_FAILED))
        with mock.patch("backend.notify.push", return_value={}) as push:
            result = alerts.emit("error", alerts.SCHEDULE_FAILED, "过期后仍应推送")
        self.assertNotIn("silenced", result)
        push.assert_called_once()

    def test_corrupt_file_is_fail_open(self) -> None:
        self.path.write_text("[]", encoding="utf-8")  # 合法 JSON 但不是 object
        alerts._reset_silence_cache()
        with self.assertLogs("backend.company.alerts", level="WARNING"):
            state = alerts.silence_state()
        self.assertFalse(state["active"])
        self.assertFalse(alerts.is_silenced(alerts.SCHEDULE_FAILED))
        with mock.patch("backend.notify.push", return_value={}) as push:
            alerts.emit("error", alerts.SCHEDULE_FAILED, "坏文件不能吞告警")
        push.assert_called_once()

    def test_cache_serves_recent_reads(self) -> None:
        with mock.patch.object(alerts, "SILENCE_CACHE_SECONDS", 60.0):
            alerts.silence(60)
            self.assertTrue(alerts.is_silenced())
            self.path.unlink()  # 模拟"另一进程取消静默"，但本进程缓存还没过期
            self.assertTrue(alerts.is_silenced(), "2s 缓存内不重新读盘")
            alerts._reset_silence_cache()
            self.assertFalse(alerts.is_silenced(), "清缓存后立刻看到最新状态")

    def test_silence_coercion_and_limits(self) -> None:
        self.assertTrue(alerts.silence("5")["active"], "数字字符串按整数处理")
        alerts.unsilence()
        for bad in (True, None, 1.5, "abc", 0.5):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    alerts.silence(bad)
        with self.assertRaises(ValueError):
            alerts.silence(alerts.MAX_SILENCE_MINUTES + 1)
        with self.assertRaises(ValueError):
            alerts.silence(10, codes="MODEL_METRIC_BREACH")
        with self.assertRaises(ValueError):
            alerts.silence(10, codes=[1])
        self.assertFalse(self.path.exists(), "非法入参不落文件")

    def test_silence_file_is_atomic_and_parseable(self) -> None:
        state = alerts.silence(5, codes=[alerts.MODEL_METRIC_BREACH])
        stored = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(stored["codes"], [alerts.MODEL_METRIC_BREACH])
        until = alerts._parse_iso(stored["until"])
        at = alerts._parse_iso(stored["at"])
        self.assertIsNotNone(until)
        self.assertIsNotNone(at)
        self.assertGreater(until, at)
        self.assertGreater(until, datetime.now().astimezone())
        self.assertEqual(list(self.root.glob("*.tmp")), [])
        self.assertTrue(state["active"])

    def test_silenced_state_never_touches_notify(self) -> None:
        # 静默判定只读自己的小文件：emit 在静默中连 notify 模块都不需要可用
        alerts.silence(60)
        with mock.patch(
            "backend.notify.push", side_effect=AssertionError("静默中不应调用 notify")
        ):
            result = alerts.emit("error", alerts.SCHEDULE_FAILED, "t")
        self.assertTrue(result["silenced"])
        self.assertNotIn("error", result)


if __name__ == "__main__":
    unittest.main()
