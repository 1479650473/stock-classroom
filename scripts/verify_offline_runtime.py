#!/usr/bin/env python
"""离线可启动性检查（Q5 交付件）：便携运行时在没有系统 Node / 没有网络时能否起来。

检查项：

1. **运行时存在且版本匹配**：``build/agent-runtime`` 布局、``VERSION.json``、
   ``node.exe`` 可执行、``dsh/lib/bin.js`` 存在、包内版本与记录一致；
2. **``dsh --version``**：用便携 ``node.exe`` 执行 ``dsh/lib/bin.js --version``，
   输出与 ``VERSION.json`` 的 ``dsh_version`` 一致；
3. **``ensure_profile`` + ``--dump-config``**：全新临时 ``DSH_HOME`` 下调用
   :class:`RuntimeManager.ensure_profile`，校验 profile 生成，再执行
   ``dsh <profile> --dump-config``，退出码必须为 0；
4. **联网启发式**：以上子进程统一在 ``HTTP_PROXY/HTTPS_PROXY/ALL_PROXY`` 指向
   无效地址（``http://127.0.0.1:9``）、``NO_PROXY=''``、``NODE_USE_ENV_PROXY=1``
   且无 ``DEEPSEEK_API_KEY`` 的环境里跑；只要版本/配置转储仍通过，就说明启动路径
   不依赖联网。真实模型调用不在本检查范围（那必须联网）。

不真正长时间运行：不启动 Web 服务器、不跑 agent 任务。输出 JSON 报告到 stdout，
退出码 0（全部通过）/ 1（有失败）。进度信息写 stderr，保持 stdout 可解析。

用法::

    python scripts/verify_offline_runtime.py
    python scripts/verify_offline_runtime.py --root build/agent-runtime --out report.json
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import build_agent_runtime as build  # noqa: E402  （同目录脚本，先插 sys.path）

#: 指向必然连不上的本地端口：任何真的走代理的联网都会立刻失败。
PROXY_URL = "http://127.0.0.1:9"

#: 子进程输出里出现这些字样，说明它尝试过联网（只作为证据记录，不直接判失败）。
NETWORK_MARKERS: tuple[str, ...] = (
    "ENOTFOUND",
    "EAI_AGAIN",
    "ECONNREFUSED",
    "ETIMEDOUT",
    "fetch failed",
    "net::ERR",
    "proxy",
    "getaddrinfo",
)

#: 离线检查用的 profile 名（临时 DSH_HOME，用完即删）。
PROFILE_NAME = "offline-check"


def log(message: str) -> None:
    """进度写 stderr，stdout 只留 JSON 报告。"""
    print(message, file=sys.stderr, flush=True)


class Report:
    """收集检查项、告警与证据，最后序列化成 JSON。"""

    def __init__(self) -> None:
        self.checks: list[dict[str, Any]] = []
        self.warnings: list[str] = []

    def check(self, name: str, ok: bool, detail: str = "", **extra: Any) -> bool:
        entry: dict[str, Any] = {"name": name, "ok": bool(ok), "detail": detail}
        entry.update(extra)
        self.checks.append(entry)
        log(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")
        return bool(ok)

    def warn(self, message: str) -> None:
        self.warnings.append(message)
        log(f"[WARN] {message}")

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(entry["ok"] for entry in self.checks)


def offline_env(dsh_home: Path | None = None) -> dict[str, str]:
    """构造“断网”环境：无效代理 + 空 NO_PROXY + 无模型凭据。

    只写大写变量名：Windows 环境变量大小写不敏感，同一字典里放 ``NO_PROXY`` 与
    ``no_proxy`` 会生成重复项（CreateProcess 的行为未定义）。POSIX 才补小写变体。
    """
    env = {key: value for key, value in os.environ.items() if key != "DEEPSEEK_API_KEY"}
    names = ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"]
    if os.name != "nt":
        names += [name.lower() for name in names]
    for name in names:
        env[name] = PROXY_URL
    env["NO_PROXY"] = ""
    # Node 24 的 fetch/undici 需要显式开启才会读取代理环境变量；
    # 打开后任何联网都会先撞上没有监听的 127.0.0.1:9。
    env["NODE_USE_ENV_PROXY"] = "1"
    if dsh_home is not None:
        env["DSH_HOME"] = str(dsh_home)
    return env


def run(
    argv: list[str],
    *,
    env: dict[str, str],
    cwd: Path,
    timeout: float,
) -> dict[str, Any]:
    """执行子进程并返回 ``{exit, stdout, stderr, duration_s, cmd}``（不抛异常）。"""
    started = time.monotonic()
    try:
        done = subprocess.run(
            [str(part) for part in argv],
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "cmd": [str(part) for part in argv],
            "exit": None,
            "stdout": "",
            "stderr": f"{type(exc).__name__}: {exc}",
            "duration_s": round(time.monotonic() - started, 2),
        }
    return {
        "cmd": [str(part) for part in argv],
        "exit": int(done.returncode),
        "stdout": done.stdout or "",
        "stderr": done.stderr or "",
        "duration_s": round(time.monotonic() - started, 2),
    }


def _markers(result: dict[str, Any]) -> list[str]:
    text = (result.get("stdout") or "") + "\n" + (result.get("stderr") or "")
    lowered = text.lower()
    return [marker for marker in NETWORK_MARKERS if marker.lower() in lowered]


def _versions(root: Path) -> dict[str, Any]:
    try:
        return build.read_version(root)
    except build.BuildError:
        return {}


def _sha256_extra(root: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for relative in ("VERSION.json", "dsh/package.json"):
        path = root / relative
        if path.is_file():
            hashes[relative] = build.sha256_file(path)
    return hashes


def check_layout(report: Report, root: Path, timeout: float) -> dict[str, Any]:
    """1) 布局 + 版本匹配 + node.exe 可执行（复用打包脚本的校验函数）。"""
    log(f"== 1/3 校验便携运行时布局：{root}")
    layout = build.verify_runtime(root, run_boot=False, timeout=timeout)
    for check in layout["checks"]:
        name = check["name"] if check["name"] == "layout" else f"layout:{check['name']}"
        report.check(name, check["ok"], check["detail"])
    if layout["ok"]:
        versions = layout.get("versions") or {}
        report.check(
            "layout:versions",
            bool(versions.get("dsh_version")) and bool(versions.get("node_version")),
            f"dsh {versions.get('dsh_version', '?')} / node {versions.get('node_version', '?')}"
            f" / built_at {versions.get('built_at', '?')}",
        )
    return layout


def check_offline_version(
    report: Report,
    root: Path,
    expected_version: str | None,
    timeout: float,
) -> dict[str, Any]:
    """2) 无效代理下用便携 node.exe 执行 ``dsh --version``。"""
    log("== 2/3 便携运行时 --version（无效代理环境）")
    node = root / "node.exe"
    bin_js = root / "dsh" / "lib" / "bin.js"
    home = Path(tempfile.mkdtemp(prefix="dsh-offline-version-"))
    try:
        result = run(
            [str(node), str(bin_js), "--version"],
            env=offline_env(home),
            cwd=root,
            timeout=timeout,
        )
    finally:
        shutil.rmtree(home, ignore_errors=True)
    output = (result["stdout"] or result["stderr"] or "").strip()
    ok = (
        result["exit"] == 0
        and bool(output)
        and (not expected_version or expected_version in output)
    )
    report.check(
        "offline_version",
        ok,
        f"exit={result['exit']}；输出={output.splitlines()[:1]}；耗时 {result['duration_s']}s",
        cmd=result["cmd"],
        duration_s=result["duration_s"],
    )
    return result


def check_profile_and_dump(
    report: Report,
    root: Path,
    timeout: float,
) -> dict[str, Any]:
    """3) 全新临时 DSH_HOME：ensure_profile → profile 生成 → --dump-config 退出码 0。"""
    log("== 3/3 全新 DSH_HOME：ensure_profile + --dump-config（无效代理环境）")
    evidence: dict[str, Any] = {}
    workdir = Path(tempfile.mkdtemp(prefix="dsh-offline-home-"))
    home = workdir / "dsh_home"
    try:
        from backend.agent_runtime import RuntimeConfig, RuntimeManager  # 延迟导入

        proxy_env = {name: PROXY_URL for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")}
        proxy_env["NO_PROXY"] = ""
        proxy_env["NODE_USE_ENV_PROXY"] = "1"
        if os.name != "nt":
            proxy_env.update(
                {
                    "http_proxy": PROXY_URL,
                    "https_proxy": PROXY_URL,
                    "all_proxy": PROXY_URL,
                    "no_proxy": "",
                }
            )
        config = RuntimeConfig(
            dsh_home=home,
            state_dir=workdir / "state",
            log_dir=workdir / "state" / "logs",
            profile=PROFILE_NAME,
            host="127.0.0.1",
            port=3492,
            start_command=[str(root / "node.exe"), str(root / "dsh" / "lib" / "bin.js")],
            model_key_file=workdir / "no-credentials.yaml",
            # 显式指向不存在的 bundle：离线检查不跑 pnpm / 不联网装领域 bundle。
            bundle_link=workdir / "no-bundle",
            timeout=timeout,
            # ensure_profile 的 dsh 子进程从 config.env 拿到“断网”环境。
            env=proxy_env,
        )
        manager = RuntimeManager(config)
        try:
            created = manager.ensure_profile()
        except Exception as exc:  # noqa: BLE001 - 任何失败都要落到报告里
            report.check(
                "profile_created",
                False,
                f"{type(exc).__name__}: {exc}",
            )
            report.check("dump_config", False, "profile 生成失败，跳过")
            evidence["error"] = traceback.format_exc(limit=3)
            return evidence

        profile_dir = config.profile_dir
        patch = config.patch_file
        patch_text = patch.read_text(encoding="utf-8") if patch.is_file() else ""
        created_ok = (
            created
            and profile_dir.is_dir()
            and (profile_dir / "package.json").is_file()
            and patch.is_file()
            and f"port: {config.port}" in patch_text
        )
        report.check(
            "profile_created",
            created_ok,
            f"created={created}；profile={profile_dir}；patch={patch.stat().st_size if patch.is_file() else 0} 字节",
        )
        evidence.update(
            {
                "dsh_home": str(home),
                "profile_dir": str(profile_dir),
                "created": bool(created),
                "patch_file": str(patch),
                "patch_bytes": patch.stat().st_size if patch.is_file() else 0,
            }
        )

        dump = run(
            [
                str(root / "node.exe"),
                str(root / "dsh" / "lib" / "bin.js"),
                config.profile,
                "--dump-config",
            ],
            env=offline_env(home),
            cwd=home,
            timeout=timeout,
        )
        dump_ok = dump["exit"] == 0 and bool((dump["stdout"] or "").strip())
        report.check(
            "dump_config",
            dump_ok,
            f"exit={dump['exit']}；stdout {len(dump['stdout'])} 字节；耗时 {dump['duration_s']}s",
            cmd=dump["cmd"],
            duration_s=dump["duration_s"],
        )
        evidence["dump_config_exit"] = dump["exit"]
        evidence["dump_config_stdout_bytes"] = len(dump["stdout"])
        evidence["dump_config_stderr_head"] = (dump["stderr"] or "").strip().splitlines()[:5]
        if "webserver" in dump["stdout"]:
            evidence["dump_config_has_webserver"] = True
        evidence["_markers"] = _markers(dump)
        return evidence
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def build_report(root: Path, timeout: float) -> dict[str, Any]:
    report = Report()
    versions = _versions(root)
    started = time.monotonic()

    layout = check_layout(report, root, timeout)
    layout_ok = bool(layout.get("ok"))
    evidence: dict[str, Any] = {}
    version_result: dict[str, Any] = {}
    if layout_ok:
        version_result = check_offline_version(
            report, root, versions.get("dsh_version"), timeout
        )
        evidence = check_profile_and_dump(report, root, timeout)
    else:
        report.check("offline_version", False, "布局校验未通过，跳过")
        report.check("profile_created", False, "布局校验未通过，跳过")
        report.check("dump_config", False, "布局校验未通过，跳过")

    markers = sorted(
        {
            *_markers(version_result),
            *(evidence.get("_markers") or []),
        }
    )
    evidence.pop("_markers", None)

    # 联网启发式：只要在无效代理下版本/配置转储都通过，就认为启动路径不依赖联网。
    version_ok = next(
        (entry["ok"] for entry in report.checks if entry["name"] == "offline_version"),
        False,
    )
    dump_ok = next(
        (entry["ok"] for entry in report.checks if entry["name"] == "dump_config"),
        False,
    )
    isolation_ok = bool(version_ok and dump_ok)
    report.check(
        "network_isolation",
        isolation_ok,
        f"proxy={PROXY_URL} NO_PROXY='' NODE_USE_ENV_PROXY=1；"
        f"version={version_ok} dump_config={dump_ok}"
        + (f"；输出里出现联网痕迹：{', '.join(markers)}" if markers else "；未见联网痕迹"),
    )
    if markers:
        report.warn(
            "子进程输出里出现联网相关字样（可能只是告警）；按启发式仍判定离线可启动："
            + ", ".join(markers)
        )
    report.warn("真实模型调用必须联网，不在离线检查范围。")
    report.warn("领域 bundle（dsh-superagent 等）需另装，离线检查只覆盖 dsh 自身启动。")
    report.warn("便携运行时未做代码签名，仅登记 SHA256。")

    files, size_bytes = build.tree_stats(root) if root.is_dir() else (0, 0)
    hashes: dict[str, str] = dict(layout.get("sha256") or {})
    hashes.update(_sha256_extra(root))

    latency = round(time.monotonic() - started, 2)
    payload: dict[str, Any] = {
        "ok": report.ok,
        "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "runtime_root": str(root),
        "runtime": {
            "dsh_version": versions.get("dsh_version"),
            "node_version": versions.get("node_version"),
            "built_at": versions.get("built_at"),
            "source": versions.get("source"),
            "files": files,
            "size_bytes": size_bytes,
            "size_mb": round(size_bytes / (1024 * 1024), 1),
            "sha256": hashes,
        },
        "checks": report.checks,
        "network_probe": {
            "proxy": PROXY_URL,
            "no_proxy": "",
            "node_use_env_proxy": "1",
            "version_exit": version_result.get("exit"),
            "version_output": (version_result.get("stdout") or version_result.get("stderr") or "").strip()[:200],
            "version_duration_s": version_result.get("duration_s"),
            "dump_config_exit": evidence.get("dump_config_exit"),
            "suspicious_markers": markers,
        },
        "profile": evidence,
        "warnings": report.warnings,
        "elapsed_s": latency,
    }
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="离线可启动性检查（便携 dsh 运行时）"
    )
    parser.add_argument(
        "--root", default=str(build.DEFAULT_DEST), help="便携运行时目录"
    )
    parser.add_argument("--timeout", type=float, default=180.0, help="单步子进程超时（秒）")
    parser.add_argument("--out", default=None, help="同时把 JSON 报告写入该文件")
    args = parser.parse_args(argv)

    root = Path(args.root).expanduser()
    try:
        payload = build_report(root, args.timeout)
    except Exception as exc:  # noqa: BLE001 - 检查脚本自身失败也要输出 JSON
        payload = {
            "ok": False,
            "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "runtime_root": str(root),
            "checks": [
                {
                    "name": "verify_script",
                    "ok": False,
                    "detail": f"{type(exc).__name__}: {exc}",
                }
            ],
            "warnings": ["检查脚本异常终止"],
            "traceback": traceback.format_exc(limit=8),
        }

    text = json.dumps(payload, ensure_ascii=False, indent=2)
    print(text)
    if args.out:
        out = Path(args.out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
