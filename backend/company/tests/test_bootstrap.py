"""公司库首启初始化（bootstrap）与 Flask 启动自动初始化的测试。"""

from __future__ import annotations

import os
import tempfile
from decimal import Decimal
import unittest
from pathlib import Path

from backend.company import AuditLog, CompanyDB, PaperAccount
from backend.company.bootstrap import CHARTER_BOOKS, default_path, ensure_company


class CompanyBootstrapTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="company-bootstrap-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db_path = self.root / "company.db"

    def test_first_run_creates_three_books_and_paper_accounts(self) -> None:
        summary = ensure_company(self.db_path)
        self.assertEqual(sorted(summary["created"]), ["alpha-live", "alpha-paper", "alpha-shadow"])
        self.assertEqual(sorted(summary["accounts"]), ["alpha-paper", "alpha-shadow"])
        db = CompanyDB(self.db_path)
        try:
            states = {item["book"]: item["state"] for item in db.list_books()}
            self.assertEqual(states, {"alpha-paper": "paper", "alpha-shadow": "shadow", "alpha-live": "live"})
            paper = PaperAccount(db, emit_events=False)
            self.assertIsNotNone(paper.get_account("alpha-paper"))
            self.assertIsNotNone(paper.get_account("alpha-shadow"))
            self.assertIsNone(paper.get_account("alpha-live"), "live 簿不建纸面资金账户")
        finally:
            db.close()

    def test_second_run_is_idempotent(self) -> None:
        first = ensure_company(self.db_path)
        second = ensure_company(self.db_path)
        self.assertEqual(second["created"], [])
        self.assertEqual(second["accounts"], [])
        self.assertEqual(sorted(second["existing"]), ["alpha-live", "alpha-paper", "alpha-shadow"])
        self.assertEqual(first["books"], second["books"])

    def test_fills_missing_books_without_overwriting_existing(self) -> None:
        db = CompanyDB(self.db_path)
        try:
            db.register_book("alpha-paper", state="paper", name="已有纸面簿", capital="123456")
        finally:
            db.close()
        summary = ensure_company(self.db_path)
        self.assertEqual(sorted(summary["created"]), ["alpha-live", "alpha-shadow"])
        self.assertEqual(summary["existing"], ["alpha-paper"])
        db = CompanyDB(self.db_path)
        try:
            book = db.get_book("alpha-paper")
            self.assertEqual(book["name"], "已有纸面簿")
            self.assertEqual(Decimal(str(book["capital"])), Decimal("123456"))
        finally:
            db.close()

    def test_audit_records_initialization(self) -> None:
        ensure_company(self.db_path, actor="tester")
        db = CompanyDB(self.db_path)
        try:
            actions = [entry.action for entry in AuditLog(db).list(limit=100)]
            self.assertIn("book_registered", actions)
            self.assertIn("account_opened", actions)
        finally:
            db.close()

    def test_default_path_prefers_company_db_then_data_dir(self) -> None:
        previous = {name: os.environ.get(name) for name in ("SC_COMPANY_DB", "SC_DATA_DIR")}
        self.addCleanup(self._restore_env, previous)
        os.environ.pop("SC_COMPANY_DB", None)
        os.environ["SC_DATA_DIR"] = str(self.root / "data-root")
        self.assertEqual(default_path(), self.root / "data-root" / "company.db")
        os.environ["SC_COMPANY_DB"] = str(self.root / "explicit.db")
        self.assertEqual(default_path(), self.root / "explicit.db")

    @staticmethod
    def _restore_env(previous: dict[str, str | None]) -> None:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def test_charter_books_have_limits(self) -> None:
        for spec in CHARTER_BOOKS:
            self.assertIn(spec["state"], {"paper", "shadow", "live"})
            self.assertEqual(set(spec["limits"]), {"maxDrawdown", "maxExposure", "maxSingleWeight", "maxDailyTurnover"})


class StartupAutoInitTests(unittest.TestCase):
    """桌面壳 SC_COMPANY_AUTO_INIT=1 时，create_app 在启动阶段初始化公司库。"""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="company-autoinit-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db_path = self.root / "company.db"
        self.previous = {name: os.environ.get(name) for name in ("SC_COMPANY_DB", "SC_COMPANY_AUTO_INIT")}
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        for name, value in self.previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def test_auto_init_creates_database_at_startup(self) -> None:
        os.environ["SC_COMPANY_DB"] = str(self.db_path)
        os.environ["SC_COMPANY_AUTO_INIT"] = "1"
        from backend.api.server import create_app

        create_app()
        self.assertTrue(self.db_path.is_file())
        db = CompanyDB(self.db_path)
        try:
            self.assertEqual(len(db.list_books()), 3)
        finally:
            db.close()

    def test_auto_init_off_by_default(self) -> None:
        os.environ.pop("SC_COMPANY_AUTO_INIT", None)
        os.environ["SC_COMPANY_DB"] = str(self.db_path)
        from backend.api.server import create_app

        create_app()
        self.assertFalse(self.db_path.exists(), "未开启自动初始化时不得在启动阶段建库")


if __name__ == "__main__":
    unittest.main()
