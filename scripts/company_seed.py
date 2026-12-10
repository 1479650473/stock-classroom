#!/usr/bin/env python
"""为公司验收/演示准备一份可审计的纸面账户状态，并发射三类公司事件。

它只写公司库（默认 data/company.db，可用 --db 指定）与 JSONL inbox，不碰行情库、不下单。

流程：
  1) 注册 paper book + 开账户（资本 1,000,000）
  2) 买入 99,000 股 @10（成交金额 990,000）→ 仓位接近满仓 → 触发 exposure 风险事件
  3) RiskEngine.evaluate_and_emit → risk-monitor.jsonl
  4) 发射一条 model-monitor 事件（IC 跌破阈值）
  5) end_of_day（收盘价 10.05）→ account-paper.jsonl（eod）

用法：
  C:\\Python314\\python.exe scripts/company_seed.py --db <path> --inbox-dir <dir>
退出码 0/1。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.company import (  # noqa: E402
    CompanyDB,
    CompanyInbox,
    PaperAccount,
    RiskEngine,
    DEFAULT_LIMITS,
)

BOOK = "alpha"
CODE = "000001"
CAPITAL = 1_000_000
QTY = 99_000
PRICE = 10
CLOSE = 10.05


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="", help="公司库路径（默认 backend.company.DEFAULT_DB_PATH）")
    parser.add_argument("--inbox-dir", default="", help="JSONL inbox 目录（默认与公司库同级的 inbox/）")
    parser.add_argument("--book", default=BOOK)
    parser.add_argument("--trade-date", default=date.today().isoformat())
    args = parser.parse_args(argv)

    db_path = Path(args.db) if args.db else None
    inbox_dir = Path(args.inbox_dir) if args.inbox_dir else (db_path.parent / "inbox" if db_path else None)
    db = CompanyDB(db_path, inbox_dir=inbox_dir)
    try:
        inbox = CompanyInbox(db)
        account = PaperAccount(db, inbox=inbox)

        limits = dict(DEFAULT_LIMITS)
        limits.update({"maxExposure": "0.9", "maxSingleWeight": "0.3", "maxDailyTurnover": "2"})
        db.register_book(args.book, state="paper", name="Alpha 纸面簿", capital=CAPITAL, limits=limits, actor="seed")
        account.open_account(args.book, CAPITAL, state="paper", name="Alpha 纸面簿", actor="seed")

        intent = account.submit_intent(args.book, CODE, "buy", QTY, PRICE, f"seed-buy-{args.trade_date}-{QTY}", "seed",
                                       note="建仓到接近满仓")
        fill = account.execute_intent(intent.intent_id, PRICE, actor="seed")
        snapshot = account.snapshot(args.book)

        risk = RiskEngine(db, paper=account, inbox=inbox)
        pairs = risk.evaluate_and_emit(args.book, actor="seed")
        events = [pair[0] for pair in pairs]
        model_seq = inbox.emit_model_event(args.book, "breach", {
            "strategy": "S-REV", "metric": "ic", "value": 0.008, "threshold": 0.02, "state": "breach",
            "detail": "20 日 IC 跌破阈值（样本外）"}, actor="seed")
        eod = account.end_of_day(args.book, args.trade_date, {CODE: CLOSE}, actor="seed")

        summary = {
            "book": args.book,
            "db": str(db.path),
            "inbox_dir": str(inbox.path_for("risk").parent),
            "intent_id": intent.intent_id,
            "fill_id": fill.fill_id,
            "snapshot": {"cash": str(snapshot.cash), "nav": str(snapshot.nav),
                         "positions": len(snapshot.positions)},
            "risk_events": [{"kind": e.kind, "level": e.level, "value": str(e.value), "limit": str(e.limit),
                             "ratio": str(e.ratio)} for e in events],
            "risk_seqs": [pair[1] for pair in pairs],
            "model_seq": model_seq,
            "eod": {"nav": str(eod.nav), "pnl": str(eod.pnl), "ret": str(eod.ret), "event_seq": eod.event_seq},
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
