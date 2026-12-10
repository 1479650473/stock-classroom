#!/usr/bin/env python3
"""股票教室 · 一步式发布封装（Windows / Python 标准库，无第三方依赖）。

把「PyInstaller sidecar → 前端产物 → Tauri 主程序 → 便携目录组装 → 安装器归档」
收成一条命令，产出可解压即用的发布目录：

    release/股票教室-<version>/
        StockClassroom.exe       Tauri 主程序（含内嵌前端，webview 加载）
        stock-api.exe            Flask 后端 sidecar（PyInstaller onefile）
        agent-runtime/           可选：便携 dsh 运行时（node.exe + dsh/lib/bin.js）
        dsh-superagent/          可选：公司 AI 插件（pnpm 目录符号链接原样）
        data/                    数据根（空目录；运行时写行情库/公司库/inbox）
        VERSION.json             版本、构建时间、sha256、体积清单
        README_使用说明.md        中文使用说明

    release/股票教室_<version>_x64-setup.exe   可选：NSIS 安装器（--bundle）

安装版内置运行时（--with-agent-runtime / --full）：
    先把 agent-runtime/ 与 dsh-superagent/ 暂存到 `web/src-tauri/resources/`
    （`scripts/stage_tauri_resources.py`），再用 `cargo tauri build --config <临时 JSON>`
    把两条 `bundle.resources` 增量合并进 tauri.conf.json（**原文件不动**）。
    不加这个开关时命令与产物完全不变（安装器 144MB，不含运行时）。
    `cargo tauri dev` / 普通 `cargo tauri build` 也不会看到这些资源。

典型用法：

    # 正式发布：sidecar + 前端 + Tauri + NSIS 安装器（安装包内置 789MB 运行时 + 107MB 插件）
    python scripts/build_release.py --version 5.4.0 --bundle --with-agent-runtime

    # 只组装（产物已存在），不重跑任何重型构建
    python scripts/build_release.py --version 5.4.0 \
        --skip-sidecar --skip-frontend --skip-tauri

    # 只看计划，不动磁盘
    python scripts/build_release.py --version 5.4.0 --dry-run

设计约束：
- 只碰 `release/`、`package/dist/`（只读）、`web/dist/`（由 npm 自己写）、
  `web/src-tauri/target/`（由 cargo 自己写）、`web/src-tauri/resources/`（暂存，gitignored）；
  不修改开发环境（不动 node_modules、不启停 vite dev / run_web.py / 5000 / 5173 / 3082）。
- 任何一步失败：打印 [FAIL]，删除半成品发布目录，退出码 1。
- --skip-* 全部打开时只做「组装」；缺产物给明确报错而不是静默产出空包。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

# ── 仓库内固定路径 ────────────────────────────────────────────────────
REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = REPO_ROOT / "web"
TAURI_DIR = WEB_DIR / "src-tauri"
TAURI_CONF = TAURI_DIR / "tauri.conf.json"
CARGO_TOML = TAURI_DIR / "Cargo.toml"
WEB_PACKAGE_JSON = WEB_DIR / "package.json"
PYPROJECT = REPO_ROOT / "pyproject.toml"
SPEC_FILE = REPO_ROOT / "package" / "stock_api.spec"
SIDECAR_SRC = REPO_ROOT / "package" / "dist" / "stock-api.exe"
MAIN_EXE_SRC = TAURI_DIR / "target" / "release" / "StockClassroom.exe"
NSIS_DIR = TAURI_DIR / "target" / "release" / "bundle" / "nsis"
AGENT_RUNTIME_DEFAULT = REPO_ROOT / "build" / "agent-runtime"

#: dsh-superagent bundle（公司 AI 插件）默认来源：开发期 fork 仓库；可用环境变量覆盖。
SUPERAGENT_DEFAULT = Path(
    os.environ.get("SC_SUPERAGENT_BUNDLE")
    or r"D:\小光工作区\github-projects\dsh\dsh-quant-company"
)
RELEASE_ROOT = REPO_ROOT / "release"

#: 安装版内置资源的暂存目录（`scripts/stage_tauri_resources.py` 生成；gitignored）
STAGE_RESOURCES_DIR = TAURI_DIR / "resources"
#: `cargo tauri build --config` 用的临时合并配置（只含 bundle.resources 增量；gitignored）
TAURI_RESOURCES_CONF = TAURI_DIR / "target" / "tauri.resources.conf.json"

#: 暂存目录 → tauri.conf.json 的 `bundle.resources` 增量。
#: 键**相对 `web/src-tauri`**（Tauri CLI 打包前 `set_current_dir(tauri_dir)`，资源遍历以它为基准，
#: 与既有 `"../../package/dist/stock-api.exe"` 同一套相对路径）；值是安装目录里的落点。
STAGE_RESOURCE_MAP = {
    "agent-runtime": ("resources/agent-runtime", "agent-runtime"),
    "dsh-superagent": ("resources/dsh-superagent", "dsh-superagent"),
}

MAIN_EXE_NAME = "StockClassroom.exe"
SIDECAR_NAME = "stock-api.exe"
README_NAME = "README_使用说明.md"
VERSION_JSON_NAME = "VERSION.json"

#: 便携运行时必须同时存在的两个文件（与 backend/agent_runtime/config.py 一致）
RUNTIME_NODE = Path("node.exe")
RUNTIME_BIN_JS = Path("dsh") / "lib" / "bin.js"


class ReleaseError(RuntimeError):
    """发布流程失败；main 捕获后打印 [FAIL] 并以退出码 1 结束。"""


# ── 基础工具 ──────────────────────────────────────────────────────────
def configure_console() -> None:
    """中文输出不崩、不乱码。

    - 真终端（isatty）：保留系统编码（中文 Windows 多为 cp936/GBK），只放宽非法字符；
    - 管道/重定向（CI 抓日志、Agent 采集）：强制 UTF-8，否则 GBK 字节会被下游按
      UTF-8 解码成乱码。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream.isatty():
                stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
            else:
                stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, OSError, ValueError):
            pass


