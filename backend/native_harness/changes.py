# -*- coding: utf-8 -*-
"""工程部的变更提案：审核、应用、回滚。

引擎的 ``change_propose`` 工具只把 unified diff 写入
``<state>/changes/<id>.json``；本模块负责在**人审批后**把它应用到
stock-classroom 仓库，并在失败时回滚。引擎本身不直接改仓库。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DIR = REPO_ROOT / "data" / "harness" / "changes"
DENY_PREFIXES = (
    ".git/",
    "data/",
    "node_modules/",
    "backend/cache/",
    "backend/output/",
    ".env",
    "credentials",
)
MAX_DIFF_CHARS = 60_000


class ChangeError(RuntimeError):
    """变更无法应用/回滚（消息安全，不含文件内容）。"""


@dataclass
class ChangeRecord:
    id: str
    title: str
    summary: str
    diff: str
    status: str
    created_at: str
    applied_at: str | None = None
    rolled_back_at: str | None = None
    error: str | None = None
    files: list[str] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "summary": self.summary,
            "diff": self.diff,
            "status": self.status,
            "created_at": self.created_at,
            "applied_at": self.applied_at,
            "rolled_back_at": self.rolled_back_at,
            "error": self.error,
            "files": self.files or [],
        }


def _parse_diff_paths(diff: str) -> list[str]:
    paths: list[str] = []
    for line in diff.splitlines():
        if line.startswith("+++ b/") or line.startswith("--- a/"):
            raw = line[6:].strip()
            if raw == "/dev/null":
                continue
            path = raw.replace("\\", "/")
            if path.startswith("/") or ".." in path.split("/"):
                raise ChangeError("diff 包含非法路径")
            if any(path == prefix.rstrip("/") or path.startswith(prefix) for prefix in DENY_PREFIXES):
                raise ChangeError("diff 涉及受保护路径")
            if path not in paths:
                paths.append(path)
    if not paths:
        raise ChangeError("diff 没有可识别的文件路径")
    return paths


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


class ChangeStore:
    def __init__(
        self,
        root: Path | None = None,
        changes_dir: Path | None = None,
        *,
        test_command: Sequence[str] | None = None,
    ) -> None:
        self.root = Path(root).resolve() if root is not None else REPO_ROOT
        self.dir = Path(changes_dir) if changes_dir is not None else DEFAULT_DIR
        self.test_command = list(test_command) if test_command is not None else [
            sys.executable,
            "-m",
            "compileall",
            "-q",
            "backend",
        ]

    def _path(self, change_id: str) -> Path:
        if not change_id or any(ch in change_id for ch in "/\\..") or len(change_id) > 128:
            raise ChangeError("change_id 不合法")
        return self.dir / f"{change_id}.json"

    def _load(self, change_id: str) -> ChangeRecord:
        path = self._path(change_id)
        if not path.is_file():
            raise ChangeError("变更提案不存在")
        data = json.loads(path.read_text(encoding="utf-8"))
        return ChangeRecord(
            id=str(data.get("id") or change_id),
            title=str(data.get("title") or ""),
            summary=str(data.get("summary") or ""),
            diff=str(data.get("diff") or ""),
            status=str(data.get("status") or "proposed"),
            created_at=str(data.get("created_at") or ""),
            applied_at=data.get("applied_at"),
            rolled_back_at=data.get("rolled_back_at"),
            error=data.get("error"),
            files=list(data.get("files") or []),
        )

    def _save(self, record: ChangeRecord) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        temporary = self._path(record.id).with_suffix(".tmp")
        temporary.write_text(
            json.dumps(record.as_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, self._path(record.id))

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        if not self.dir.is_dir():
            return []
        records: list[ChangeRecord] = []
        for path in sorted(self.dir.glob("*.json"), key=lambda item: item.stat().st_mtime, reverse=True):
            try:
                records.append(self._load(path.stem))
            except (ChangeError, json.JSONDecodeError, OSError):
                continue
            if len(records) >= limit:
                break
        return [record.as_dict() for record in records]

    def get(self, change_id: str) -> dict[str, Any] | None:
        try:
            return self._load(change_id).as_dict()
        except ChangeError:
            return None

    def reject(self, change_id: str) -> dict[str, Any]:
        record = self._load(change_id)
        if record.status != "proposed":
            raise ChangeError("只有 proposed 状态可以拒绝")
        record.status = "rejected"
        self._save(record)
        return record.as_dict()

    def apply(self, change_id: str) -> dict[str, Any]:
        record = self._load(change_id)
        if record.status not in {"proposed"}:
            raise ChangeError("只有 proposed 状态可以应用")
        if len(record.diff) > MAX_DIFF_CHARS:
            raise ChangeError("diff 过大")
        files = _parse_diff_paths(record.diff)
        patch_file: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", suffix=".patch", delete=False, newline=""
            ) as handle:
                handle.write(record.diff)
                patch_file = Path(handle.name)
            # 默认先在临时 worktree 中验证（改主工作区之前先跑测试）。
            # SC_HARNESS_CHANGE_WORKTREE=0 可退回就地应用（仅调试用）。
            if os.environ.get("SC_HARNESS_CHANGE_WORKTREE", "1") != "0":
                self._apply_with_worktree(patch_file)
            else:
                self._apply_in_place(patch_file)
        except ChangeError as exc:
            record.status = "failed"
            record.error = str(exc)
            self._save(record)
            raise
        finally:
            if patch_file is not None:
                try:
                    patch_file.unlink()
                except OSError:
                    pass
        record.status = "applied"
        record.applied_at = _now()
        record.files = files
        record.error = None
        self._save(record)
        return record.as_dict()

    def _apply_in_place(self, patch_file: Path) -> None:
        self._git(["apply", "--check", str(patch_file)])
        self._git(["apply", str(patch_file)])
        try:
            self._run_tests(self.root)
        except ChangeError:
            self._rollback_patch(patch_file)
            raise ChangeError("变更后测试失败，已自动回滚") from None

    def _apply_with_worktree(self, patch_file: Path) -> None:
        parent = Path(tempfile.mkdtemp(prefix="harness-change-wt-"))
        worktree = parent / "repo"
        try:
            self._git(["worktree", "add", "--detach", str(worktree), "HEAD"])
            self._git(["apply", "--check", str(patch_file)], cwd=worktree)
            self._git(["apply", str(patch_file)], cwd=worktree)
            self._run_tests(worktree)
            # worktree 验证通过后才触碰主工作区；若主工作区不干净，
            # git apply --check 会失败，主工作区不会被修改。
            self._git(["apply", "--check", str(patch_file)])
            self._git(["apply", str(patch_file)])
        finally:
            try:
                self._git(["worktree", "remove", "--force", str(worktree)])
            except ChangeError:
                pass
            shutil.rmtree(parent, ignore_errors=True)

    def _run_tests(self, cwd: Path) -> None:
        try:
            done = subprocess.run(
                self.test_command,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ChangeError(f"测试不可执行：{type(exc).__name__}") from None
        if done.returncode != 0:
            raise ChangeError("变更后测试失败（未修改主工作区）")

    def rollback(self, change_id: str) -> dict[str, Any]:
        record = self._load(change_id)
        if record.status != "applied":
            raise ChangeError("只有 applied 状态可以回滚")
        patch_file: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", suffix=".patch", delete=False, newline=""
            ) as handle:
                handle.write(record.diff)
                patch_file = Path(handle.name)
            self._rollback_patch(patch_file)
        finally:
            if patch_file is not None:
                try:
                    patch_file.unlink()
                except OSError:
                    pass
        record.status = "rolled_back"
        record.rolled_back_at = _now()
        self._save(record)
        return record.as_dict()

    def _rollback_patch(self, patch_file: Path) -> None:
        try:
            self._git(["apply", "-R", str(patch_file)])
        except ChangeError:
            raise ChangeError("回滚失败：工作区可能已被其他修改干扰") from None

    def _git(self, args: list[str], cwd: Path | None = None) -> str:
        try:
            done = subprocess.run(
                ["git", *args],
                cwd=str(cwd if cwd is not None else self.root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ChangeError(f"git 不可用：{type(exc).__name__}") from None
        if done.returncode != 0:
            raise ChangeError("git 操作失败")
        return done.stdout
