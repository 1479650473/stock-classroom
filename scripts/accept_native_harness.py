# -*- coding: utf-8 -*-
"""原生 Harness 最终验收（P16-P3.11）。

运行：
- 原生引擎/变更/API 单测；
- 安全/可分发性验证脚本；
- 实时诊断接口（Flask 已启动时）；
- 服务端口与旧 DSH 运行时状态。
退出码 0 = 通过。
"""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
results: list[dict] = []


def record(name: str, ok: bool, detail: str) -> None:
    results.append({"name": name, "ok": ok, "detail": detail})


def run(cmd: list[str], timeout: int = 300) -> tuple[int, str]:
    done = subprocess.run(
        cmd,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return done.returncode, (done.stdout + done.stderr).strip()


def check_tests(name: str, target: str) -> None:
    code, out = run([PY, "-m", "unittest", target])
    tail = " | ".join(out.splitlines()[-3:]) if out else ""
    record(name, code == 0, tail[-260:])


def check_verify() -> None:
    code, out = run([PY, str(ROOT / "scripts" / "verify_native_harness.py")])
    record("安全/可分发性验证", code == 0, out.splitlines()[-1] if out else "")


def port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def check_live_diagnostics() -> None:
    if not port_open(5000):
        record("实时诊断", False, "Flask :5000 未启动")
        return
    request = urllib.request.Request(
        "http://127.0.0.1:5000/api/harness/diagnostics",
        headers={"X-Company-Channel": "desktop"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            data = json.loads(response.read().decode("utf-8"))["data"]
    except Exception as exc:  # noqa: BLE001
        record("实时诊断", False, f"{type(exc).__name__}: {exc}")
        return
    engine = data.get("engine") or {}
    ok = (
        data.get("runtime", {}).get("alive") is True
        and int(engine.get("tools") or 0) >= 30
        and data.get("legacy_dsh_runtime", {}).get("required_by_harness") is False
    )
    record(
        "实时诊断",
        ok,
        f"alive={data.get('runtime', {}).get('alive')} preset={engine.get('preset')} "
        f"tools={engine.get('tools')} legacy_required="
        f"{data.get('legacy_dsh_runtime', {}).get('required_by_harness')}",
    )


def check_ports() -> None:
    flask = port_open(5000)
    vite = port_open(5173)
    dsh = port_open(3082)
    record(
        "服务端口",
        flask and vite,
        f"flask={flask} vite={vite} legacy_dsh:{3082}={'up' if dsh else 'down'}（原生链不依赖）",
    )


def main() -> int:
    check_tests("引擎/变更/API 单测", "backend.native_harness.tests.test_manager")
    check_tests("变更服务单测", "backend.native_harness.tests.test_changes")
    check_tests("Harness API 单测", "backend.api.tests.test_harness_api")
    check_verify()
    check_ports()
    check_live_diagnostics()
    ok = all(item["ok"] for item in results)
    if "--json" in sys.argv:
        print(json.dumps({"ok": ok, "results": results}, ensure_ascii=False, indent=2))
    else:
        for item in results:
            print(f"[{'PASS' if item['ok'] else 'FAIL'}] {item['name']}: {item['detail']}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
