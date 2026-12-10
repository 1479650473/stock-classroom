#!/usr/bin/env python
"""Q2-B 验收：worker 通过 MCP 调用领域工具，并把结果写进报告。

前置：Q2 端到端（quant_company_q2_e2e.py）已在同一实例上跑过（company/policy/source 已配置）。
用法：
  C:\\Python314\\python.exe scripts/quant_company_q2_mcp_e2e.py --port 3182 \
      --state-dir <state> --inbox-dir <inbox>

流程：追加一条 human-chat 事件（明确要求调用 mcp__sc__sc_protocol_info）→ 等新工单 →
轮询工单摘要/报告 → 断言包含协议版本（wb-proto-v0）或工具名证据。
退出码 0/1/2。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HEADER = {"x-orchestrator-request": "1", "content-type": "application/json"}
PROMPT = (
    "请调用工具 mcp__sc__sc_protocol_info，读取工作台协议版本（protocol_version），"
    "把工具返回的 protocol_version 原文和你的结论一起写进工单报告（orchestrator_report）。"
)


class ApiError(RuntimeError):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status


class Client:
    def __init__(self, host: str, port: int, timeout: float = 10.0) -> None:
        self.base = f"http://{host}:{port}/orchestrator/api"
        self.timeout = timeout

    def request(self, method: str, path: str, body: object | None = None) -> object:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, method=method)
        for key, value in HEADER.items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            raise ApiError(error.code, error.read().decode("utf-8", "replace")) from error

    def get(self, path: str) -> object:
        return self.request("GET", path)


def wait_until(poll, timeout: float, interval: float = 5.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = poll()
        if last:
            return last
        time.sleep(interval)
    return last


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3182)
    parser.add_argument("--timeout", type=float, default=420.0)
    parser.add_argument("--state-dir", default=r"D:\小光工作区\quant-company-dev\q2-accept\state")
    parser.add_argument("--inbox-dir", default=r"D:\小光工作区\quant-company-dev\q2-accept\inbox")
    args = parser.parse_args(argv)

    client = Client(args.host, args.port)
    try:
        state = client.get("/state")
    except (ApiError, OSError) as error:
        print(f"运行时不可达：{error}", file=sys.stderr)
        return 2
    if (state.get("setup") or {}).get("problem") is not None:
        print("setup 未通过，先修运行环境", file=sys.stderr)
        return 1

    baseline = int((client.get("/overview").get("flow") or {}).get("received") or 0)
    started = datetime.now(tz=timezone.utc).isoformat()

    inbox = Path(args.inbox_dir)
    inbox.mkdir(parents=True, exist_ok=True)
    unique = str(int(time.time() * 1000))
    event = {"seq": int(unique), "id": f"q2-mcp-{unique}", "at": datetime.now(tz=timezone.utc).isoformat(),
             "conversation": "pm-mcp-" + unique, "sender": "pm", "sender_name": "PM",
             "text": PROMPT, "addressed": True}
    with (inbox / "human-chat.jsonl").open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")
    print(f"已写入 MCP 验收请求（id={event['id']}，baseline received={baseline}）")

    def _ticket():
        items = client.get("/tickets?state=open&limit=50").get("items") or []
        fresh = [item for item in items if str(item.get("createdAt") or "") >= started]
        return fresh[0] if fresh else None

    ticket = wait_until(_ticket, args.timeout)
    if not ticket:
        print("FAIL: 未产生工单")
        return 1
    print(f"工单：{ticket['id'][:8]} {ticket['title']}")

    detail: dict = {}

    def _report():
        nonlocal detail
        detail = client.get(f"/tickets/{ticket['id']}")
        summary = str(detail.get("summary") or "")
        reports = detail.get("reports") or []
        text = summary + " " + " ".join(str(item.get("summary") or item.get("text") or "") for item in reports)
        return {"text": text, "state": detail.get("state")} if ("wb-proto-v0" in text or "protocol_version" in text or "mcp__sc__" in text) else None

    found = wait_until(_report, args.timeout)
    state_value = detail.get("state")
    if found:
        snippet = found["text"]
        index = max(snippet.find("wb-proto-v0"), snippet.find("protocol_version"), snippet.find("mcp__sc__"))
        start = max(0, index - 120)
        print(f"PASS: worker 报告包含 MCP 证据（ticket state={state_value}）")
        print(f"  片段：…{snippet[start:start + 360]}…")
        return 0

    print(f"FAIL: 未在工单摘要/报告中找到 MCP 工具证据（state={state_value}）")
    print(json.dumps(detail, ensure_ascii=False)[:1200])
    return 1


if __name__ == "__main__":
    sys.exit(main())
