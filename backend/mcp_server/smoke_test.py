# -*- coding: utf-8 -*-
"""手工冒烟：启动真实 stdio 服务端，发 initialize + tools/list + ping 后关闭。

    C:\\Python314\\python.exe -m backend.mcp_server.smoke_test

只用于人工检查 stdout 的 NDJSON；正式验收见
``backend.mcp_server.tests.test_mcp_server``。
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "smoke-test", "version": "0.1.0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "ping"},
    ]
    payload = b"".join(
        (json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8")
        for item in messages
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "backend.mcp_server"],
        cwd=str(REPO_ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        stdout, stderr = proc.communicate(payload, timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate()
        print("TIMEOUT", file=sys.stderr)

    for line in stdout.decode("utf-8", "replace").splitlines():
        print(json.dumps(json.loads(line), ensure_ascii=False, indent=2))
    print(f"exit_code={proc.returncode}", file=sys.stderr)
    if stderr.strip():
        print("--- stderr ---", file=sys.stderr)
        print(stderr.decode("utf-8", "replace"), file=sys.stderr)
    return 0 if proc.returncode == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