def log(message: str = "") -> None:
    print(message, flush=True)


def warn(message: str) -> None:
    log(f"[WARN] {message}")


def rel(path: Path) -> str:
    """仓库内路径显示成相对形式，越界则原样输出。"""
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def force_rmtree(path: Path) -> None:
    """删除目录：先清只读属性，失败后重试（Windows 上 copy2 会保留只读位）。"""
    import stat

    def on_error(func, target, exc):  # noqa: ANN001 - shutil 回调签名
        try:
            Path(target).chmod(stat.S_IWRITE | stat.S_IREAD)
            func(target)
        except Exception:  # noqa: BLE001 - 尽力清理
            pass

    if not path.exists():
        return
    for item in path.rglob("*"):
        try:
            item.chmod(stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
    shutil.rmtree(path, onerror=on_error)


def human_size(num: int) -> str:
    value = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{num} B"


def sha256_file(path: Path, chunk_size: int = 4 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def dir_stats(root: Path) -> tuple[int, int]:
    """返回 (文件数, 总字节)。"""
    count = 0
    total = 0
    for item in root.rglob("*"):
        if item.is_file():
            count += 1
            try:
                total += item.stat().st_size
            except OSError:
                pass
    return count, total


def resolve_program(program: str) -> list[str]:
    """把 npm/npx 之类 .cmd 包成 cmd.exe /c，其余直接走 which 结果。"""
    found = shutil.which(program)
    if found is None:
        return [program]
    if os.name == "nt" and found.lower().endswith((".cmd", ".bat")):
        comspec = os.environ.get("COMSPEC") or "cmd.exe"
        return [comspec, "/d", "/c", found]
    return [found]


def run_command(cmd: list[str], cwd: Path, dry_run: bool) -> None:
    printable = " ".join(cmd)
    log(f"    $ {printable}")
    log(f"      (cwd={rel(cwd)})")
    if dry_run:
        return
    try:
        completed = subprocess.run(cmd, cwd=str(cwd))
    except FileNotFoundError as exc:
        raise ReleaseError(f"命令不存在: {cmd[0]}（{exc}）") from exc
    except OSError as exc:
        raise ReleaseError(f"无法执行 {cmd[0]}: {exc}") from exc
    if completed.returncode != 0:
        raise ReleaseError(f"命令失败（退出码 {completed.returncode}）: {printable}")


def read_json_version(path: Path) -> str | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    version = data.get("version")
    return str(version) if isinstance(version, (str, int, float)) else None


def read_cargo_version(path: Path) -> str | None:
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("version") and "=" in stripped:
                value = stripped.split("=", 1)[1].strip().strip('"').strip("'")
                if value:
                    return value
    except OSError:
        return None
    return None


def read_pyproject_version(path: Path) -> str | None:
    return read_cargo_version(path)


def check_version_consistency(version: str, warnings: list[str]) -> None:
    """tauri.conf.json 是安装器/主程序版本的事实来源，必须一致；其余仅告警。"""
    conf_version = read_json_version(TAURI_CONF)
    if conf_version is not None and conf_version != version:
        raise ReleaseError(
            f"版本不一致：--version {version} 与 {rel(TAURI_CONF)} 的 {conf_version} 不同；"
            "先把 tauri.conf.json 的 version 改成目标版本"
        )
    others = [
        (WEB_PACKAGE_JSON, read_json_version(WEB_PACKAGE_JSON)),
        (CARGO_TOML, read_cargo_version(CARGO_TOML)),
        (PYPROJECT, read_pyproject_version(PYPROJECT)),
    ]
    for path, found in others:
        if found is not None and found != version:
            warnings.append(f"{rel(path)} 版本为 {found}，与发布版本 {version} 不一致（不阻塞）")


# ── 步骤 1/4：sidecar ─────────────────────────────────────────────────
def step_sidecar(args: argparse.Namespace) -> None:
    log("[1/4] sidecar: package/dist/stock-api.exe")
    if args.skip_sidecar:
        log("    skip（--skip-sidecar）")
        return
    if not SPEC_FILE.is_file():
        raise ReleaseError(f"缺少 spec 文件: {rel(SPEC_FILE)}")
    run_command(
        [
            sys.executable,
            "-m",
            "PyInstaller",
            "package/stock_api.spec",
            "--noconfirm",
            "--clean",
            # PyInstaller 默认把 exe 放到 <cwd>/dist；显式对齐发布目录，避免"构建成功但脚本
            # 找不到产物"。
            "--distpath",
            str(SIDECAR_SRC.parent),
            "--workpath",
            str(REPO_ROOT / "package" / "build_api"),
        ],
        REPO_ROOT,
        args.dry_run,
    )
    if args.dry_run:
        return
    if not SIDECAR_SRC.is_file():
        fallback = REPO_ROOT / "dist" / SIDECAR_NAME
        if fallback.is_file():
            shutil.copy2(fallback, SIDECAR_SRC)
            log(f"    从 {rel(fallback)} 复制产物到 {rel(SIDECAR_SRC)}")
    if not SIDECAR_SRC.is_file():
        raise ReleaseError(f"PyInstaller 已结束但未找到产物: {rel(SIDECAR_SRC)}")


# ── 步骤 2/4：前端 ────────────────────────────────────────────────────
def step_frontend(args: argparse.Namespace) -> None:
    log("[2/4] frontend: npm run build（cwd=web）")
    if args.skip_frontend:
        log("    skip（--skip-frontend）")
        return
    run_command([*resolve_program("npm"), "run", "build"], WEB_DIR, args.dry_run)
    if args.dry_run:
        return
    if not (WEB_DIR / "dist" / "index.html").is_file():
        raise ReleaseError("npm run build 结束但 web/dist/index.html 不存在")


# ── 步骤 3/4：Tauri 主程序 ────────────────────────────────────────────
def _load_stage_module():
    """延迟导入 `scripts/stage_tauri_resources.py`（它反向 import 本模块，避免循环导入）。"""
    try:
        import stage_tauri_resources  # noqa: PLC0415 - 延迟导入是有意的
    except ImportError:  # 以包/其他 cwd 方式运行时兜底
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import stage_tauri_resources  # noqa: PLC0415

    return stage_tauri_resources


def build_resources_config(names: list[str]) -> dict:
    """生成合并进 tauri.conf.json 的增量。

    - `bundle.resources`：两个内置资源目录；
    - `build.beforeBuildCommand`：**覆盖为跳过**。本脚本已在 [2/4] 自己跑过
      `npm run build`；而 Tauri 在带 --config 时会再次执行 beforeBuildCommand，
      其 cwd 解析在暂存目录存在时可能落到 `resources/dsh-superagent`
      （实测跑成插件自己的 tsdown 构建并失败）。前端产物已就绪，这里直接跳过。
    """
    resources: dict[str, str] = {}
    for name in names:
        source, target = STAGE_RESOURCE_MAP[name]
        resources[source] = target
    return {
        "build": {"beforeBuildCommand": "node -e \"process.exit(0)\""},
        "bundle": {"resources": resources},
    }


def write_tauri_resources_config(config: dict) -> Path:
    """落盘 `--config` 用的临时 JSON，并做三重校验（路径存在 / 基准是 map / 回读一致）。"""
    base = json.loads(TAURI_CONF.read_text(encoding="utf-8"))
    base_resources = base.get("bundle", {}).get("resources")
    if not isinstance(base_resources, dict):
        raise ReleaseError(
            f"{rel(TAURI_CONF)} 的 bundle.resources 不是对象（map）："
            "Tauri 用 JSON Merge Patch 合并 --config，list 形式会被整体替换，既有 stock-api.exe 会丢；"
            "先把它保持为 map 形式"
        )
    for source in config["bundle"]["resources"]:
        resolved = (TAURI_DIR / source).resolve()
        if not resolved.is_dir():
            raise ReleaseError(
                f"--config 里的资源路径不存在: {source}（解析为 {resolved}）；"
                "资源遍历以 web/src-tauri 为基准，检查暂存目录"
            )
    TAURI_RESOURCES_CONF.parent.mkdir(parents=True, exist_ok=True)
    TAURI_RESOURCES_CONF.write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if json.loads(TAURI_RESOURCES_CONF.read_text(encoding="utf-8")) != config:
        raise ReleaseError(f"--config JSON 回读不一致: {rel(TAURI_RESOURCES_CONF)}")
    return TAURI_RESOURCES_CONF


def _staged_resource_names() -> list[str]:
    """磁盘上已经暂存好、可以打进安装包的资源名（按 STAGE_RESOURCE_MAP 顺序）。"""
    names: list[str] = []
    runtime = STAGE_RESOURCES_DIR / "agent-runtime"
    if (runtime / RUNTIME_NODE).is_file() and (runtime / RUNTIME_BIN_JS).is_file():
        names.append("agent-runtime")
    if (STAGE_RESOURCES_DIR / "dsh-superagent" / "package.json").is_file():
        names.append("dsh-superagent")
    return names


def step_stage(args: argparse.Namespace, warnings: list[str]) -> Path:
    """安装版内置资源：暂存 web/src-tauri/resources + 生成 `--config` 合并 JSON。

    只由 `--with-agent-runtime`（或 `--full`）触发；不启用时安装器维持 144MB 原样。
    """
    log("[3a/4] stage: web/src-tauri/resources（安装版内置 agent-runtime / dsh-superagent）")
    report = None
    if args.skip_stage:
        log("    skip（--skip-stage）：复用已有暂存目录")
    else:
        stage_mod = _load_stage_module()
        report = stage_mod.stage(
            version=args.version,
            agent_runtime_from=args.agent_runtime_from,
            superagent_bundle=args.superagent_bundle,
            dest=STAGE_RESOURCES_DIR,
            with_agent_runtime=True,
            with_superagent=True,
            symlinks=args.stage_symlinks,
            dry_run=args.dry_run,
        )
        warnings.extend(report.get("warnings") or [])

    if args.dry_run and report is not None:
        names = [item["name"] for item in report["items"]]
    else:
        names = _staged_resource_names()
        if "agent-runtime" not in names:
            raise ReleaseError(
                f"暂存目录里没有可用的 agent-runtime（{rel(STAGE_RESOURCES_DIR / 'agent-runtime')}"
                " 需含 node.exe + dsh/lib/bin.js）；去掉 --skip-stage 重新暂存"
            )
        if "dsh-superagent" not in names:
            warnings.append(
                "暂存目录里没有 dsh-superagent/package.json：安装版内置运行时但不含公司 AI 插件"
            )
            warn(warnings[-1])

    config = build_resources_config(names)
    log(f"    合并配置 → {rel(TAURI_RESOURCES_CONF)}")
    log("      " + json.dumps(config, ensure_ascii=False))
    log("      （键相对 web/src-tauri，与 tauri.conf.json 既有 '../../package/dist/...' 同基准）")
    if args.dry_run:
        log("      dry-run：未写盘")
        return TAURI_RESOURCES_CONF
    path = write_tauri_resources_config(config)
    log(f"    + {rel(path)}（{path.stat().st_size} B，JSON 合法、资源路径存在）")
    return path


def step_tauri(args: argparse.Namespace, warnings: list[str]) -> None:
    mode = "cargo tauri build（含 NSIS 安装器）" if args.bundle else "cargo tauri build --no-bundle（只出 exe）"
    log(f"[3/4] tauri: {mode}")
    if args.skip_tauri:
        log("    skip（--skip-tauri）")
        return
    cmd = [*resolve_program("cargo"), "tauri", "build"]
    if not args.bundle:
        cmd.append("--no-bundle")
    if args.with_agent_runtime:
        # 安装版内置运行时：默认按 tauri.conf.json 构建（144MB 安装器）；
        # 只有 --with-agent-runtime 才额外暂存 900MB 资源并用 --config 合并 bundle.resources。
        if not args.bundle:
            log("    注意：未加 --bundle，安装器不会产出；这里只为对齐 --with-agent-runtime 语义")
        config_path = step_stage(args, warnings)
        cmd += ["--config", str(config_path)]
    run_command(cmd, TAURI_DIR, args.dry_run)
    if args.dry_run:
        return
    if not MAIN_EXE_SRC.is_file():
        raise ReleaseError(f"tauri build 结束但未找到主程序: {rel(MAIN_EXE_SRC)}")


# ── 步骤 4/4：组装发布目录 ────────────────────────────────────────────
def _link_or_copy2(src: str, dst: str, *, follow_symlinks: bool = True) -> str:
    """同盘优先硬链接（789MB 运行时秒级完成），跨盘/失败回退真实复制。"""
    try:
        os.link(src, dst)
        return dst
    except OSError:
        return shutil.copy2(src, dst, follow_symlinks=follow_symlinks)


def copy_agent_runtime(source: Path, dest: Path) -> tuple[int, int]:
    if not (source / RUNTIME_NODE).is_file() or not (source / RUNTIME_BIN_JS).is_file():
        raise ReleaseError(
            f"agent 运行时目录不完整: {source}（需要 node.exe 与 dsh/lib/bin.js 同时存在）；"
            "先跑 python scripts/build_agent_runtime.py --force"
        )
    shutil.copytree(source, dest, copy_function=_link_or_copy2)
    src_files, src_bytes = dir_stats(source)
    dst_files, dst_bytes = dir_stats(dest)
    if (src_files, src_bytes) != (dst_files, dst_bytes):
        raise ReleaseError(
            f"agent 运行时复制不完整: 源 {src_files} 文件/{src_bytes} B，"
            f"目标 {dst_files} 文件/{dst_bytes} B"
        )
    return dst_files, dst_bytes


def _copy_tree_preserving_symlinks(src: Path, dst: Path, ignore) -> None:
    """复制目录树并正确重建符号链接。

    pnpm 的 node_modules 里大量 ``node_modules/<pkg>`` 是指向 ``.pnpm/<pkg>@ver/node_modules/<pkg>``
    的**目录符号链接**；Windows 上必须用 ``os.symlink(..., target_is_directory=True)`` 重建，
    否则 Node 侧 ``statSync`` 会 EPERM（实测 dsh 加载插件失败）。
    """
    dst.mkdir(parents=True, exist_ok=True)
    for entry in os.scandir(src):
        name = entry.name
        if ignore is not None and ignore(entry.path, [name]):
            continue
        target = dst / name
        entry_path = Path(entry.path)
        if entry.is_symlink():
            linkto = os.readlink(entry_path)
            try:
                is_dir = entry_path.is_dir()
            except OSError:
                is_dir = False
            try:
                os.symlink(linkto, target, target_is_directory=is_dir)
            except OSError:
                # 退化为复制真实内容（极少数权限场景），至少保证可读
                if is_dir:
                    _copy_tree_preserving_symlinks(entry_path, target, ignore)
                else:
                    shutil.copy2(entry_path, target)
        elif entry.is_dir(follow_symlinks=False):
            _copy_tree_preserving_symlinks(entry_path, target, ignore)
        else:
            try:
                os.link(entry_path, target)
            except OSError:
                shutil.copy2(entry_path, target)


def superagent_ignore():
    """dsh-superagent 复制时排除的源码/测试/文档目录（可被 stage 脚本复用）。

    注意：不能忽略 ``*.md`` —— 插件运行时要从 ``skills/<name>/SKILL.md`` 读取技能包
    （dsh 启动时逐个 stat，缺一个就 failed to import）。只排掉源码/测试/构建配置。
    """
    return shutil.ignore_patterns(
        ".git", "src", "tests", "docs", "build", ".github",
        "tsdown.config.ts", "pnpm-lock.yaml", "pnpm-workspace.yaml", ".changeset",
        "README.md", "CHANGELOG.md", "LICENSE*",
    )


def copy_superagent_bundle(source: Path, dest: Path) -> tuple[int, int]:
    """复制 dsh-superagent 插件包（运行必需：package.json/cordis.patch.yml/lib/dist/node_modules）。"""
    if not (source / "package.json").is_file():
        raise ReleaseError(
            f"dsh-superagent bundle 不完整: {source}（需要 package.json）；"
            "传 --superagent-bundle 或先构建 fork（pnpm build）"
        )
    # 关键：node_modules 是 pnpm 布局，内部大量目录符号链接（指向 .pnpm/...）。
    # 用 copytree(symlinks=True) 在 Windows 上可能建出"文件型 symlink 指向目录"，
    # Node statSync 会 EPERM（实测 dsh 插件加载失败）；手工递归复制并显式
    # target_is_directory=True 才能保持可读。
    _copy_tree_preserving_symlinks(source, dest, superagent_ignore())
    return dir_stats(dest)


def copy_installer(version: str, warnings: list[str]) -> Path | None:
    """把 NSIS 安装器归档到 release/。版本不匹配时只复制不改名，避免误标版本。"""
    if not NSIS_DIR.is_dir():
        raise ReleaseError(
            f"--bundle 需要 NSIS 产物目录 {rel(NSIS_DIR)}，但它不存在；"
            "请去掉 --skip-tauri 并确认 bundle.targets 含 nsis"
        )
    installers = sorted(NSIS_DIR.glob("*.exe"), key=lambda p: p.stat().st_mtime)
    if not installers:
        raise ReleaseError(f"{rel(NSIS_DIR)} 下一个安装器都没有；tauri build 可能没加 --bundle")

    matched = [p for p in installers if version in p.name]
    if matched:
        source = matched[-1]
        target = RELEASE_ROOT / f"股票教室_{version}_x64-setup.exe"
        if version in source.name:
            target = RELEASE_ROOT / source.name
    else:
        source = installers[-1]
        target = RELEASE_ROOT / source.name
        warnings.append(
            f"NSIS 目录里没有 {version} 的安装器，已复制最新的 {source.name}"
            "（保持原名，不改标成新版本）；正式发布前请重跑 cargo tauri build"
        )
    RELEASE_ROOT.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    return target


def build_readme(version: str, build_at: str) -> str:
    return f"""# 股票教室 {version} · 解压即用

- 构建时间：{build_at}
- 形态：Windows x64 便携目录（免安装；也可以改用同批次的 NSIS 安装器）
- 未签名：首次运行会被 SmartScreen/UAC 拦一下，见文末说明。

## 1. 解压即用

1. 把整个 `股票教室-{version}` 目录解压到**有写权限**的位置，例如
   `D:\\股票教室\\`、`C:\\Users\\<你>\\StockClassroom\\`。
   **不要**放在 `C:\\Program Files` 下（无写权限会导致数据库写不进去）。
2. 双击 `StockClassroom.exe`。启动闪屏出现后主窗口自动淡入；
   关闭按钮默认最小化到托盘（右键托盘图标可退出）。
3. 首次启动会自动建库、写 DSH 公司章程、起调度与看门狗，**不需要任何手动初始化**。
   第一次进「量化公司」驾驶舱如果还是空的，等 1–2 分钟刷新一次。

## 2. 数据目录

运行时数据都在**本目录的 `data/`** 下（`StockClassroom.exe` 同目录，不是用户目录）：

| 路径 | 内容 |
| --- | --- |
| `data/kline.db` `fundamental.db` `minute.db` `notices.db` … | 行情/财务/公告等主库 |
| `data/company.db` | 量化公司库（资金簿、持仓、任务、结论、告警） |
| `data/company_inbox/` | 公司 inbox（7 个 Source 配置、`replies.jsonl`） |
| `data/agent-runtime/` | agent 运行时状态（`dsh_home/`、`state/`、`upgrades.jsonl`） |
| `data/` 之外 | 桌面偏好（关窗行为等）在 `%APPDATA%\\com.stockclassroom.app\\desktop.json` |

- 备份 = 停掉程序 → 整目录拷走 `data/`。
- 迁移 = 换机器解压新目录 → 把旧 `data/` 覆盖进去。
- 想在设置里换数据目录：桌面偏好里的 `data_dir`（写进 `desktop.json`），
  它优先于「exe 同目录/data」；改完重启生效。

## 3. 公司 AI 需要 agent-runtime

「量化公司」的 AI 员工（dsh 运行时，监听 `127.0.0.1:3082`）**不是**后端自带的能力，
它需要一个 Node 运行时：

- **本目录里有 `agent-runtime/`**（含 `node.exe` + `dsh/lib/bin.js`，约 789 MB / 6.2 万文件）
  → 开箱即用，客户机不需要装 Node，也不需要联网装 npm 包。
- **本目录里没有 `agent-runtime/`** → 后端自动回退到系统全局 Node + `@deepseek-ai/dsh`；
  两者都没有时驾驶舱会提示「运行时不可用」，行情/回测/模拟盘等功能不受影响。

### 3.1 dsh-superagent 插件包

本目录里的 `dsh-superagent/` 是 DSH 的本地插件（公司部门/规则/角色、7 个 Source、MCP 工具面都在这里）。
后端首次启动会把 `SC_AGENT_RUNTIME_BUNDLE` 指向它并用 `dsh plugin add link:` 装进 profile；
**缺少它时**公司 AI 只能跑基础运行时（驾驶舱会提示未配置），行情/回测等功能不受影响。
插件包含 `node_modules`（zod/proper-lockfile 等），体积约 110 MB；从仓库导出的方式：

```powershell
# 在 dsh-quant-company 仓库里 pnpm build，然后复制 lib/、dist/、package.json、
# cordis.patch.yml、node_modules 到本目录的 dsh-superagent/
```

补充一份运行时（从仓库导出的同版本产物）：

```powershell
# 在仓库里组装（需要本机有 Node 24 与全局 dsh）
python scripts/build_agent_runtime.py --force
# 复制进本目录（保持 agent-runtime/ 这层目录名）
robocopy build\\agent-runtime "D:\\股票教室\\agent-runtime" /E /MT:8
```

## 4. 开发版怎么继续开发

本发布包只是「打包形态」，**不影响**开发流程；开发时直接用仓库：

```powershell
cd "D:\\小光工作区\\projects\\stock-classroom"

# ① 后端 + 前端一体化开发（Flask 5000 + Vite 5173，热更新）
python run_web.py --port 5000

# ② 只跑前端（配合已有后端）
cd web
npm run dev            # http://localhost:5173

# ③ 桌面壳开发（debug 构建，spawn_backend 是 no-op，不会抢 5000 端口）
cd web/src-tauri
cargo tauri dev
```

打包（正式发版）用：

```powershell
python scripts/build_release.py --version {version} --bundle --with-agent-runtime
```

## 5. 未签名提示（重要）

- 本批次产物**未做代码签名**（无 EV/OV 证书），Windows 会显示
  「Windows 已保护你的电脑」/ SmartScreen 蓝框。
- 处理方式：点「更多信息」→「仍要运行」；企业内网可让 IT 加白名单或做哈希白名单。
- 校验完整性：对照 `VERSION.json` 里的 `main_exe.sha256` / `sidecar.sha256`，
  在 PowerShell 里跑：

  ```powershell
  (Get-FileHash .\\stock-api.exe -Algorithm SHA256).Hash.ToLower()
  ```

- 端口：后端 `127.0.0.1:5000`，运行时 `127.0.0.1:3082`；都只绑本机回环。
  被占用时后端会复用已有实例（避免双开抢端口）。
"""


def print_inventory(target: Path, installer: Path | None) -> None:
    log("")
    log(f"发布目录: {rel(target)}")
    rows: list[tuple[str, str]] = []
    total = 0
    for entry in sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name)):
        if entry.is_dir():
            files, size = dir_stats(entry)
            rows.append((f"{entry.name}/", f"{human_size(size)}（{files} 文件）"))
            total += size
        else:
            size = entry.stat().st_size
            rows.append((entry.name, human_size(size)))
            total += size
    width = max((len(name) for name, _ in rows), default=10)
    for name, size in rows:
        log(f"  {name.ljust(width)}  {size}")
    log(f"  {'合计'.ljust(width)}  {human_size(total)}")
    if installer is not None:
        log("")
        log(f"安装器: {rel(installer)}（{human_size(installer.stat().st_size)}）")


