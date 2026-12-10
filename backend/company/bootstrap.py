"""公司库首启初始化：让驾驶舱第一次打开就有可读内容（幂等、可重复执行）。

用法：
  首次安装 / 手动初始化：
    C:\\Python314\\python.exe -m backend.company.bootstrap
    C:\\Python314\\python.exe -m backend.company.bootstrap --db D:\\data\\company.db --print
  桌面壳首启（进程启动时执行一次，不在请求里建库）：
    SC_COMPANY_AUTO_INIT=1 python -m backend.api.server

初始化的内容（客户化宪章的"账本层"；部门/规则仍在 DSH profile 的 company 设置块）：
  · 三个资金簿：alpha-paper（纸面研究）、alpha-shadow（影子实盘）、alpha-live（实盘，限额更严）
  · paper / shadow 簿开好纸面账户（live 簿只登记，不建资金账户）
  · 每个簿的限额写进 book 表（RiskEngine 生效值 = 这里的配置 + 缺省补齐）

幂等：已存在的 book/account 不覆盖；只补缺失项。所有写操作都经 company 层审计。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import (
    DEFAULT_DB_PATH,
    AuditLog,
    CompanyDB,
    PaperAccount,
)

#: 首启写的资金簿（与 docs/agent/QUANT_COMPANY_PLAN.md 的 alpha 公司对齐）。
CHARTER_BOOKS: tuple[dict[str, Any], ...] = (
    {
        "book": "alpha-paper",
        "state": "paper",
        "name": "Alpha 研究纸面簿",
        "capital": "1000000",
        "strategies": ["S-REV"],
        "limits": {"maxDrawdown": "0.20", "maxExposure": "0.90",
                   "maxSingleWeight": "0.30", "maxDailyTurnover": "2.00"},
    },
    {
        "book": "alpha-shadow",
        "state": "shadow",
        "name": "Alpha 影子实盘簿",
        "capital": "1000000",
        "strategies": ["S-REV"],
        "limits": {"maxDrawdown": "0.20", "maxExposure": "0.95",
                   "maxSingleWeight": "0.10", "maxDailyTurnover": "1.00"},
    },
    {
        "book": "alpha-live",
        "state": "live",
        "name": "Alpha 实盘簿（人审）",
        "capital": "500000",
        "strategies": ["S-REV"],
        "limits": {"maxDrawdown": "0.15", "maxExposure": "0.90",
                   "maxSingleWeight": "0.20", "maxDailyTurnover": "1.00"},
    },
)


def ensure_company(path: str | Path | None = None, *, actor: str = "init") -> dict[str, Any]:
    """幂等初始化公司库；返回 ``{db, created, existing, accounts, audit_count}``。"""
    db = CompanyDB(default_path() if path is None else path)
    try:
        paper = PaperAccount(db, emit_events=False)
        created: list[str] = []
        existing: list[str] = []
        accounts: list[str] = []
        for spec in CHARTER_BOOKS:
            book = spec["book"]
            existing_book = db.get_book(book)
            if existing_book is None:
                db.register_book(
                    book, state=spec["state"], name=spec["name"], capital=spec["capital"],
                    strategy_ids=spec["strategies"], limits=spec["limits"], actor=actor,
                )
                created.append(book)
            else:
                existing.append(book)
            if spec["state"] in {"paper", "shadow"} and paper.get_account(book) is None:
                # 补开户时沿用已有簿名/资本，绝不因初始化改掉用户/宪章里已登记的值。
                name = (existing_book or {}).get("name") or spec["name"]
                capital = (existing_book or {}).get("capital") or spec["capital"]
                paper.open_account(book, capital, state=spec["state"],
                                   name=name, actor=actor,
                                   strategy_ids=spec["strategies"])
                accounts.append(book)
        audit = AuditLog(db).list(limit=500)
        return {
            "db": str(db.path),
            "created": created,
            "existing": existing,
            "accounts": accounts,
            "books": [item["book"] for item in db.list_books()],
            "audit_count": len(audit),
        }
    finally:
        db.close()


def default_path() -> Path:
    """公司库默认位置：``SC_COMPANY_DB`` → ``SC_DATA_DIR/company.db`` → 仓库 data/company.db。"""
    explicit = os.environ.get("SC_COMPANY_DB")
    if explicit:
        return Path(explicit)
    data_root = os.environ.get("SC_DATA_DIR")
    if data_root:
        return Path(data_root) / "company.db"
    return DEFAULT_DB_PATH


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="初始化公司库（幂等）：三资金簿 + 纸面账户 + 限额")
    parser.add_argument("--db", default="", help="公司库路径（默认 backend.company.DEFAULT_DB_PATH）")
    parser.add_argument("--actor", default="init", help="审计里的操作人")
    parser.add_argument("--print", dest="print_config", action="store_true", help="输出 JSON 摘要")
    args = parser.parse_args(argv)
    summary = ensure_company(args.db or None, actor=args.actor)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
