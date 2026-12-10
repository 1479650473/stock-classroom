# -*- coding: utf-8 -*-
"""工程变更提案的审核/应用/回滚测试（临时 git 仓库）。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from backend.native_harness.changes import ChangeError, ChangeStore

DIFF = (
    "diff --git a/sample.txt b/sample.txt\n"
    "--- a/sample.txt\n"
    "+++ b/sample.txt\n"
    "@@ -1,5 +1,5 @@\n"
    "-old\n"
    "+new\n"
    " line2\n"
    " line3\n"
    " line4\n"
    " line5\n"
)
SAMPLE = "old\nline2\nline3\nline4\nline5\n"
SAMPLE_NEW = "new\nline2\nline3\nline4\nline5\n"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )


class ChangeStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="harness-changes-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "repo"
        self.root.mkdir()
        _git(self.root, "init")
        _git(self.root, "config", "user.email", "test@example.com")
        _git(self.root, "config", "user.name", "test")
        (self.root / "sample.txt").write_text(SAMPLE, encoding="utf-8")
        _git(self.root, "add", "sample.txt")
        _git(self.root, "commit", "-m", "init")
        self.changes = Path(self.temp.name) / "changes"
        self.store = ChangeStore(
            root=self.root,
            changes_dir=self.changes,
            test_command=[sys.executable, "-c", "pass"],
        )

    def _propose(self, diff: str = DIFF, change_id: str = "change-test") -> None:
        record = {
            "id": change_id,
            "title": "test change",
            "summary": "test",
            "diff": diff,
            "status": "proposed",
            "created_at": "2026-01-01T00:00:00Z",
        }
        (self.changes).mkdir(parents=True, exist_ok=True)
        (self.changes / f"{change_id}.json").write_text(
            json.dumps(record), encoding="utf-8"
        )

    def test_apply_then_rollback(self) -> None:
        self._propose()
        applied = self.store.apply("change-test")
        self.assertEqual(applied["status"], "applied")
        self.assertEqual((self.root / "sample.txt").read_text(encoding="utf-8"), SAMPLE_NEW)

        rolled = self.store.rollback("change-test")
        self.assertEqual(rolled["status"], "rolled_back")
        self.assertEqual((self.root / "sample.txt").read_text(encoding="utf-8"), SAMPLE)

    def test_reject_does_not_touch_repo(self) -> None:
        self._propose()
        rejected = self.store.reject("change-test")
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual((self.root / "sample.txt").read_text(encoding="utf-8"), SAMPLE)

    def test_failed_test_rolls_back(self) -> None:
        self._propose()
        store = ChangeStore(
            root=self.root,
            changes_dir=self.changes,
            test_command=[sys.executable, "-c", "raise SystemExit(1)"],
        )
        with self.assertRaises(ChangeError):
            store.apply("change-test")
        self.assertEqual((self.root / "sample.txt").read_text(encoding="utf-8"), SAMPLE)
        self.assertEqual(self.store.get("change-test")["status"], "failed")

    def test_denied_path_is_rejected(self) -> None:
        bad = DIFF.replace("a/sample.txt", "a/.git/config").replace(
            "b/sample.txt", "b/.git/config"
        )
        self._propose(bad)
        with self.assertRaises(ChangeError):
            self.store.apply("change-test")

    def test_missing_change_is_404_like(self) -> None:
        self.assertIsNone(self.store.get("change-nope"))
        with self.assertRaises(ChangeError):
            self.store.apply("change-nope")


if __name__ == "__main__":
    unittest.main()
