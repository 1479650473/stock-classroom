#!/usr/bin/env python3
"""暂存 Tauri **安装版**内置资源：agent-runtime/ 与 dsh-superagent/（Windows / 标准库）。

## 为什么需要这一层

`web/src-tauri/tauri.conf.json` 的 `bundle.resources` 是**固定**的（stock-api.exe +
settings.example.json）；安装版要内置 789MB 运行时，不能直接改这个文件——否则
`cargo tauri dev` / 普通 `cargo tauri build` 每次都会去接触 900MB 资源。

所以走 `cargo tauri build --config <临时 JSON>` 的合并路径：
① 本脚本把两个目录**暂存**到 `web/src-tauri/resources/`；
② `scripts/build_release.py` 生成一份只含 `bundle.resources` 增量的 JSON，用 `--config`
   合并进 tauri.conf.json（原文件不动）；
③ 资源遍历的基准目录是 `web/src-tauri`（Tauri CLI 打包前 `set_current_dir(tauri_dir)`，
   与 tauri.conf.json 里既有的 `../../package/dist/...` 同一基准），所以键写 `resources/agent-runtime`。

安装后布局（与 `web/src-tauri/src/lib.rs::spawn_backend` 的探测顺序一致）：

    <安装目录>\\
      StockClassroom.exe
      stock-api.exe
      backend\\configs\\settings.example.json
      agent-runtime\\      node.exe + dsh/lib/bin.js + ...   → SC_AGENT_RUNTIME_PORTABLE_DIR
      dsh-superagent\\     package.json + lib + skills + ... → SC_AGENT_RUNTIME_BUNDLE

## 常用命令

    python scripts/stage_tauri_resources.py --dry-run
    python scripts/stage_tauri_resources.py --version 5.4.0
    python scripts/stage_tauri_resources.py --no-agent-runtime     # 只暂存插件（约 5-30s，快速验证）
    python scripts/stage_tauri_resources.py --symlinks materialize # 安装器请用这个，原因见下

## 符号链接（重要）

`dsh-superagent/node_modules` 是 pnpm 布局：800 个**目录符号链接**指向 `.pnpm/<pkg>@<ver>`。
两种暂存模式：

* `preserve`（默认，与 `release/` 便携目录一致）——原样重建目录符号链接。Node 侧
  `statSync` 正常，但 **Tauri 打安装包时的资源遍历会丢掉它们**：`tauri-utils`
  `ResourcePathsIter::next_current_iter` 对每个条目做 `Path::is_dir()`（**跟随**符号链接）
  → 目录链接被当成"目录"直接跳过，不会写进 NSIS。结果：安装出来的插件缺
  `node_modules/<pkg>`，dsh 加载插件时报 `Cannot find module`。
* `materialize` —— 把链接展开成真实目录（文件优先硬链接，不额外占盘；同盘 0 增量）。
  **安装器路径必须用这个**，否则插件装完就坏。

`scripts/build_release.py` 的 `--stage-symlinks` 默认就是 `materialize`；本脚本默认
`preserve` 是为了让暂存结果与便携目录逐字节同构、便于核对链接类型。

退出码：0 成功 / 1 失败 / 2 参数错误。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import sys
import time
from datetime import datetime
from pathlib import Path

# 同目录脚本互相复用：把 scripts/ 放进 sys.path 再导入 build_release
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import build_release as br  # noqa: E402  （复用 _link_or_copy2 / force_rmtree / human_size ...）

log = br.log  # 与 build_release 输出风格一致

STAGE_DEST_DEFAULT = br.TAURI_DIR / "resources"
MANIFEST_NAME = ".stage-manifest.json"
MANIFEST_VERSION = 1
RUNTIME_NAME = "agent-runtime"
BUNDLE_NAME = "dsh-superagent"
SYMLINK_MODES = ("preserve", "materialize")
#: 超过这个长度的路径在 Windows 上可能踩 MAX_PATH（未开长路径时 260 就炸）
LONG_PATH_WARN = 240


class StageError(br.ReleaseError):
    """暂存失败；build_release 的 `except ReleaseError` 也会接住。"""


# ── 统计 ──────────────────────────────────────────────────────────────
def inspect_tree(root: Path, ignore=None) -> dict:
    """一次遍历拿到：文件数/字节数/符号链接分类/最长绝对路径。

    - **不跟随**目录符号链接（`os.walk(followlinks=False)`），所以"源"和"preserve 暂存结果"
      的统计口径一致（都只数真实文件 + 独立数链接）；
    - `ignore` 与复制时的 `shutil.ignore_patterns` 同一套规则，用于让 dry-run 的估算与
      真实暂存后的文件数/字节数对得上（dsh-superagent 会排掉 src/tests/docs 等）；
    - `max_path_len` 用于提前预警 Windows MAX_PATH（`.pnpm` 深层路径最容易踩）。
    """
    root = Path(root)
    info = {
        "files": 0,
        "bytes": 0,
        "dir_links": 0,
        "file_links": 0,
        "max_path_len": len(str(root)),
        "links": [],
    }
    if not root.is_dir():
        return info
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        if ignore is not None:
            dirnames[:] = [
                name for name in dirnames if not ignore(os.path.join(dirpath, name), [name])
            ]
            filenames = [
                name for name in filenames if not ignore(os.path.join(dirpath, name), [name])
            ]
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            try:
                entry_stat = os.lstat(path)
            except OSError:
                continue
            if stat.S_ISLNK(entry_stat.st_mode):
                try:
                    is_dir = path.is_dir()  # 跟随：区分目录链接 / 文件链接
                except OSError:
                    is_dir = False
                info["dir_links" if is_dir else "file_links"] += 1
                if len(info["links"]) < 5:
                    try:
                        info["links"].append(
                            {
                                "path": str(path.relative_to(root)),
                                "target": os.readlink(path),
                                "dir": is_dir,
                            }
                        )
                    except OSError:
                        pass
            elif stat.S_ISREG(entry_stat.st_mode):
                info["files"] += 1
                info["bytes"] += entry_stat.st_size
            if len(str(path)) > info["max_path_len"]:
                info["max_path_len"] = len(str(path))
    return info


def _summarize(info: dict) -> str:
    links = info["dir_links"] + info["file_links"]
    text = f"{br.human_size(info['bytes'])} / {info['files']:,} 文件"
    if links:
        text += f"，链接 {links}（目录 {info['dir_links']} / 文件 {info['file_links']}）"
    return text


# ── 复制：materialize（展开目录符号链接）─────────────────────────────
def _copy_tree_materialize(
    src: Path,
    dst: Path,
    ignore=None,
    *,
    stack: tuple[str, ...] = (),
    skipped: list[str] | None = None,
) -> None:
    """复制目录树，把**目录符号链接展开成真实目录**（文件优先硬链接）。

    pnpm 的 `node_modules/<pkg>` 与 `.pnpm/**/node_modules/<dep>` 全是目录链接；
    Tauri 打 NSIS 时资源遍历会跳过它们（见模块 docstring），所以安装器路径得先展开。
    文件用 `os.link` 复制：不额外占盘，改一侧会影响另一侧（与便携目录的硬链接行为一致）。
    """
    dst.mkdir(parents=True, exist_ok=True)
    real = os.path.realpath(src)
    if real in stack:  # 防御 pnpm peer 依赖形成的环
        if skipped is not None:
            skipped.append(str(src))
        return
    stack = stack + (real,)
    for entry in os.scandir(src):
        name = entry.name
        if ignore is not None and ignore(entry.path, [name]):
            continue
        target = dst / name
        entry_path = Path(entry.path)
        if entry.is_dir():  # 跟随符号链接：目录链接也走这里
            _copy_tree_materialize(entry_path, target, ignore, stack=stack, skipped=skipped)
        else:
            source = entry_path.resolve()  # 文件链接指到真实文件
            try:
                os.link(source, target)
            except OSError:
                shutil.copy2(source, target)


# ── manifest（幂等依据）──────────────────────────────────────────────
def _manifest_path(dest: Path) -> Path:
    return Path(dest) / MANIFEST_NAME


def load_manifest(dest: Path) -> dict:
    try:
        data = json.loads(_manifest_path(dest).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": MANIFEST_VERSION, "items": {}}
    if not isinstance(data, dict) or not isinstance(data.get("items"), dict):
        return {"version": MANIFEST_VERSION, "items": {}}
    data.setdefault("version", MANIFEST_VERSION)
    return data


def write_manifest(dest: Path, manifest: dict) -> None:
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    manifest["version"] = MANIFEST_VERSION
    _manifest_path(dest).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _is_current(
    item: dict, *, name: str, mode: str, source: Path, src: dict, dest: Path, dest_stats: dict
) -> bool:
    """目标存在且「来源 + 模式 + 两侧文件数/字节数」全部对得上才算可跳过。"""
    if not dest.is_dir():
        return False
    return (
        item.get("mode") == mode
        and item.get("source") == str(source)
        and item.get("source_files") == src["files"]
        and item.get("source_bytes") == src["bytes"]
        and item.get("dest_files") == dest_stats["files"]
        and item.get("dest_bytes") == dest_stats["bytes"]
    )


# ── 单个目录的暂存 ───────────────────────────────────────────────────
def _stage_item(
    *,
    name: str,
    mode: str,
    source: Path,
    dest: Path,
    copy_fn,
    verify_fn=None,
    source_ignore=None,
    dry_run: bool,
    force: bool,
    manifest: dict,
) -> dict:
    source = Path(source)
    dest = Path(dest)
    started = time.time()
    src = inspect_tree(source, source_ignore)
    dest_stats = inspect_tree(dest)
    item = manifest["items"].get(name) or {}

    if not force and _is_current(
        item, name=name, mode=mode, source=source, src=src, dest=dest, dest_stats=dest_stats
    ):
        status = "skip"
        log(f"    = {name}/ 未变化，跳过（{_summarize(dest_stats)}）")
        return {
            "name": name,
            "mode": mode,
            "status": status,
            "source": str(source),
            "source_files": src["files"],
            "source_bytes": src["bytes"],
            "files": dest_stats["files"],
            "bytes": dest_stats["bytes"],
            "dir_links": dest_stats["dir_links"],
            "file_links": dest_stats["file_links"],
            "max_path_len": dest_stats["max_path_len"],
            "seconds": 0.0,
        }

    if dry_run:
        log(f"    + 将重建 {name}/ ← {br.rel(source)}（{_summarize(src)}，mode={mode}）")
        if mode == "materialize" and src["dir_links"]:
            log(
                f"      注：materialize 会把 {src['dir_links']} 个目录链接展开成真实目录，"
                "暂存后的文件数/体积远大于上面这个源统计（实测约 5.4 倍文件数，见 P5_PACKAGING.md）"
            )
        return {
            "name": name,
            "mode": mode,
            "status": "would-rebuild",
            "source": str(source),
            "source_files": src["files"],
            "source_bytes": src["bytes"],
            "files": src["files"],
            "bytes": src["bytes"],
            "dir_links": src["dir_links"],
            "file_links": src["file_links"],
            "max_path_len": src["max_path_len"],
            "seconds": 0.0,
        }

    if dest.exists():
        log(f"    ~ 清理旧暂存 {br.rel(dest)}")
        br.force_rmtree(dest)
    log(f"    + 暂存 {name}/ ← {br.rel(source)}（{_summarize(src)}，mode={mode}）")
    copy_fn()
    dest_stats = inspect_tree(dest)
    if verify_fn is not None:
        verify_fn(dest_stats, dest)
    elapsed = time.time() - started
    log(f"      {name}/ 完成：{_summarize(dest_stats)}，{elapsed:.1f}s")
    manifest["items"][name] = {
        "mode": mode,
        "source": str(source),
        "source_files": src["files"],
        "source_bytes": src["bytes"],
        "dest_files": dest_stats["files"],
        "dest_bytes": dest_stats["bytes"],
        "dest_dir_links": dest_stats["dir_links"],
        "staged_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "seconds": round(elapsed, 1),
    }
    return {
        "name": name,
        "mode": mode,
        "status": "rebuild",
        "source": str(source),
        "source_files": src["files"],
        "source_bytes": src["bytes"],
        "files": dest_stats["files"],
        "bytes": dest_stats["bytes"],
        "dir_links": dest_stats["dir_links"],
        "file_links": dest_stats["file_links"],
        "max_path_len": dest_stats["max_path_len"],
        "seconds": round(elapsed, 1),
    }


# ── 主流程 ───────────────────────────────────────────────────────────
def stage(
    *,
    version: str | None = None,
    agent_runtime_from: str | Path | None = None,
    superagent_bundle: str | Path | None = None,
    dest: str | Path = STAGE_DEST_DEFAULT,
    with_agent_runtime: bool = True,
    with_superagent: bool = True,
    symlinks: str = "preserve",
    dry_run: bool = False,
    force: bool = False,
) -> dict:
    """把运行时/插件暂存到 `dest`，返回可 JSON 序列化的报告。"""
    dest = Path(dest).resolve()
    if symlinks not in SYMLINK_MODES:
        raise StageError(f"--symlinks 只能是 {SYMLINK_MODES}，收到 {symlinks!r}")
    if not with_agent_runtime and not with_superagent:
        raise StageError("--no-agent-runtime 与 --no-superagent 同时生效：没有需要暂存的资源")

    runtime_source = (
        Path(agent_runtime_from).resolve() if agent_runtime_from else br.AGENT_RUNTIME_DEFAULT
    )
    bundle_source = (
        Path(superagent_bundle).resolve() if superagent_bundle else br.SUPERAGENT_DEFAULT
    )

    report: dict = {
        "version": version,
        "dest": str(dest),
        "symlinks": symlinks,
        "dry_run": dry_run,
        "started_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "items": [],
        "warnings": [],
    }

    log("=" * 68)
    log(f"Tauri 安装版内置资源暂存{'' if version is None else f'  version={version}'}")
    log(f"目标: {br.rel(dest)}")
    log(f"模式: {'dry-run（不写盘）' if dry_run else '执行'}，symlinks={symlinks}")
    log("=" * 68)

    manifest = load_manifest(dest)
    if not dry_run:
        dest.mkdir(parents=True, exist_ok=True)

    if with_agent_runtime:
        runtime_source = Path(runtime_source)
        if not (runtime_source / br.RUNTIME_NODE).is_file() or not (
            runtime_source / br.RUNTIME_BIN_JS
        ).is_file():
            raise StageError(
                f"agent 运行时目录不完整: {runtime_source}"
                "（需要 node.exe 与 dsh/lib/bin.js 同时存在）；"
                "先跑 python scripts/build_agent_runtime.py --force"
            )

        def _copy_runtime() -> None:
            br.copy_agent_runtime(runtime_source, dest / RUNTIME_NAME)

        def _verify_runtime(info: dict, target: Path) -> None:
            missing = [
                name
                for name in (br.RUNTIME_NODE, br.RUNTIME_BIN_JS)
                if not (target / name).is_file()
            ]
            if missing:
                raise StageError(f"agent 运行时暂存后缺少 {missing}: {br.rel(target)}")

        report["items"].append(
            _stage_item(
                name=RUNTIME_NAME,
                mode="hardlink",
                source=runtime_source,
                dest=dest / RUNTIME_NAME,
                copy_fn=_copy_runtime,
                verify_fn=_verify_runtime,
                dry_run=dry_run,
                force=force,
                manifest=manifest,
            )
        )
    elif (dest / RUNTIME_NAME).is_dir():
        report["warnings"].append(
            f"--no-agent-runtime 生效，但 {br.rel(dest / RUNTIME_NAME)} 仍在（未删除，会被 --config 带上）"
        )
        log(f"    [WARN] {report['warnings'][-1]}")

    if with_superagent:
        bundle_source = Path(bundle_source)
        if not (bundle_source / "package.json").is_file():
            message = (
                f"未找到 dsh-superagent bundle（{br.rel(bundle_source)}，缺 package.json）；"
                "安装版将不含公司 AI 插件"
            )
            report["warnings"].append(message)
            log(f"    [WARN] {message}")
        else:

            def _copy_bundle() -> None:
                if symlinks == "materialize":
                    dropped: list[str] = []
                    _copy_tree_materialize(
                        bundle_source,
                        dest / BUNDLE_NAME,
                        br.superagent_ignore(),
                        skipped=dropped,
                    )
                    if dropped:
                        log(f"      [WARN] 检出 {len(dropped)} 处链接环，已跳过（防无限递归）")
                else:
                    br.copy_superagent_bundle(bundle_source, dest / BUNDLE_NAME)

            def _verify_bundle(info: dict, target: Path) -> None:
                if not (target / "package.json").is_file():
                    raise StageError(f"dsh-superagent 暂存后缺少 package.json: {br.rel(target)}")
                if not (target / "node_modules").is_dir():
                    report["warnings"].append(
                        f"{br.rel(target)} 缺 node_modules：插件运行期可能加载失败"
                    )
                if symlinks == "materialize" and (info["dir_links"] or info["file_links"]):
                    raise StageError(
                        f"materialize 模式仍残留 {info['dir_links'] + info['file_links']} 个符号链接: "
                        f"{br.rel(target)}"
                    )

            report["items"].append(
                _stage_item(
                    name=BUNDLE_NAME,
                    mode=symlinks,
                    source=bundle_source,
                    dest=dest / BUNDLE_NAME,
                    copy_fn=_copy_bundle,
                    verify_fn=_verify_bundle,
                    source_ignore=br.superagent_ignore(),
                    dry_run=dry_run,
                    force=force,
                    manifest=manifest,
                )
            )
    elif (dest / BUNDLE_NAME).is_dir():
        report["warnings"].append(
            f"--no-superagent 生效，但 {br.rel(dest / BUNDLE_NAME)} 仍在（未删除，会被 --config 带上）"
        )
        log(f"    [WARN] {report['warnings'][-1]}")

    # 链接/长路径提示（对安装器的实际影响见模块 docstring）
    for item in report["items"]:
        if item["dir_links"] and item["mode"] == "preserve" and not dry_run:
            hint = (
                f"{item['name']}/ 暂存了 {item['dir_links']} 个目录符号链接："
                "Tauri 资源遍历会跳过它们（安装器里会缺 node_modules 链接）；"
                "打安装包请用 --symlinks materialize"
            )
            report["warnings"].append(hint)
            log(f"    [WARN] {hint}")
        if item["max_path_len"] > LONG_PATH_WARN:
            hint = (
                f"{item['name']}/ 最长路径 {item['max_path_len']} 字符 > {LONG_PATH_WARN}："
                "Windows 未启用长路径时可能失败"
            )
            report["warnings"].append(hint)
            log(f"    [WARN] {hint}")

    if not dry_run:
        manifest["generated_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        manifest["symlink_mode_hint"] = (
            "preserve=便携/核对用；materialize=Tauri 安装器用（资源遍历会丢目录链接）"
        )
        write_manifest(dest, manifest)

    total_files = sum(item["files"] for item in report["items"])
    total_bytes = sum(item["bytes"] for item in report["items"])
    report["total_files"] = total_files
    report["total_bytes"] = total_bytes
    report["finished_at"] = datetime.now().astimezone().isoformat(timespec="seconds")

    log("")
    log(f"{'[stage] dry-run 合计' if dry_run else '[stage] 合计'}："
        f"{br.human_size(total_bytes)} / {total_files:,} 文件")
    for item in report["items"]:
        log(f"  {item['name']+'/':20s} {_summarize(item):45s} [{item['status']}]")
    if report["warnings"]:
        log("")
        for warning in report["warnings"]:
            br.warn(warning)
    return report


# ── CLI ──────────────────────────────────────────────────────────────
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stage_tauri_resources.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "把 agent-runtime/ 与 dsh-superagent/ 暂存到 web/src-tauri/resources/，"
            "供 build_release.py 用 `cargo tauri build --config` 打进 NSIS 安装包"
        ),
        epilog=(
            "示例:\n"
            "  python scripts/stage_tauri_resources.py --dry-run\n"
            "  python scripts/stage_tauri_resources.py --version 5.4.0\n"
            "  python scripts/stage_tauri_resources.py --no-agent-runtime      # 只暂存插件\n"
            "  python scripts/stage_tauri_resources.py --symlinks materialize  # 安装器用\n"
            "\n退出码: 0 成功 / 1 失败 / 2 参数错误\n"
        ),
    )
    parser.add_argument("--version", default=None, help="发布版本号（只用于日志）")
    parser.add_argument(
        "--agent-runtime-from",
        default=None,
        help=f"agent 运行时来源目录（缺省 {br.rel(br.AGENT_RUNTIME_DEFAULT)}）",
    )
    parser.add_argument(
        "--superagent-bundle",
        default=None,
        help=f"dsh-superagent 来源目录（缺省 {br.SUPERAGENT_DEFAULT}，可用 SC_SUPERAGENT_BUNDLE 覆盖）",
    )
    parser.add_argument(
        "--dest",
        default=str(STAGE_DEST_DEFAULT),
        help="暂存目标目录（缺省 web/src-tauri/resources）",
    )
    parser.add_argument(
        "--with-agent-runtime",
        dest="with_agent_runtime",
        action="store_true",
        default=True,
        help="暂存 agent-runtime/（默认开启）",
    )
    parser.add_argument(
        "--no-agent-runtime",
        dest="with_agent_runtime",
        action="store_false",
        help="不暂存 agent-runtime/（快速验证插件时用）",
    )
    parser.add_argument(
        "--with-superagent",
        dest="with_superagent",
        action="store_true",
        default=True,
        help="暂存 dsh-superagent/（默认开启）",
    )
    parser.add_argument(
        "--no-superagent",
        dest="with_superagent",
        action="store_false",
        help="不暂存 dsh-superagent/",
    )
    parser.add_argument(
        "--symlinks",
        choices=SYMLINK_MODES,
        default="preserve",
        help=(
            "pnpm 目录符号链接的处理：preserve=原样重建（与便携目录一致，默认）；"
            "materialize=展开成真实目录（Tauri 安装器必须用，否则资源遍历会丢掉链接）"
        ),
    )
    parser.add_argument("--force", action="store_true", help="忽略幂等判断，强制重建")
    parser.add_argument("--dry-run", action="store_true", help="只打印计划，不写盘")
    parser.add_argument("--json", action="store_true", help="末尾额外输出一行 JSON 报告")
    return parser


def main(argv: list[str] | None = None) -> int:
    br.configure_console()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = stage(
            version=args.version,
            agent_runtime_from=args.agent_runtime_from,
            superagent_bundle=args.superagent_bundle,
            dest=args.dest,
            with_agent_runtime=args.with_agent_runtime,
            with_superagent=args.with_superagent,
            symlinks=args.symlinks,
            dry_run=args.dry_run,
            force=args.force,
        )
    except br.ReleaseError as exc:
        br.log("")
        br.log(f"[FAIL] {exc}")
        return 1
    except KeyboardInterrupt:
        br.log("")
        br.log("[FAIL] 用户中断")
        return 1
    if args.json:
        br.log(json.dumps(report, ensure_ascii=False))
    br.log("")
    br.log(f"[OK] 暂存{'计划' if args.dry_run else '完成'}: {br.rel(Path(report['dest']))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
