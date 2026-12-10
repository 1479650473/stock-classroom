# -*- coding: utf-8 -*-
"""原生 Harness API 测试（fake manager，不启动 Node/不联网）。"""
from __future__ import annotations

import io
import json
import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.api.blueprints import harness as harness_bp
from backend.native_harness.manager import HarnessCommandError

CHANNEL = {"X-Company-Channel": "desktop"}


class FakeManager:
    def __init__(self) -> None:
        self.alive = True
        self.model = "deepseek-flash"
        self.calls: list[tuple] = []
        self.events: queue.Queue = queue.Queue()

    def info(self) -> dict:
        self.calls.append(("info",))
        return {
            "model": "deepseek-flash",
            "preset": "standard",
            "tools": ["echo", "now"],
            "skills": [],
            "mcp": {"ready": True},
        }

    def configure_model(self, model: str) -> dict:
        self.calls.append(("configure_model", model))
        self.model = model
        return {"model": model}

    def state(self) -> dict:
        self.calls.append(("state",))
        return {
            "status": "idle",
            "session_id": "native-supervisor",
            "model": "deepseek-flash",
            "last_seq": 0,
            "message_count": 0,
        }

    def sessions(self) -> dict:
        self.calls.append(("sessions",))
        return {
            "current": "native-supervisor",
            "sessions": [
                {"id": "native-supervisor", "message_count": 2, "last_at": "2026-01-01T00:00:00Z"}
            ],
        }

    def new_session(self) -> dict:
        self.calls.append(("new_session",))
        return {"current": "native-new", "sessions": [], "session_id": "native-new"}

    def switch_session(self, session_id: str) -> dict:
        self.calls.append(("switch_session", session_id))
        return {"current": session_id, "sessions": [], "session_id": session_id}

    def branch_session(self, before_seq: int) -> dict:
        self.calls.append(("branch_session", before_seq))
        return {"current": "native-branch", "sessions": [], "session_id": "native-branch"}

    def provider_models(self) -> dict:
        self.calls.append(("provider_models",))
        return {
            "object": "list",
            "data": [
                {
                    "id": "deepseek-flash",
                    "object": "model",
                    "owned_by": "deepseek",
                    "context_window": 1000000,
                    "input_modalities": ["text", "image"],
                }
            ],
        }

    def provider_balance(self) -> dict:
        self.calls.append(("provider_balance",))
        return {
            "is_available": True,
            "balance_infos": [
                {
                    "currency": "CNY",
                    "total_balance": "12.34",
                    "granted_balance": "0.00",
                    "topped_up_balance": "12.34",
                }
            ],
        }

    def group_state(self) -> dict:
        self.calls.append(("group_state",))
        return {
            "status": "idle",
            "turn": 2,
            "last_message_seq": 5,
            "members": [
                {"id": "user", "kind": "user", "role": "user", "name": "老板", "title": "人类"},
                {"id": "supervisor", "kind": "main-agent", "role": "supervisor", "name": "公司主管", "title": "统筹"},
                {"id": "data", "kind": "main-agent", "role": "employee", "name": "数据部", "title": "数据与快照"},
            ],
        }

    def group_messages(self, after: int = 0, limit: int = 100) -> dict:
        self.calls.append(("group_messages", after, limit))
        return {
            "items": [
                {
                    "seq": 1,
                    "id": "group-1",
                    "at": "2026-01-01T00:00:00Z",
                    "turn": 1,
                    "sender": {"kind": "user", "id": "user", "name": "老板"},
                    "kind": "user",
                    "text": "你好",
                    "mentions": [],
                }
            ],
            "next_after": 1,
        }

    def group_prompt(self, text: str, mentions: list[str] | None = None) -> dict:
        self.calls.append(("group_prompt", text, mentions or []))
        return {"accepted": True, "request_id": "group-test"}

    def group_interrupt(self) -> dict:
        self.calls.append(("group_interrupt",))
        return {"interrupted": True}

    def group_prune(self, before_iso: str, keep_last: int = 50) -> dict:
        self.calls.append(("group_prune", before_iso, keep_last))
        return {"removed": 2, "backup": "messages.backup-test.jsonl", "remaining": 1}

    def group_backups(self) -> dict:
        self.calls.append(("group_backups",))
        return {
            "items": [
                {
                    "name": "messages.backup-test.jsonl",
                    "bytes": 100,
                    "modified_at": "2026-01-01T00:00:00Z",
                    "message_count": 2,
                    "first_at": "2026-01-01T00:00:00Z",
                    "last_at": "2026-01-01T00:01:00Z",
                }
            ]
        }

    def group_restore(self, backup_name: str) -> dict:
        self.calls.append(("group_restore", backup_name))
        return {"restored": 2, "safety_backup": "messages.before-restore-test.jsonl", "last_seq": 9}

    def group_backup_delete(self, backup_name: str) -> dict:
        self.calls.append(("group_backup_delete", backup_name))
        return {"deleted": True, "backup": backup_name}

    def group_audit(self, limit: int = 50) -> dict:
        self.calls.append(("group_audit", limit))
        return {"items": [{"action": "prune", "removed": 2}]}

    def group_set_backup_keep(self, backup_keep: int) -> dict:
        self.calls.append(("group_set_backup_keep", backup_keep))
        return {"backup_keep": backup_keep}

    def employee_prompt(self, employee_id: str, text: str) -> dict:
        self.calls.append(("employee_prompt", employee_id, text))
        return {"accepted": True, "employee_id": employee_id}

    def employee_team_op(self, employee_id: str, team_action: str, **kwargs) -> dict:
        self.calls.append(("employee_team_op", employee_id, team_action, kwargs))
        return {"ok": True, "team": {"roster": [], "tasks": []}}

    def group_import(self, messages: list) -> dict:
        self.calls.append(("group_import", len(messages)))
        return {"imported": len(messages), "skipped": 0, "duplicates": 0}

    def group_configure_retention(
        self, days: int, keep_last: int, interval_ms: int
    ) -> dict:
        self.calls.append(("group_configure_retention", days, keep_last, interval_ms))
        return {"days": days, "keep_last": keep_last, "interval_ms": interval_ms}

    def stats(self) -> dict:
        self.calls.append(("stats",))
        return {
            "stats": {
                "messages": 4,
                "user_messages": 2,
                "assistant_messages": 2,
                "tool_calls": 1,
                "tool_errors": 0,
                "first_at": "x",
                "last_at": "y",
                "duration_ms": 1200,
                "usage": {"input": 100, "output": 40, "total": 140, "cached": 0, "reasoning": 0},
            },
            "usage": {"inputTokens": 100, "outputTokens": 40, "totalTokens": 140},
            "context": {"used": 100, "limit": 128000, "percent": 0.1},
            "reasoning_effort": "high",
            "thinking": "enabled",
        }

    def configure_reasoning(self, effort: str) -> dict:
        self.calls.append(("configure_reasoning", effort))
        return {"reasoning_effort": effort}

    def permissions(self) -> dict:
        self.calls.append(("permissions",))
        return {
            "preset": "standard",
            "tools": [
                {"name": "sc_book_state", "description": "read", "requiresApproval": False},
                {"name": "sc_evidence_record", "description": "write", "requiresApproval": True},
            ],
        }

    def export_session(self, session_id: str) -> dict:
        self.calls.append(("export_session", session_id))
        return {
            "format": "stock-classroom-harness-session/v1",
            "session": {"id": session_id, "name": ""},
            "event_count": 1,
            "events": [{"seq": 1, "type": "user/message", "at": "x", "data": {"text": "hi"}}],
        }

    def import_session(self, name: str, events: list) -> dict:
        self.calls.append(("import_session", name, len(events)))
        return {"session_id": "native-import-test", "name": name, "event_count": len(events)}

    def rename_session(self, session_id: str, name: str) -> dict:
        self.calls.append(("rename_session", session_id, name))
        return {"current": "native-supervisor", "sessions": [], "session_id": session_id}

    def delete_session(self, session_id: str) -> dict:
        self.calls.append(("delete_session", session_id))
        return {"current": "native-supervisor", "sessions": []}

    def messages(self, after: int = 0, limit: int = 100, before: int = 0) -> dict:
        self.calls.append(("messages", after, limit, before))
        return {"items": [], "next_after": after, "message_count": 0}

    def prompt(self, text: str, attachments: list | None = None, images: list | None = None) -> dict:
        self.calls.append(("prompt", text, attachments or [], images or []))
        return {"accepted": True, "request_id": "native-test"}

    def interrupt(self) -> dict:
        self.calls.append(("interrupt",))
        return {"interrupted": True}

    def tasks(self) -> dict:
        self.calls.append(("tasks",))
        return {
            "tasks": [
                {
                    "id": "task-1",
                    "department": "data",
                    "department_name": "数据部",
                    "status": "done",
                    "title": "数据体检",
                    "instruction": "检查数据",
                    "result": "ok",
                    "owner_main_agent": "data",
                    "session_id": "task-task-1",
                    "model": "deepseek-flash",
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-01T00:01:00Z",
                }
            ],
            "departments": [{"id": "data", "name": "数据部"}],
        }

    def task_detail(self, task_id: str) -> dict:
        self.calls.append(("task_detail", task_id))
        return {
            "task": {"id": task_id, "title": "数据体检", "status": "done"},
            "events": [
                {"seq": 1, "type": "message", "role": "user", "text": "检查"},
                {"seq": 2, "type": "tool_call", "name": "sc_data_quality_report"},
            ],
        }

    def cancel_task(self, task_id: str) -> dict:
        self.calls.append(("cancel_task", task_id))
        return {"task_id": task_id, "cancelled": True}

    def approvals(self) -> list[dict]:
        self.calls.append(("approvals",))
        return [
            {
                "approval_id": "ap-1",
                "name": "sc_evidence_record",
                "reason": "write",
            }
        ]

    def resolve_approval(self, approval_id: str, approved: bool, reason: str = "") -> dict:
        self.calls.append(("resolve_approval", approval_id, approved, reason))
        return {"resolved": True, "approved": approved}

    def ensure_started(self) -> dict:
        self.calls.append(("ensure_started",))
        return {"engine": "fake"}

    def start(self) -> dict:
        self.calls.append(("start",))
        return {"engine": "fake"}

    def stop(self) -> None:
        self.calls.append(("stop",))

    def subscribe(self) -> queue.Queue:
        self.calls.append(("subscribe",))
        return self.events

    def unsubscribe(self, subscriber: queue.Queue) -> None:
        self.calls.append(("unsubscribe",))


class HarnessApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from backend.api.server import create_app

        cls.app = create_app()
        cls.app.config.update(TESTING=True)

    def setUp(self) -> None:
        self.manager = FakeManager()
        patcher = mock.patch.object(harness_bp, "get_manager", return_value=self.manager)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = self.app.test_client()

    # -- 闸门 ----------------------------------------------------------
    def test_requires_desktop_channel(self) -> None:
        response = self.client.get("/api/harness/state")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["code"], "company_human_channel_required")

    def test_rejects_non_local(self) -> None:
        response = self.client.get(
            "/api/harness/state",
            headers=CHANNEL,
            environ_base={"REMOTE_ADDR": "10.0.0.9"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json()["error"]["code"], "company_local_only")

    # -- 读 ------------------------------------------------------------
    def test_state_returns_engine_state(self) -> None:
        response = self.client.get("/api/harness/state", headers=CHANNEL)
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["code"], 0)
        self.assertEqual(body["data"]["status"], "idle")
        self.assertEqual(body["data"]["runtime"], {"alive": True})
        self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_messages_validation_and_page(self) -> None:
        response = self.client.get("/api/harness/messages?after=-1", headers=CHANNEL)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["details"]["reason"], "invalid_after")

        response = self.client.get("/api/harness/messages?limit=0", headers=CHANNEL)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"]["details"]["reason"], "invalid_limit")

        response = self.client.get("/api/harness/messages?after=3&limit=10", headers=CHANNEL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["items"], [])
        self.assertIn(("messages", 3, 10, 0), self.manager.calls)

        older = self.client.get(
            "/api/harness/messages?before=9&limit=5", headers=CHANNEL
        )
        self.assertEqual(older.status_code, 200)
        self.assertIn(("messages", 0, 5, 9), self.manager.calls)
        self.assertEqual(
            self.client.get(
                "/api/harness/messages?before=-1", headers=CHANNEL
            ).get_json()["error"]["details"]["reason"],
            "invalid_before",
        )

    # -- 写 ------------------------------------------------------------
    def test_send_validates_text(self) -> None:
        for payload, reason in (
            ({"text": "  "}, "empty_text"),
            ({"text": 1}, "invalid_text"),
            ({"text": "x" * 8001}, "text_too_long"),
        ):
            with self.subTest(reason=reason):
                response = self.client.post("/api/harness/messages", headers=CHANNEL, json=payload)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.get_json()["error"]["details"]["reason"], reason
                )

    def test_send_accepts_and_calls_engine(self) -> None:
        response = self.client.post(
            "/api/harness/messages", headers=CHANNEL, json={"text": " 你好 "}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["accepted"], True)
        self.assertTrue(
            any(call[0] == "prompt" and call[1] == "你好" for call in self.manager.calls)
        )

    def test_interrupt_start_stop(self) -> None:
        self.assertEqual(
            self.client.post("/api/harness/interrupt", headers=CHANNEL).status_code, 200
        )
        self.assertEqual(
            self.client.post("/api/harness/start", headers=CHANNEL).status_code, 200
        )
        self.assertEqual(
            self.client.post("/api/harness/stop", headers=CHANNEL).status_code, 200
        )
        self.assertIn(("interrupt",), self.manager.calls)
        self.assertIn(("start",), self.manager.calls)
        self.assertIn(("stop",), self.manager.calls)

    def test_tasks_endpoint(self) -> None:
        response = self.client.get("/api/harness/tasks", headers=CHANNEL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["tasks"][0]["id"], "task-1")
        self.assertIn(("tasks",), self.manager.calls)

    def test_attachment_upload_get_and_message(self) -> None:
        with tempfile.TemporaryDirectory(prefix="harness-attach-test-") as tmp:
            with mock.patch.object(harness_bp, "ATTACHMENT_DIR", Path(tmp)):
                response = self.client.post(
                    "/api/harness/attachments",
                    headers=CHANNEL,
                    data={"file": (io.BytesIO(b"hello attachment"), "note.txt")},
                    content_type="multipart/form-data",
                )
                self.assertEqual(response.status_code, 200)
                meta = response.get_json()["data"]
                self.assertEqual(meta["name"], "note.txt")
                self.assertEqual(meta["kind"], "file")

                fetched = self.client.get(
                    f"/api/harness/attachments/{meta['id']}", headers=CHANNEL
                )
                self.assertEqual(fetched.status_code, 200)
                self.assertEqual(fetched.data, b"hello attachment")
                fetched.close()

                sent = self.client.post(
                    "/api/harness/messages",
                    headers=CHANNEL,
                    json={"text": "", "attachments": [{"id": meta["id"]}]},
                )
                self.assertEqual(sent.status_code, 200)
                prompt_calls = [call for call in self.manager.calls if call[0] == "prompt"]
                self.assertTrue(prompt_calls)
                self.assertIn("[附件]", prompt_calls[-1][1])
                self.assertIn("note.txt", prompt_calls[-1][1])

                missing = self.client.post(
                    "/api/harness/messages",
                    headers=CHANNEL,
                    json={"text": "x", "attachments": [{"id": "nope"}]},
                )
                self.assertEqual(missing.status_code, 400)
                self.assertEqual(
                    missing.get_json()["error"]["details"]["reason"],
                    "attachment_not_found",
                )

    def test_file_search_and_refs(self) -> None:
        found = self.client.get("/api/harness/files?q=Settings.vue", headers=CHANNEL)
        self.assertEqual(found.status_code, 200)
        paths = [item["path"] for item in found.get_json()["data"]["items"]]
        self.assertIn("web/src/views/Settings.vue", paths)

        sent = self.client.post(
            "/api/harness/messages",
            headers=CHANNEL,
            json={"text": "", "file_refs": ["web/src/views/Settings.vue"]},
        )
        self.assertEqual(sent.status_code, 200)
        prompt = [call for call in self.manager.calls if call[0] == "prompt"][-1][1]
        self.assertIn("[引用文件]", prompt)
        self.assertIn("web/src/views/Settings.vue", prompt)

        bad = self.client.post(
            "/api/harness/messages",
            headers=CHANNEL,
            json={"text": "x", "file_refs": ["../secret.txt"]},
        )
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(
            bad.get_json()["error"]["details"]["reason"], "invalid_file_ref"
        )

    def test_task_detail_endpoint(self) -> None:
        response = self.client.get("/api/harness/tasks/task-1", headers=CHANNEL)
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["task"]["id"], "task-1")
        self.assertEqual(data["events"][1]["type"], "tool_call")
        self.assertIn(("task_detail", "task-1"), self.manager.calls)

        bad = self.client.get("/api/harness/tasks/" + "x" * 130, headers=CHANNEL)
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(
            bad.get_json()["error"]["details"]["reason"], "invalid_task_id"
        )

    def test_permissions_endpoint(self) -> None:
        response = self.client.get("/api/harness/permissions", headers=CHANNEL)
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["preset"], "standard")
        self.assertEqual(len(data["tools"]), 2)
        self.assertTrue(data["tools"][1]["requiresApproval"])
        self.assertIn(("permissions",), self.manager.calls)

    def test_employee_team_projection(self) -> None:
        response = self.client.get("/api/harness/employees/data/team", headers=CHANNEL)
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["lead"]["role"], "lead")
        self.assertEqual(data["lead"]["name"], "数据部")
        self.assertEqual(data["roster"][1]["role"], "teammate")
        self.assertEqual(data["roster"][1]["status"], "inactive")
        self.assertEqual(data["tasks"][0]["owner_id"], "data")
        self.assertEqual(data["counts"]["tasks"], 1)
        missing = self.client.get("/api/harness/employees/nobody/team", headers=CHANNEL)
        self.assertEqual(missing.status_code, 404)

    def test_employee_team_ops(self) -> None:
        response = self.client.post(
            "/api/harness/employees/factor/team/op",
            headers=CHANNEL,
            json={"action": "spawn", "name": "reviewer", "title": "审查"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["data"]["ok"])
        self.assertIn(
            ("employee_team_op", "factor", "spawn"), [(call[0], call[1], call[2]) for call in self.manager.calls]
        )
        bad = self.client.post(
            "/api/harness/employees/factor/team/op",
            headers=CHANNEL,
            json={"action": "nope"},
        )
        self.assertEqual(bad.status_code, 400)

    def test_employee_direct_prompt(self) -> None:
        response = self.client.post(
            "/api/harness/employees/factor/prompt",
            headers=CHANNEL,
            json={"text": "继续推进 Alpha 因子"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["accepted"], True)
        self.assertIn(
            ("employee_prompt", "factor", "继续推进 Alpha 因子"), self.manager.calls
        )
        missing = self.client.post(
            "/api/harness/employees/nobody/prompt",
            headers=CHANNEL,
            json={"text": "hello"},
        )
        self.assertEqual(missing.status_code, 404)

    def test_group_busy_returns_409(self) -> None:
        def busy(*args, **kwargs):
            raise HarnessCommandError("group_busy", "群聊正在处理上一条消息")

        self.manager.group_prompt = busy
        response = self.client.post(
            "/api/harness/group/messages",
            headers=CHANNEL,
            json={"text": "第二条并发消息"},
        )
        self.assertEqual(response.status_code, 409)
        body = response.get_json()
        self.assertEqual(body["error"]["code"], "group_busy")
        self.assertTrue(body["error"]["retriable"])

    def test_group_chat_endpoints(self) -> None:
        state = self.client.get("/api/harness/group", headers=CHANNEL)
        self.assertEqual(state.status_code, 200)
        data = state.get_json()["data"]
        self.assertEqual(data["turn"], 2)
        self.assertEqual(data["members"][1]["id"], "supervisor")
        self.assertIn(("group_state",), self.manager.calls)

        messages = self.client.get(
            "/api/harness/group/messages?after=0&limit=10", headers=CHANNEL
        )
        self.assertEqual(messages.status_code, 200)
        self.assertEqual(messages.get_json()["data"]["items"][0]["sender"]["id"], "user")
        self.assertIn(("group_messages", 0, 10), self.manager.calls)

        sent = self.client.post(
            "/api/harness/group/messages",
            headers=CHANNEL,
            json={"text": "请数据部查一下", "mentions": ["data"]},
        )
        self.assertEqual(sent.status_code, 200)
        self.assertIn(("group_prompt", "请数据部查一下", ["data"]), self.manager.calls)

        pruned = self.client.post(
            "/api/harness/group/prune",
            headers=CHANNEL,
            json={"before": "2026-01-01T00:00:00Z", "keep_last": 10},
        )
        self.assertEqual(pruned.status_code, 200)
        self.assertEqual(pruned.get_json()["data"]["removed"], 2)
        self.assertIn(
            ("group_prune", "2026-01-01T00:00:00Z", 10), self.manager.calls
        )

        backups = self.client.get("/api/harness/group/backups", headers=CHANNEL)
        self.assertEqual(backups.status_code, 200)
        self.assertEqual(backups.get_json()["data"]["items"][0]["message_count"], 2)
        self.assertIn(("group_backups",), self.manager.calls)

        restored = self.client.post(
            "/api/harness/group/restore",
            headers=CHANNEL,
            json={"backup": "messages.backup-test.jsonl"},
        )
        self.assertEqual(restored.status_code, 200)
        self.assertEqual(restored.get_json()["data"]["restored"], 2)
        self.assertIn(
            ("group_restore", "messages.backup-test.jsonl"), self.manager.calls
        )

        retention = self.client.post(
            "/api/harness/group/retention",
            headers=CHANNEL,
            json={"days": 30, "keep_last": 100, "interval_ms": 3600000},
        )
        self.assertEqual(retention.status_code, 200)
        self.assertEqual(retention.get_json()["data"]["days"], 30)
        self.assertIn(
            ("group_configure_retention", 30, 100, 3600000), self.manager.calls
        )

        keep = self.client.post(
            "/api/harness/group/backup-keep",
            headers=CHANNEL,
            json={"keep": 12},
        )
        self.assertEqual(keep.status_code, 200)
        self.assertEqual(keep.get_json()["data"]["backup_keep"], 12)
        self.assertIn(("group_set_backup_keep", 12), self.manager.calls)

        audit = self.client.get("/api/harness/group/audit?limit=20", headers=CHANNEL)
        self.assertEqual(audit.status_code, 200)
        self.assertEqual(audit.get_json()["data"]["items"][0]["action"], "prune")
        self.assertIn(("group_audit", 20), self.manager.calls)

        imported = self.client.post(
            "/api/harness/group/import",
            headers=CHANNEL,
            json={"messages": [{"text": "hello", "sender": {"id": "user"}}]},
        )
        self.assertEqual(imported.status_code, 200)
        self.assertEqual(imported.get_json()["data"]["imported"], 1)
        self.assertIn(("group_import", 1), self.manager.calls)

        deleted = self.client.delete(
            "/api/harness/group/backups/messages.backup-test.jsonl", headers=CHANNEL
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.get_json()["data"]["deleted"], True)
        self.assertIn(
            ("group_backup_delete", "messages.backup-test.jsonl"), self.manager.calls
        )

        exported = self.client.get("/api/harness/group/export", headers=CHANNEL)
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(exported.get_json()["data"]["format"], "stock-classroom-group-chat/v1")
        self.assertEqual(exported.get_json()["data"]["state"]["turn"], 2)
        self.assertEqual(len(exported.get_json()["data"]["messages"]), 1)

        interrupted = self.client.post("/api/harness/group/interrupt", headers=CHANNEL)
        self.assertEqual(interrupted.status_code, 200)
        self.assertIn(("group_interrupt",), self.manager.calls)

        invalid = self.client.post(
            "/api/harness/group/messages", headers=CHANNEL, json={"text": "  "}
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(
            invalid.get_json()["error"]["details"]["reason"], "empty_text"
        )

    def test_provider_models_and_balance(self) -> None:
        models = self.client.get("/api/harness/provider/models", headers=CHANNEL)
        self.assertEqual(models.status_code, 200)
        data = models.get_json()["data"]["data"]
        self.assertEqual(data[0]["id"], "deepseek-flash")
        self.assertIn("image", data[0]["input_modalities"])

        balance = self.client.get("/api/harness/provider/balance", headers=CHANNEL)
        self.assertEqual(balance.status_code, 200)
        info = balance.get_json()["data"]["balance_infos"][0]
        self.assertEqual(info["currency"], "CNY")
        self.assertEqual(info["total_balance"], "12.34")
        self.assertIn(("provider_models",), self.manager.calls)
        self.assertIn(("provider_balance",), self.manager.calls)

    def test_stats_and_reasoning(self) -> None:
        stats = self.client.get("/api/harness/stats", headers=CHANNEL)
        self.assertEqual(stats.status_code, 200)
        data = stats.get_json()["data"]
        self.assertEqual(data["stats"]["messages"], 4)
        self.assertEqual(data["reasoning_effort"], "high")
        self.assertIn(("stats",), self.manager.calls)

        changed = self.client.post(
            "/api/harness/reasoning", headers=CHANNEL, json={"effort": "low"}
        )
        self.assertEqual(changed.status_code, 200)
        self.assertIn(("configure_reasoning", "low"), self.manager.calls)

        auto = self.client.post(
            "/api/harness/reasoning", headers=CHANNEL, json={"effort": "auto"}
        )
        self.assertEqual(auto.status_code, 200)
        self.assertIn(("configure_reasoning", "auto"), self.manager.calls)

        invalid = self.client.post(
            "/api/harness/reasoning", headers=CHANNEL, json={"effort": "ultra"}
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(
            invalid.get_json()["error"]["details"]["reason"], "invalid_effort"
        )

    def test_session_export_import(self) -> None:
        exported = self.client.get(
            "/api/harness/sessions/native-supervisor/export", headers=CHANNEL
        )
        self.assertEqual(exported.status_code, 200)
        data = exported.get_json()["data"]
        self.assertEqual(data["format"], "stock-classroom-harness-session/v1")
        self.assertEqual(len(data["events"]), 1)
        self.assertIn(("export_session", "native-supervisor"), self.manager.calls)

        imported = self.client.post(
            "/api/harness/sessions/import",
            headers=CHANNEL,
            json={"name": "导入会话", "events": [{"type": "user/message", "data": {"text": "hi"}}]},
        )
        self.assertEqual(imported.status_code, 200)
        self.assertEqual(imported.get_json()["data"]["session_id"], "native-import-test")
        self.assertIn(("import_session", "导入会话", 1), self.manager.calls)

        invalid = self.client.post(
            "/api/harness/sessions/import",
            headers=CHANNEL,
            json={"events": []},
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(
            invalid.get_json()["error"]["details"]["reason"], "invalid_events"
        )

    def test_model_get_and_configure(self) -> None:
        response = self.client.get("/api/harness/model", headers=CHANNEL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["model"], "deepseek-flash")
        self.assertIn("deepseek-v4-pro", response.get_json()["data"]["options"])

        changed = self.client.post(
            "/api/harness/model",
            headers=CHANNEL,
            json={"model": "deepseek-v4-pro"},
        )
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.get_json()["data"]["model"], "deepseek-v4-pro")
        self.assertIn(("configure_model", "deepseek-v4-pro"), self.manager.calls)

        bad = self.client.post(
            "/api/harness/model", headers=CHANNEL, json={"model": "bad model!"}
        )
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(
            bad.get_json()["error"]["details"]["reason"], "invalid_model"
        )

    def test_sessions_list_new_and_switch(self) -> None:
        response = self.client.get("/api/harness/sessions", headers=CHANNEL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["current"], "native-supervisor")

        created = self.client.post(
            "/api/harness/sessions", headers=CHANNEL, json={"action": "new"}
        )
        self.assertEqual(created.status_code, 200)
        self.assertEqual(created.get_json()["data"]["current"], "native-new")
        self.assertIn(("new_session",), self.manager.calls)

        switched = self.client.post(
            "/api/harness/sessions",
            headers=CHANNEL,
            json={"action": "switch", "session_id": "native-supervisor"},
        )
        self.assertEqual(switched.status_code, 200)
        self.assertIn(("switch_session", "native-supervisor"), self.manager.calls)

        branched = self.client.post(
            "/api/harness/sessions",
            headers=CHANNEL,
            json={"action": "branch", "before_seq": 7},
        )
        self.assertEqual(branched.status_code, 200)
        self.assertEqual(branched.get_json()["data"]["current"], "native-branch")
        self.assertIn(("branch_session", 7), self.manager.calls)

        bad_branch = self.client.post(
            "/api/harness/sessions",
            headers=CHANNEL,
            json={"action": "branch", "before_seq": 0},
        )
        self.assertEqual(bad_branch.status_code, 400)
        self.assertEqual(
            bad_branch.get_json()["error"]["details"]["reason"],
            "invalid_before_seq",
        )

        renamed = self.client.post(
            "/api/harness/sessions",
            headers=CHANNEL,
            json={"action": "rename", "session_id": "native-supervisor", "name": "主会话"},
        )
        self.assertEqual(renamed.status_code, 200)
        self.assertIn(("rename_session", "native-supervisor", "主会话"), self.manager.calls)

        bad_name = self.client.post(
            "/api/harness/sessions",
            headers=CHANNEL,
            json={"action": "rename", "session_id": "native-supervisor", "name": ""},
        )
        self.assertEqual(bad_name.status_code, 400)
        self.assertEqual(
            bad_name.get_json()["error"]["details"]["reason"], "invalid_name"
        )

        deleted = self.client.post(
            "/api/harness/sessions",
            headers=CHANNEL,
            json={"action": "delete", "session_id": "native-old"},
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertIn(("delete_session", "native-old"), self.manager.calls)

        invalid = self.client.post(
            "/api/harness/sessions",
            headers=CHANNEL,
            json={"action": "switch", "session_id": "  "},
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(
            invalid.get_json()["error"]["details"]["reason"], "invalid_session_id"
        )
        bad_action = self.client.post(
            "/api/harness/sessions", headers=CHANNEL, json={"action": "unknown"}
        )
        self.assertEqual(bad_action.status_code, 400)
        self.assertEqual(
            bad_action.get_json()["error"]["details"]["reason"], "invalid_action"
        )

    def test_diagnostics_endpoint(self) -> None:
        response = self.client.get("/api/harness/diagnostics", headers=CHANNEL)
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertTrue(data["runtime"]["alive"])
        self.assertEqual(data["engine"]["preset"], "standard")
        self.assertEqual(data["engine"]["tools"], 2)
        self.assertEqual(data["tasks"]["total"], 1)
        self.assertEqual(data["tasks"]["running"], 0)
        self.assertFalse(data["legacy_dsh_runtime"]["required_by_harness"])

    def test_task_cancel_endpoint(self) -> None:
        response = self.client.post(
            "/api/harness/tasks/task-1/cancel", headers=CHANNEL, json={}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["data"]["cancelled"])
        self.assertIn(("cancel_task", "task-1"), self.manager.calls)

        bad = self.client.post(
            "/api/harness/tasks/" + "x" * 130 + "/cancel", headers=CHANNEL, json={}
        )
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.get_json()["error"]["details"]["reason"], "invalid_task_id")

    def test_approvals_list_and_decide(self) -> None:
        response = self.client.get("/api/harness/approvals", headers=CHANNEL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["count"], 1)
        self.assertEqual(response.get_json()["data"]["items"][0]["approval_id"], "ap-1")

        response = self.client.post(
            "/api/harness/approvals",
            headers=CHANNEL,
            json={"approval_id": "  ", "approved": True},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json()["error"]["details"]["reason"], "invalid_approval_id"
        )

        response = self.client.post(
            "/api/harness/approvals",
            headers=CHANNEL,
            json={"approval_id": "ap-1", "approved": "yes"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json()["error"]["details"]["reason"], "invalid_approved"
        )

        response = self.client.post(
            "/api/harness/approvals",
            headers=CHANNEL,
            json={"approval_id": "ap-1", "approved": True, "reason": "ok"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["data"]["resolved"])
        self.assertIn(("resolve_approval", "ap-1", True, "ok"), self.manager.calls)

    # -- SSE -----------------------------------------------------------
    def test_stream_emits_state_then_events(self) -> None:
        self.manager.events.put(
            {"type": "assistant_delta", "text": "你", "at": "2026-01-01T00:00:00Z"}
        )
        response = self.client.get(
            "/api/harness/stream?after=0", headers=CHANNEL, buffered=False
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn("text/event-stream", response.headers["Content-Type"])
        chunks: list[str] = []
        for raw in response.response:
            chunks.append(raw.decode("utf-8") if isinstance(raw, bytes) else str(raw))
            if len(chunks) >= 2:
                break
        response.close()
        payloads = [
            json.loads(chunk.strip().removeprefix("data: ").strip())
            for chunk in chunks
            if "data:" in chunk
        ]
        self.assertEqual(payloads[0]["type"], "state")
        self.assertEqual(payloads[1]["type"], "assistant_delta")


if __name__ == "__main__":
    unittest.main()
