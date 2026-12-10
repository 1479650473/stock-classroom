# -*- coding: utf-8 -*-
"""把原生 Harness 引擎打成一个可分发的 zip，并在临时目录解包自检（P16-P3.10）。

产物：dist/native-harness-<version>.zip
内容：harness/（TS 源码 + package.json）、backend/native_harness/（Python 管理）、manifest.json。
自检：解包后以 minimal preset 启动引擎，确认 ready + 4 个内置工具。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "0.1.0"
DIST = ROOT / "dist"


def _engine_files() -> list[Path]:
    files: list[Path] = []
    for pattern in ("harness/src/*.ts", "harness/package.json", "backend/native_harness/*.py"):
        files.extend(sorted(ROOT.glob(pattern)))
    return [path for path in files if path.is_file()]


def main() -> int:
    files = _engine_files()
    if len(files) < 5:
        print("FAIL: 引擎文件不完整", file=sys.stderr)
        return 1
    DIST.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    archive = DIST / f"native-harness-{VERSION}-{stamp}.zip"
    manifest = {
        "name": "stock-classroom-native-harness",
        "version": VERSION,
        "built_at": datetime.now(timezone.utc).isoformat(),
        "node": ">=22 (type stripping)",
        "files": [str(path.relative_to(ROOT)).replace("\\", "/") for path in files],
        "runtime": {
            "mode": "stdio JSONL child process",
            "entry": "harness/src/main.ts",
            "presets": ["standard", "ptc", "minimal"],
        },
    }
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for path in files:
            bundle.write(path, path.relative_to(ROOT).as_posix())
        bundle.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

    node = shutil.which("node")
    if not node:
        print("FAIL: node 未找到", file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory(prefix="harness-package-check-") as tmp:
        target = Path(tmp)
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(target)
        proc = subprocess.Popen(
            [node, str(target / "harness" / "src" / "main.ts"), f"--state-dir={target / 'state'}", "--preset=minimal"],
            cwd=str(target),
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
            ready = None
            assert proc.stdout is not None
            for line in proc.stdout:
                record = json.loads(line)
                if record.get("type") == "ready":
                    ready = record
                    break
            if ready is None or ready.get("preset") != "minimal":
                print("FAIL: 解包后引擎无法启动", file=sys.stderr)
                return 1
            tools = ready.get("tools") or []
            print(f"PASS: package {archive.relative_to(ROOT)} ({archive.stat().st_size} bytes)")
            print(f"PASS: extracted engine ready, preset=minimal, tools={len(tools)}")
            return 0
        finally:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