def step_assemble(args: argparse.Namespace, version: str, warnings: list[str]) -> None:
    log("[4/4] assemble: release/股票教室-%s" % version)
    if args.dry_run:
        log("    dry-run：将复制主程序/sidecar、建 data/、写 VERSION.json 与使用说明")
        if args.with_agent_runtime:
            log(f"    dry-run：将复制 agent 运行时 {rel(args.agent_runtime_from or AGENT_RUNTIME_DEFAULT)}")
        if args.with_superagent:
            log(f"    dry-run：将复制 dsh-superagent {rel(args.superagent_bundle or SUPERAGENT_DEFAULT)}")
        if args.bundle:
            log("    dry-run：将归档 NSIS 安装器")
        return

    if not MAIN_EXE_SRC.is_file():
        raise ReleaseError(
            f"缺少主程序 {rel(MAIN_EXE_SRC)}；先跑 cargo tauri build（去掉 --skip-tauri），"
            "或在完整发布环境里执行本脚本"
        )
    if not SIDECAR_SRC.is_file():
        raise ReleaseError(
            f"缺少 sidecar {rel(SIDECAR_SRC)}；先跑 python -m PyInstaller package/stock_api.spec "
            "--noconfirm --clean（去掉 --skip-sidecar）"
        )

    # 陈旧产物检查：只告警，不阻塞（--skip-tauri 的 smoke 组装会命中）
    try:
        if TAURI_CONF.is_file() and MAIN_EXE_SRC.stat().st_mtime < TAURI_CONF.stat().st_mtime:
            warnings.append(
                f"{rel(MAIN_EXE_SRC)} 早于 {rel(TAURI_CONF)}，主程序可能不是 {version} 构建的，"
                "正式发布请重跑 cargo tauri build"
            )
        if SPEC_FILE.is_file() and SIDECAR_SRC.stat().st_mtime < SPEC_FILE.stat().st_mtime:
            warnings.append(
                f"{rel(SIDECAR_SRC)} 早于 {rel(SPEC_FILE)}，sidecar 可能不是最新构建的"
            )
    except OSError:
        pass

    target = RELEASE_ROOT / f"股票教室-{version}"
    RELEASE_ROOT.mkdir(parents=True, exist_ok=True)
    if target.exists():
        log(f"    清理旧目录: {rel(target)}")
        force_rmtree(target)
    target.mkdir(parents=True)

    build_at = datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        shutil.copy2(MAIN_EXE_SRC, target / MAIN_EXE_NAME)
        (target / MAIN_EXE_NAME).chmod(0o666)
        log(f"    + {MAIN_EXE_NAME}（{human_size(MAIN_EXE_SRC.stat().st_size)}）")

        shutil.copy2(SIDECAR_SRC, target / SIDECAR_NAME)
        (target / SIDECAR_NAME).chmod(0o666)
        log(f"    + {SIDECAR_NAME}（{human_size(SIDECAR_SRC.stat().st_size)}）")

        runtime_info: dict[str, object] = {"included": False, "source": None, "files": 0, "size": 0}
        if args.with_agent_runtime:
            source = (
                Path(args.agent_runtime_from).resolve()
                if args.agent_runtime_from
                else AGENT_RUNTIME_DEFAULT
            )
            log(f"    + agent-runtime/（来源 {rel(source)}）")
            files, size = copy_agent_runtime(source, target / "agent-runtime")
            runtime_info = {
                "included": True,
                "source": str(source),
                "files": files,
                "size": size,
            }
            log(f"      {human_size(size)} / {files} 文件")
        else:
            log("    - agent-runtime/ 未包含（--with-agent-runtime 未启用）")

        superagent_info: dict[str, object] = {"included": False, "source": None, "files": 0, "size": 0}
        if args.with_superagent:
            source = (
                Path(args.superagent_bundle).resolve()
                if args.superagent_bundle
                else SUPERAGENT_DEFAULT
            )
            if not (source / "package.json").is_file():
                warnings.append(
                    f"未找到 dsh-superagent bundle（{rel(source)}）：公司 AI 首次启动需手动安装插件"
                )
                log("    - dsh-superagent/ 未包含（bundle 源缺失）")
            else:
                log(f"    + dsh-superagent/（来源 {rel(source)}）")
                files, size = copy_superagent_bundle(source, target / "dsh-superagent")
                superagent_info = {
                    "included": True,
                    "source": str(source),
                    "files": files,
                    "size": size,
                }
                log(f"      {human_size(size)} / {files} 文件")
        else:
            log("    - dsh-superagent/ 未包含（--with-superagent 未启用）")

        (target / "data").mkdir()
        log("    + data/（空目录）")

        installer = copy_installer(version, warnings) if args.bundle else None

        payload = {
            "product": "股票教室",
            "version": version,
            "build_at": build_at,
            "platform": f"windows-{platform.machine().lower() or 'x64'}",
            "layout": "portable",
            "main_exe": {
                "name": MAIN_EXE_NAME,
                "size": (target / MAIN_EXE_NAME).stat().st_size,
                "sha256": sha256_file(target / MAIN_EXE_NAME),
            },
            "sidecar": {
                "name": SIDECAR_NAME,
                "size": (target / SIDECAR_NAME).stat().st_size,
                "sha256": sha256_file(target / SIDECAR_NAME),
            },
            "frontend": "embedded（web/dist 内嵌进 StockClassroom.exe）",
            "agent_runtime": runtime_info,
            "superagent_bundle": superagent_info,
            "installer": (
                {
                    "name": installer.name,
                    "size": installer.stat().st_size,
                    "sha256": sha256_file(installer),
                }
                if installer is not None
                else None
            ),
            "warnings": warnings,
        }
        (target / VERSION_JSON_NAME).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        log(f"    + {VERSION_JSON_NAME}")

        (target / README_NAME).write_text(build_readme(version, build_at), encoding="utf-8")
        log(f"    + {README_NAME}")

        print_inventory(target, installer)
        if warnings:
            log("")
            for item in warnings:
                warn(item)
        log("")
        log(f"[OK] 发布产物已生成: {rel(target)}")
    except ReleaseError:
        _cleanup_partial(target)
        raise
    except Exception as exc:  # noqa: BLE001 - 组装阶段任何异常都视为发布失败
        _cleanup_partial(target)
        raise ReleaseError(f"组装失败: {exc}") from exc


