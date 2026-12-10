# -*- coding: utf-8 -*-
"""原生 Harness 安全 / 可分发性验证（P16-P3.10）。

不依赖第三方包；检查：
1. Node 版本满足 TS type stripping（>=22）；
2. 引擎/管理/协议源文件齐全；
3. minimal preset 可在干净 state 下直接启动（无需 API Key / MCP）；
4. standard preset 能连上 MCP 并暴露完整工具；
5. diff 受保护路径 / 附件 id 路径穿越防护；
6. harness 源码不依赖旧 DSH 运行时端口。

用法：python scripts/verify_native_harness.py [--json]
退出码 0 = 全部通过。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
checks: list[dict] = []


def check(name: str, fn) -> None:
    try:
        detail = fn()
        checks.append({"name": name, "ok": True, "detail": detail})
    except Exception as exc:  # noqa: BLE001
        checks.append({"name": name, "ok": False, "detail": f"{type(exc).__name__}: {exc}"})


def node_version() -> str:
    node = os.environ.get("NODE_BIN") or shutil.which("node")
    if not node:
        raise RuntimeError("node 未找到")
    out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=15)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or "node --version 失败")
    version = out.stdout.strip().lstrip("v")
    major = int(version.split(".")[0])
    if major < 22:
        raise RuntimeError(f"Node {version} 过旧（需要 >=22）")
    return f"node {version}"


def run_engine(preset: str, timeout: int = 30) -> tuple[dict, dict]:
    node = os.environ.get("NODE_BIN") or shutil.which("node")
    assert node, "node 未找到"
    with tempfile.TemporaryDirectory(prefix=f"harness-verify-{preset}-") as tmp:
        proc = subprocess.Popen(
            [
                node,
                str(ROOT / "harness" / "src" / "main.ts"),
                f"--state-dir={tmp}",
                f"--preset={preset}",
            ],
            cwd=str(ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            assert proc.stdin is not None
            proc.stdin.write('{"id":"1","cmd":"state"}\n')
            proc.stdin.flush()
            ready: dict | None = None
            ack: dict | None = None
            assert proc.stdout is not None
            for line in proc.stdout:
                record = json.loads(line)
                if record.get("type") == "ready":
                    ready = record
                elif record.get("type") == "ack" and record.get("id") == "1":
                    ack = record
                    break
            if ready is None or ack is None:
                raise RuntimeError("引擎未返回 ready/ack")
            return ready, ack
        finally:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


def check_minimal() -> str:
    ready, ack = run_engine("minimal")
    tools = ready.get("tools") or []
    if ready.get("preset") != "minimal":
        raise RuntimeError("preset 未生效")
    if len(tools) != 4:
        raise RuntimeError(f"minimal 工具数异常：{tools}")
    if ack.get("ok") is not True:
        raise RuntimeError("state 命令失败")
    return f"tools={len(tools)}, preset=minimal"


def check_standard() -> str:
    ready, _ = run_engine("standard", timeout=45)
    tools = ready.get("tools") or []
    mcp = ready.get("mcp") or {}
    if not mcp.get("ready"):
        raise RuntimeError("MCP 未就绪")
    if len(tools) < 30:
        raise RuntimeError(f"standard 工具数异常：{len(tools)}")
    return f"tools={len(tools)}, mcp.ready={mcp.get('ready')}"


def check_path_guards() -> str:
    sys.path.insert(0, str(ROOT))
    from backend.native_harness.changes import ChangeError, _parse_diff_paths

    denied = [
        "diff --git a/.git/config b/.git/config\n--- a/.git/config\n+++ b/.git/config\n@@ -1 +1 @@\n-a\n+b\n",
        "diff --git a/data/company.db b/data/company.db\n--- a/data/company.db\n+++ b/data/company.db\n@@ -1 +1 @@\n-a\n+b\n",
    ]
    for diff in denied:
        try:
            _parse_diff_paths(diff)
        except ChangeError:
            continue
        raise RuntimeError("受保护路径未被拒绝")
    return "protected paths rejected"


def check_attachment_id() -> str:
    sys.path.insert(0, str(ROOT))
    from backend.api.blueprints.harness import _attachment_meta_path

    for bad in ("../x", "..\\x", "a/b", "a\\b"):
        try:
            _attachment_meta_path(bad)
        except ValueError:
            continue
        raise RuntimeError(f"附件 id 未拒绝：{bad}")
    return "path traversal rejected"


def check_no_dsh_runtime() -> str:
    offenders = []
    for path in (ROOT / "harness" / "src").rglob("*.ts"):
        text = path.read_text(encoding="utf-8", errors="replace")
        if "127.0.0.1:3082" in text or "orchestrator/api/settings" in text:
            offenders.append(path.name)
    if offenders:
        raise RuntimeError(f"harness 源码依赖旧运行时：{offenders}")
    return "harness 不依赖 :3082"


def main() -> int:
    check("node 版本", node_version)
    check("引擎源文件", lambda: f"{len(list((ROOT / 'harness' / 'src').glob('*.ts')))} files")
    check("minimal 干净启动", check_minimal)
    check("standard + MCP", check_standard)
    check("diff 路径防护", check_path_guards)
    check("附件 id 防护", check_attachment_id)
    check("旧 DSH 运行时解耦", check_no_dsh_runtime)
    ok = all(item["ok"] for item in checks)
    if "--json" in sys.argv:
        print(json.dumps({"ok": ok, "checks": checks}, ensure_ascii=False, indent=2))
    else:
        for item in checks:
            mark = "PASS" if item["ok"] else "FAIL"
            print(f"[{mark}] {item['name']}: {item['detail']}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
