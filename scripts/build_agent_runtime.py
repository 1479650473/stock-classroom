#!/usr/bin/env python
"""组装可移植 agent 运行时（Q5 交付件）。

产出布局（默认 ``<repo>/build/agent-runtime/``）::

    build/agent-runtime/
      node.exe                 # 从本机 Node 复制（客户机不需要装 Node）
      dsh/
        lib/bin.js             # dsh 入口（相对解析依赖）
        node_modules/…         # 整包依赖树（含平台相关 .node/.exe，原样复制）
        package.json           # 版本来源
      VERSION.json             # {dsh_version, node_version, built_at, source}

原则：
- **只从本机已有安装复制**，不联网、不调用 npm/pnpm。
- 复制保留目录结构；``node_modules`` 整棵树照抄，平台二进制（``.node``/``.exe``）
  不做任何筛选或改名。
- 先写同盘临时目录 ``.<name>.tmp-<pid>``，完整复制 + 校验通过后才原子换名；
  任一步失败都删临时目录并保留旧运行时，目标是“失败不留半成品”。
- ``--verify-only`` 只校验：node.exe 可执行且版本匹配、``dsh/lib/bin.js`` 存在、
  ``VERSION.json`` 与包内实际版本一致；可选再跑一次 ``dsh --version`` 启动检查。

用法::

    python scripts/build_agent_runtime.py --force
    python scripts/build_agent_runtime.py --verify-only
    python scripts/build_agent_runtime.py --source <dsh 包目录> --node <node.exe>

退出码：0 成功；1 失败（错误写 stderr）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DEST = REPO_ROOT / "build" / "agent-runtime"

#: VERSION.json 的必需字段（顺序即写入顺序）。
VERSION_KEYS: tuple[str, ...] = ("dsh_version", "node_version", "built_at", "source")

#: 复制进度打印间隔（文件数）。
PROGRESS_EVERY = 5000

#: 真实 node.exe 至少这么大；太小说明拿到的是 shim/包装器，不能便携。
MIN_NODE_BYTES = 8 * 1024 * 1024

#: npm 全局安装位置（Windows 默认形态）。
_NPM_DSH_SUFFIX = Path("npm") / "node_modules" / "@deepseek-ai" / "dsh"


class BuildError(RuntimeError):
    """打包/校验失败。"""


def _log(message: str) -> None:
    print(message, flush=True)


def _warn(message: str) -> None:
    print(f"[WARN] {message}", file=sys.stderr, flush=True)


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    """文件的 SHA256（无代码签名，交付时只登记哈希）。"""
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_dsh_source(path: Path) -> Path | None:
    """把候选路径归一到含 ``lib/bin.js`` 的 dsh 包目录；不匹配返回 ``None``。

    接受：dsh 包目录、``<pkg>/lib/bin.js`` 文件、便携运行时根目录
    （``<root>/dsh/lib/bin.js``）与 npm 全局树（``node_modules/@deepseek-ai/dsh``）。
    """
    candidate = Path(path).expanduser()
    if candidate.is_file() and candidate.name == "bin.js":
        package = candidate.parents[1]  # <pkg>/lib/bin.js
        return package if (package / "lib" / "bin.js").is_file() else None
    if not candidate.is_dir():
        return None
    for base in (candidate, candidate / "dsh", candidate / _NPM_DSH_SUFFIX):
        if (base / "lib" / "bin.js").is_file():
            return base
    return None


def detect_dsh_source(override: str | Path | None = None) -> Path:
    """定位本机 dsh 安装：``--source`` → ``SC_AGENT_RUNTIME_DSH_BIN`` → npm 全局。

    显式 ``--source`` 不合法时**直接报错**，不静默回退到别的安装（避免“以为换成了
    客户给的包、实际还是本机旧包”）。
    """
    if override is not None:
        normalized = normalize_dsh_source(Path(override))
        if normalized is None:
            raise BuildError(
                f"--source 不是 dsh 包目录（需要 lib/bin.js）：{override}"
            )
        return normalized.resolve()

    candidates: list[Path] = []
    env_bin = os.environ.get("SC_AGENT_RUNTIME_DSH_BIN", "").strip()
    if env_bin:
        candidates.append(Path(env_bin))
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / _NPM_DSH_SUFFIX)
    for candidate in candidates:
        normalized = normalize_dsh_source(candidate)
        if normalized is not None:
            return normalized.resolve()
    tried = "、".join(str(item) for item in candidates) or "（无候选）"
    raise BuildError(
        "找不到本机 dsh 安装（需要含 lib/bin.js 的包目录）："
        f"已尝试 {tried}；请用 --source 指定"
    )


def detect_node(override: str | Path | None = None) -> Path:
    """定位本机 node.exe：``--node`` → PATH → ``%ProgramFiles%\\nodejs``。

    不调用 ``Path.resolve()``：nvm-windows 的 ``nodejs`` 目录是符号链接，
    resolve 会跟到链接目标（本机 nvm 目标的目录名是乱码），保留原路径更好读、
    也更能反映“当前 Node”的真实来源。
    """
    candidates: list[Path] = []
    if override is not None:
        candidates.append(Path(override))
    which = shutil.which("node")
    if which:
        candidates.append(Path(which))
    program_files = os.environ.get("ProgramFiles")
    if program_files:
        candidates.append(Path(program_files) / "nodejs" / "node.exe")
    for candidate in candidates:
        if candidate.is_file():
            return Path(os.path.abspath(str(candidate)))
    raise BuildError("找不到 node.exe：请用 --node 指定，或把 node 放进 PATH")


def node_version(node: Path, timeout: float = 60.0) -> str:
    """执行 ``node --version`` 并返回 ``vX.Y.Z``。"""
    try:
        done = subprocess.run(
            [str(node), "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BuildError(
            f"无法执行 node --version：{node}（{type(exc).__name__}: {exc}）"
        ) from exc
    output = (done.stdout or done.stderr or "").strip()
    if done.returncode != 0 or not output.startswith("v"):
        raise BuildError(
            f"node --version 失败（exit {done.returncode}）：{node} → {output[:200]!r}"
        )
    return output.splitlines()[0].strip()


def dsh_package_version(package: Path) -> str:
    """读取 dsh ``package.json`` 的版本号。"""
    manifest = Path(package) / "package.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BuildError(f"无法读取 dsh package.json：{manifest}（{exc}）") from exc
    version = data.get("version") if isinstance(data, dict) else None
    if not isinstance(version, str) or not version.strip():
        raise BuildError(f"dsh package.json 里没有 version：{manifest}")
    return version.strip()


def read_version(dest: Path) -> dict[str, Any]:
    """读取并校验 ``VERSION.json``；结构不对抛 :class:`BuildError`。"""
    path = Path(dest) / "VERSION.json"
    if not path.is_file():
        raise BuildError(f"缺少 VERSION.json：{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BuildError(f"VERSION.json 不是合法 JSON：{path}（{exc}）") from exc
    if not isinstance(data, dict):
        raise BuildError(f"VERSION.json 顶层必须是对象：{path}")
    missing = [key for key in VERSION_KEYS if not isinstance(data.get(key), str) or not data[key].strip()]
    if missing:
        raise BuildError(f"VERSION.json 缺少字段或类型不对：{', '.join(missing)}（{path}）")
    try:
        datetime.fromisoformat(data["built_at"])
    except ValueError as exc:
        raise BuildError(f"VERSION.json 的 built_at 不是 ISO 时间：{data['built_at']!r}") from exc
    return data


def _tree_stats(root: Path) -> tuple[int, int]:
    """返回 (文件数, 总字节数)；用于核对复制是否完整。"""
    files = 0
    total = 0
    for base, _dirs, names in os.walk(root):
        for name in names:
            files += 1
            try:
                total += (Path(base) / name).stat().st_size
            except OSError:
                pass
    return files, total


#: 对外别名（``verify_offline_runtime.py`` 复用同一套统计口径）。
tree_stats = _tree_stats


def _copy_tree(source: Path, target: Path) -> int:
    """整树复制（保留目录结构与文件元数据），返回复制文件数。"""
    target.mkdir(parents=True, exist_ok=True)
    copied = 0

    def _copy(src: str, dst: str, *, follow_symlinks: bool = True) -> str:
        nonlocal copied
        result = shutil.copy2(src, dst, follow_symlinks=follow_symlinks)
        copied += 1
        if copied % PROGRESS_EVERY == 0:
            _log(f"  … 已复制 {copied} 个文件")
        return result

    shutil.copytree(source, target, copy_function=_copy, dirs_exist_ok=True)
    return copied


def _clean_stale_temps(dest: Path) -> None:
    """清理上次崩溃留下的 ``.<name>.tmp-*`` / ``.<name>.old-*``（同盘同目录）。"""
    for pattern in (f".{dest.name}.tmp-*", f".{dest.name}.old-*"):
        for leftover in dest.parent.glob(pattern):
            _warn(f"清理上次构建残留：{leftover}")
            shutil.rmtree(leftover, ignore_errors=True)


def _swap_into_place(temp: Path, dest: Path, trash: Path) -> None:
    """把 ``temp`` 换名成 ``dest``；已有旧目录先挪到 ``trash``，失败再放回。"""
    moved_old = False
    if dest.exists():
        os.replace(dest, trash)  # 同盘 rename，旧运行时先留一手
        moved_old = True
    try:
        os.replace(temp, dest)
    except OSError as exc:
        if moved_old:
            os.replace(trash, dest)
        raise BuildError(f"无法把临时目录换名为 {dest}：{exc}") from exc
    if moved_old:
        if trash.is_dir():
            shutil.rmtree(trash, ignore_errors=True)
        else:
            trash.unlink(missing_ok=True)


def verify_runtime(
    dest: Path,
    *,
    run_boot: bool = True,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """校验便携运行时；返回 ``{ok, root, versions, checks, sha256}``（不抛异常）。"""
    dest = Path(dest).expanduser()
    checks: list[dict[str, Any]] = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    report: dict[str, Any] = {
        "ok": False,
        "root": str(dest),
        "versions": {},
        "checks": checks,
        "sha256": {},
    }

    if not dest.is_dir():
        record("layout", False, f"目录不存在：{dest}")
        return report
    record("layout", True, str(dest))

    version: dict[str, Any] | None = None
    try:
        version = read_version(dest)
    except BuildError as exc:
        record("version_json", False, str(exc))
    else:
        record("version_json", True, json.dumps(version, ensure_ascii=False))
        report["versions"] = {
            "dsh_version": version["dsh_version"],
            "node_version": version["node_version"],
            "built_at": version["built_at"],
            "source": version["source"],
        }

    node = dest / "node.exe"
    node_ok = False
    if not node.is_file():
        record("node_exe", False, f"缺少 {node}")
    elif node.stat().st_size < MIN_NODE_BYTES:
        record(
            "node_exe",
            False,
            f"文件过小（{node.stat().st_size} 字节），疑似包装器而非真实 node.exe",
        )
    else:
        try:
            actual = node_version(node, timeout=timeout)
        except BuildError as exc:
            record("node_exe", False, str(exc))
        else:
            node_ok = True
            detail = f"{actual}（{node.stat().st_size / (1024 * 1024):.1f} MB）"
            if version is not None and actual != version["node_version"]:
                node_ok = False
                detail = f"实际 {actual} 与 VERSION.json 的 {version['node_version']} 不一致"
            record("node_exe", node_ok, detail)
            report["sha256"]["node.exe"] = sha256_file(node)

    bin_js = dest / "dsh" / "lib" / "bin.js"
    if not bin_js.is_file() or bin_js.stat().st_size <= 0:
        record("dsh_bin_js", False, f"缺少 {bin_js}")
    else:
        record("dsh_bin_js", True, f"{bin_js.stat().st_size} 字节")
        report["sha256"]["dsh/lib/bin.js"] = sha256_file(bin_js)

    package_ok = False
    try:
        package_version = dsh_package_version(dest / "dsh")
    except BuildError as exc:
        record("dsh_package_version", False, str(exc))
    else:
        if version is None:
            record("dsh_package_version", False, f"包版本 {package_version}，但 VERSION.json 不可用")
        elif package_version != version["dsh_version"]:
            record(
                "dsh_package_version",
                False,
                f"包内版本 {package_version} 与 VERSION.json 的 {version['dsh_version']} 不一致",
            )
        else:
            package_ok = True
            record("dsh_package_version", True, package_version)

    if run_boot and node_ok and bin_js.is_file() and package_ok:
        home = Path(tempfile.mkdtemp(prefix="dsh-verify-home-"))
        try:
            env = dict(os.environ)
            env.pop("DEEPSEEK_API_KEY", None)
            env["DSH_HOME"] = str(home)
            try:
                done = subprocess.run(
                    [str(node), str(bin_js), "--version"],
                    cwd=str(dest),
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
                record("boot_version", False, f"{type(exc).__name__}: {exc}")
            else:
                output = (done.stdout or done.stderr or "").strip()
                expected = version["dsh_version"] if version else None
                ok = done.returncode == 0 and bool(output) and (
                    expected is None or expected in output
                )
                detail = f"exit {done.returncode}；输出 {output.splitlines()[:1]}"
                record("boot_version", ok, detail)
        finally:
            shutil.rmtree(home, ignore_errors=True)
    elif run_boot:
        record("boot_version", False, "前置检查未通过，跳过启动检查")

    report["ok"] = all(check["ok"] for check in checks)
    return report


def build(
    dest: Path,
    source: Path,
    node: Path,
    *,
    force: bool = False,
    run_boot: bool = True,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """组装便携运行时并原子替换 ``dest``；返回摘要（失败抛 :class:`BuildError`）。"""
    dest = Path(dest).expanduser().resolve()
    source = Path(source).expanduser().resolve()
    node = Path(os.path.abspath(str(Path(node).expanduser())))
    started = time.monotonic()

    if dest.exists() and not force:
        raise BuildError(f"目标已存在：{dest}（用 --force 覆盖）")
    if not (source / "lib" / "bin.js").is_file():
        raise BuildError(f"来源不是 dsh 包目录（缺 lib/bin.js）：{source}")
    if not node.is_file():
        raise BuildError(f"node.exe 不存在：{node}")
    with node.open("rb") as stream:
        magic = stream.read(2)
    if node.stat().st_size < MIN_NODE_BYTES or magic != b"MZ":
        raise BuildError(
            f"{node} 不像真实 node.exe（{node.stat().st_size} 字节）；请用 --node 指定"
        )

    dsh_version = dsh_package_version(source)
    node_ver = node_version(node, timeout=timeout)

    dest.parent.mkdir(parents=True, exist_ok=True)
    _clean_stale_temps(dest)
    temp = dest.parent / f".{dest.name}.tmp-{os.getpid()}"
    trash = dest.parent / f".{dest.name}.old-{os.getpid()}-{int(time.time())}"
    shutil.rmtree(temp, ignore_errors=True)

    _log(f"来源 dsh：{source}（{dsh_version}）")
    _log(f"来源 node：{node}（{node_ver}）")
    _log(f"目标目录：{dest}")
    try:
        temp.mkdir()
        _log("1/4 复制 node.exe …")
        shutil.copy2(node, temp / "node.exe")

        source_files, source_bytes = _tree_stats(source)
        _log(f"2/4 复制 dsh 整包（{source_files} 个文件，{source_bytes / (1024 * 1024):.1f} MB）…")
        copied = _copy_tree(source, temp / "dsh")
        if copied != source_files:
            raise BuildError(f"复制文件数不一致：源 {source_files}，目标 {copied}")
        dest_files, dest_bytes = _tree_stats(temp / "dsh")
        if dest_files != source_files or dest_bytes != source_bytes:
            raise BuildError(
                "复制完整性校验失败："
                f"源 {source_files} 文件/{source_bytes} 字节，"
                f"目标 {dest_files} 文件/{dest_bytes} 字节"
            )

        version = {
            "dsh_version": dsh_version,
            "node_version": node_ver,
            "built_at": _now(),
            "source": str(source),
        }
        (temp / "VERSION.json").write_text(
            json.dumps(version, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        _log("3/4 校验临时运行时 …")
        report = verify_runtime(temp, run_boot=run_boot, timeout=timeout)
        if not report["ok"]:
            failed = [f"{c['name']}: {c['detail']}" for c in report["checks"] if not c["ok"]]
            raise BuildError("临时运行时校验失败：" + "；".join(failed))

        _log("4/4 原子替换目标目录 …")
        _swap_into_place(temp, dest, trash)
    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        raise

    files, size_bytes = _tree_stats(dest)
    elapsed = time.monotonic() - started
    version = read_version(dest)
    # 校验是在临时目录做的，报告里把 layout 的路径换成最终目录。
    checks = [
        {**check, "detail": str(dest) if check["name"] == "layout" else check["detail"]}
        for check in report["checks"]
    ]
    summary: dict[str, Any] = {
        "ok": True,
        "dest": str(dest),
        "source": str(source),
        "node": str(node),
        "versions": version,
        "files": files,
        "size_bytes": size_bytes,
        "size_mb": round(size_bytes / (1024 * 1024), 1),
        "elapsed_s": round(elapsed, 1),
        "sha256": {
            "node.exe": sha256_file(dest / "node.exe"),
            "dsh/lib/bin.js": sha256_file(dest / "dsh" / "lib" / "bin.js"),
            "VERSION.json": sha256_file(dest / "VERSION.json"),
        },
        "checks": checks,
    }
    return summary


def _print_report(report: dict[str, Any]) -> None:
    """人读输出：逐项 PASS/FAIL + 体积/哈希。"""
    print(f"便携运行时：{report.get('root', report.get('dest', ''))}")
    for check in report.get("checks", []):
        mark = "PASS" if check["ok"] else "FAIL"
        print(f"  [{mark}] {check['name']}: {check['detail']}")
    versions = report.get("versions") or {}
    if versions:
        print(
            "版本：dsh {dsh} / node {node} / built_at {built}".format(
                dsh=versions.get("dsh_version", "?"),
                node=versions.get("node_version", "?"),
                built=versions.get("built_at", "?"),
            )
        )
    if "size_mb" in report:
        print(f"体积：{report['size_mb']} MB（{report['files']} 个文件）")
        print(f"耗时：{report['elapsed_s']} 秒")
    for name, digest in (report.get("sha256") or {}).items():
        print(f"  sha256 {name}: {digest}")
    print("结论：" + ("OK" if report.get("ok") else "FAILED"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="组装/校验可移植 dsh agent 运行时（build/agent-runtime）"
    )
    parser.add_argument("--dest", default=str(DEFAULT_DEST), help="目标目录")
    parser.add_argument("--source", default=None, help="dsh 包目录（含 lib/bin.js）")
    parser.add_argument("--node", default=None, help="node.exe 路径")
    parser.add_argument("--force", action="store_true", help="覆盖已存在的目标目录")
    parser.add_argument("--verify-only", action="store_true", help="只校验，不复制")
    parser.add_argument("--skip-boot-check", action="store_true", help="跳过 dsh --version 启动检查")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出摘要")
    parser.add_argument("--timeout", type=float, default=180.0, help="单步子进程超时（秒）")
    args = parser.parse_args(argv)

    dest = Path(args.dest).expanduser()
    if args.verify_only:
        report = verify_runtime(
            dest, run_boot=not args.skip_boot_check, timeout=args.timeout
        )
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            _print_report(report)
        return 0 if report["ok"] else 1

    try:
        source = detect_dsh_source(args.source)
        node = detect_node(args.node)
        summary = build(
            dest,
            source,
            node,
            force=args.force,
            run_boot=not args.skip_boot_check,
            timeout=args.timeout,
        )
    except BuildError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        _print_report(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