def _cleanup_partial(target: Path) -> None:
    """失败不留半成品（只删 release/<本版本> 目录）。"""
    try:
        if target.is_dir() and RELEASE_ROOT in target.parents:
            shutil.rmtree(target, ignore_errors=True)
            log(f"    已清理半成品目录: {rel(target)}")
    except OSError:
        pass


# ── CLI ───────────────────────────────────────────────────────────────
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="build_release.py",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="股票教室一步式发布封装：sidecar → 前端 → Tauri → release/ 便携目录（+ 可选 NSIS 安装器）",
        epilog=(
            "示例:\n"
            "  python scripts/build_release.py --version 5.4.0 --bundle --with-agent-runtime\n"
            "  python scripts/build_release.py --version 5.4.0 --full --skip-stage   # 复用已暂存资源\n"
            "  python scripts/build_release.py --version 5.4.0 --skip-sidecar --skip-frontend --skip-tauri\n"
            "  python scripts/build_release.py --version 5.4.0 --dry-run\n"
            "\n退出码: 0 成功 / 1 失败 / 2 参数错误\n"
        ),
    )
    parser.add_argument("--version", default=None, help="发布版本号，如 5.4.0（缺省读 web/src-tauri/tauri.conf.json）")
    parser.add_argument("--skip-sidecar", action="store_true", help="跳过 PyInstaller sidecar 构建")
    parser.add_argument("--skip-frontend", action="store_true", help="跳过 npm run build")
    parser.add_argument("--skip-tauri", action="store_true", help="跳过 cargo tauri build")
    parser.add_argument("--bundle", action="store_true", help="cargo tauri build 产出 NSIS 安装器，并归档到 release/")
    parser.add_argument(
        "--with-agent-runtime",
        action="store_true",
        help=(
            "把便携 dsh 运行时（约 789MB）复制进发布目录，**并内置进 NSIS 安装包**"
            "（暂存 web/src-tauri/resources → cargo tauri build --config）；"
            "不加时安装器维持 144MB 原样"
        ),
    )
    parser.add_argument(
        "--agent-runtime-from",
        default=None,
        help=f"agent 运行时来源目录（缺省 {rel(AGENT_RUNTIME_DEFAULT)}）",
    )
    parser.add_argument(
        "--with-superagent",
        action="store_true",
        help="把 dsh-superagent 插件包复制进发布目录（公司 AI 能力所需；--with-agent-runtime 时默认包含）",
    )
    parser.add_argument(
        "--superagent-bundle",
        default=None,
        help=f"dsh-superagent 来源目录（缺省 {SUPERAGENT_DEFAULT}）",
    )
    parser.add_argument(
        "--full",
        action="store_true",
        help="便捷开关：等价 --bundle --with-agent-runtime（重型步骤仍由 --skip-* 控制）",
    )
    parser.add_argument(
        "--skip-stage",
        action="store_true",
        help=(
            "跳过 web/src-tauri/resources 暂存（调试用：复用上次结果，不重复复制 ~900MB；"
            "暂存目录不存在时会报错）"
        ),
    )
    parser.add_argument(
        "--stage-symlinks",
        choices=("preserve", "materialize"),
        default="materialize",
        help=(
            "安装版内置 dsh-superagent 时 pnpm 目录符号链接的处理（缺省 materialize）："
            "materialize=展开成真实目录，NSIS 才能装进去；"
            "preserve=保留符号链接（与便携目录一致，但 Tauri 资源遍历会丢掉它们，装完插件加载失败）"
        ),
    )
    parser.add_argument("--dry-run", action="store_true", help="只打印计划与命令，不执行、不写盘")
    return parser


