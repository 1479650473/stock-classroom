# -*- coding: utf-8 -*-
"""Fake native-harness engine for manager tests.

Speaks the same newline-JSON protocol as ``harness/src/main.ts`` without Node or
any network call.
"""
from __future__ import annotations

import json
import sys


def out(record: dict) -> None:
    sys.stdout.write(json.dumps(record, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    messages: list[dict] = []
    seq = 0
    out(
        {
            "type": "ready",
            "engine": "fake-native-harness",
            "version": "test",
            "model": "deepseek-flash",
            "sessionId": "fake-supervisor",
            "stateDir": "fake",
            "tools": ["echo"],
            "apiKeyConfigured": True,
        }
    )
    for line in sys.stdin:
        text = line.strip()
        if not text:
            continue
        command = json.loads(text)
        cmd = command.get("cmd")
        cid = command.get("id")
        if cmd == "state":
            out(
                {
                    "type": "ack",
                    "id": cid,
                    "ok": True,
                    "data": {
                        "state": {
                            "status": "idle",
                            "sessionId": "fake-supervisor",
                            "model": "deepseek-flash",
                            "lastSeq": seq,
                            "messageCount": len(messages),
                            "tools": ["echo"],
                            "usage": {"inputTokens": 0, "outputTokens": 0, "totalTokens": 0},
                        }
                    },
                }
            )
        elif cmd == "messages":
            after = int(command.get("after") or 0)
            limit = int(command.get("limit") or 100)
            items = [m for m in messages if m["seq"] > after][:limit]
            out(
                {
                    "type": "ack",
                    "id": cid,
                    "ok": True,
                    "data": {"items": items, "next_after": seq, "message_count": len(messages)},
                }
            )
        elif cmd == "prompt":
            prompt = str(command.get("text") or "").strip()
            if not prompt:
                out(
                    {
                        "type": "ack",
                        "id": cid,
                        "ok": False,
                        "error": {"code": "harness_invalid_text", "message": "空文本"},
                    }
                )
                continue
            out(
                {
                    "type": "ack",
                    "id": cid,
                    "ok": True,
                    "data": {"accepted": True, "request_id": "fake-req"},
                }
            )
            seq += 1
            user = {"seq": seq, "role": "user", "text": prompt, "at": "2026-01-01T00:00:00Z"}
            messages.append(user)
            out({"type": "event", "event": {"type": "status", "status": "running", "at": user["at"]}})
            out({"type": "event", "event": {**user, "type": "message"}})
            out(
                {
                    "type": "event",
                    "event": {
                        "type": "assistant_delta",
                        "text": "fake:",
                        "turn": 1,
                        "step": 1,
                        "at": user["at"],
                    },
                }
            )
            seq += 1
            assistant = {
                "seq": seq,
                "role": "assistant",
                "text": f"fake: {prompt}",
                "at": "2026-01-01T00:00:01Z",
            }
            messages.append(assistant)
            out({"type": "event", "event": {**assistant, "type": "message"}})
            out(
                {
                    "type": "event",
                    "event": {
                        "type": "assistant_end",
                        "outcome": "committed",
                        "seq": seq,
                        "at": assistant["at"],
                    },
                }
            )
            out({"type": "event", "event": {"type": "status", "status": "idle", "at": assistant["at"]}})
        elif cmd == "interrupt":
            out({"type": "ack", "id": cid, "ok": True, "data": {"interrupted": False}})
        elif cmd == "approvals":
            out({"type": "ack", "id": cid, "ok": True, "data": {"items": []}})
        elif cmd == "tasks":
            out({"type": "ack", "id": cid, "ok": True, "data": {"tasks": [], "departments": []}})
        elif cmd == "task_cancel":
            out(
                {
                    "type": "ack",
                    "id": cid,
                    "ok": True,
                    "data": {"task_id": command.get("task_id"), "cancelled": True},
                }
            )
        elif cmd == "task_detail":
            out(
                {
                    "type": "ack",
                    "id": cid,
                    "ok": True,
                    "data": {"task": {"id": command.get("task_id"), "status": "done"}, "events": []},
                }
            )
        elif cmd == "shutdown":
            out({"type": "ack", "id": cid, "ok": True, "data": {"stopped": True}})
            break
        else:
            out(
                {
                    "type": "ack",
                    "id": cid,
                    "ok": False,
                    "error": {"code": "harness_unknown_command", "message": "unknown"},
                }
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