def main(argv: list[str] | None = None) -> int:
    configure_console()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.full:
        args.bundle = True
        args.with_agent_runtime = True
    if args.with_agent_runtime and not args.with_superagent:
        # 带运行时基本等于"公司 AI 可用"，默认把插件一起带上；显式想省体积可设 --with-agent-runtime 后手动不放。
        args.with_superagent = True

    version = (args.version or read_json_version(TAURI_CONF) or "").strip()
    if not version:
        parser.error("无法确定版本号：请传 --version，或让 tauri.conf.json 可解析")

    warnings: list[str] = []
    log("=" * 68)
    log(f"股票教室发布封装  version={version}")
    log(f"仓库: {REPO_ROOT}")
    log(f"模式: {'dry-run' if args.dry_run else '执行'}"
        f"{'，NSIS 安装器' if args.bundle else '，仅 exe'}"
        f"{'，含 agent-runtime（便携目录 + 安装版内置）' if args.with_agent_runtime else ''}"
        f"{'，含 dsh-superagent' if args.with_superagent else ''}")
    if args.with_agent_runtime:
        log(f"暂存: {rel(STAGE_RESOURCES_DIR)}（symlinks={args.stage_symlinks}）"
            f" → --config {rel(TAURI_RESOURCES_CONF)}")
    log("=" * 68)

    try:
        check_version_consistency(version, warnings)
        step_sidecar(args)
        step_frontend(args)
        step_tauri(args, warnings)
        step_assemble(args, version, warnings)
    except ReleaseError as exc:
        log("")
        log(f"[FAIL] {exc}")
        return 1
    except KeyboardInterrupt:
        log("")
        log("[FAIL] 用户中断")
        return 1

    log("")
    log(f"[DONE] 股票教室 {version} 发布封装完成")
    return 0


if __name__ == "__main__":
    sys.exit(main())
