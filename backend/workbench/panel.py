# -*- coding: utf-8 -*-
"""数据层：从主库读取 → 冻结为归档 → 离线重放。

协议 §3：
  · 一次正式运行必须绑定 snapshot，且**实际用到的输入切片必须归档**。
  · 在禁止联网、禁止读主库的条件下，能仅凭归档重放。
  · 内容指纹按内容计算，不允许只记 mtime。

本模块只读 DB（`mode=ro`），不写主库。
"""
from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field

from . import util
from .engine import MarketData
from .models import Bar, TargetPortfolio

SCHEMA_VERSION = "wb-inputs-v0"
REQUIRED_ARCHIVE_FILES = (
    "bars.csv", "calendar.csv", "meta.json", "schedule.json",
    "corporate_actions.csv", "suspended.csv", "st.csv", "listed.csv",
)


class PanelError(ValueError):
    pass


@dataclass
class PanelInputs:
    bars: list = field(default_factory=list)
    calendar: list = field(default_factory=list)
    universe: list = field(default_factory=list)
    suspended: list = field(default_factory=list)   # [(code, date)]
    is_st: list = field(default_factory=list)       # [(code, date)]
    bad_days: list = field(default_factory=list)    # 残日（is_good=0）
    listed_date: dict = field(default_factory=dict)
    corporate_actions: list = field(default_factory=list)
    schedule: list = field(default_factory=list)     # [TargetPortfolio]
    source: dict = field(default_factory=dict)      # 来源与指纹

    def market_data(self) -> MarketData:
        return MarketData(self.bars, self.calendar, universe=self.universe,
                          suspended=set(self.suspended), is_st=set(self.is_st),
                          bad_days=set(self.bad_days), listed_date=self.listed_date)


# ══════════════════════════════════════════════════════════════════
# 1. 从主库读取
# ══════════════════════════════════════════════════════════════════
def connect_ro(db_path: str) -> sqlite3.Connection:
    if not os.path.exists(db_path):
        raise PanelError(f"数据库不存在：{db_path}")
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)


def load_calendar(con, start: int, end: int,
                  require_good: bool = True) -> tuple[list, list]:
    """返回 (交易日列表, 残日列表)。trade_day 仅 2016 起，缺失时回退到行情并集。"""
    rows = con.execute(
        "SELECT date, is_good FROM trade_day WHERE date BETWEEN ? AND ? ORDER BY date",
        (int(start), int(end))).fetchall()
    if not rows:
        rows = con.execute(
            "SELECT DISTINCT date FROM kline_daily WHERE date BETWEEN ? AND ? ORDER BY date",
            (int(start), int(end))).fetchall()
        rows = [(int(d), 1) for (d,) in rows]
    days = [int(d) for d, g in rows if (int(g) == 1 or not require_good)]
    bad = [int(d) for d, g in rows if int(g) != 1]
    return days, bad


def load_bars(con, codes: list, start: int, end: int) -> list:
    """从未复权表读 bar（D1-A）。"""
    codes = [str(c).zfill(6) for c in codes]
    if not codes:
        return []
    marks = ",".join("?" * len(codes))
    rows = con.execute(
        f"SELECT code, date, open, high, low, close, volume FROM kline_unadj "
        f"WHERE code IN ({marks}) AND date BETWEEN ? AND ? ORDER BY code, date",
        (*codes, int(start), int(end))).fetchall()
    out = []
    for code, date, o, h, l, c, v in rows:
        if None in (o, h, l, c):
            continue
        out.append(Bar(code=str(code), date=int(date), open=float(o), high=float(h),
                       low=float(l), close=float(c), volume=float(v or 0.0)))
    return out


def load_suspended(con, codes: list, start: int, end: int) -> list:
    """停牌区间 → [(code, date)]（按交易日展开）。"""
    codes = [str(c).zfill(6) for c in codes]
    if not codes:
        return []
    marks = ",".join("?" * len(codes))
    rows = con.execute(
        f"SELECT code, start_date, end_date FROM suspend_history "
        f"WHERE code IN ({marks}) AND end_date >= ? AND start_date <= ?",
        (*codes, int(start), int(end))).fetchall()
    days = [r[0] for r in con.execute(
        "SELECT date FROM trade_day WHERE date BETWEEN ? AND ? ORDER BY date",
        (int(start), int(end))).fetchall()]
    out = []
    for code, s, e in rows:
        s, e = int(s or 0), int(e or 99999999)
        for d in days:
            if s <= d <= e:
                out.append((str(code).zfill(6), d))
    return out


def load_st(con, codes: list, start: int, end: int) -> list:
    codes = [str(c).zfill(6) for c in codes]
    if not codes:
        return []
    marks = ",".join("?" * len(codes))
    rows = con.execute(
        f"SELECT code, start_date, end_date FROM st_history "
        f"WHERE code IN ({marks}) AND end_date >= ? AND start_date <= ?",
        (*codes, int(start), int(end))).fetchall()
    days = [r[0] for r in con.execute(
        "SELECT date FROM trade_day WHERE date BETWEEN ? AND ? ORDER BY date",
        (int(start), int(end))).fetchall()]
    out = []
    for code, s, e in rows:
        s, e = int(s or 0), int(e or 99999999)
        for d in days:
            if s <= d <= e:
                out.append((str(code).zfill(6), d))
    return out


def load_listed_date(con, codes: list) -> dict:
    codes = [str(c).zfill(6) for c in codes]
    if not codes:
        return {}
    marks = ",".join("?" * len(codes))
    out = {}
    for code, ld in con.execute(
            f"SELECT code, listed_date FROM stock_list WHERE code IN ({marks})", codes):
        if ld:
            try:
                out[str(code).zfill(6)] = int(str(ld).replace("-", "")[:8])
            except (TypeError, ValueError):
                pass
    return out


def load_corporate_actions(con, codes: list, start: int, end: int) -> list:
    """公司行动（D1-A）。单位假设：dividend_per_share=元/股、per_share_bonus=股/股。"""
    codes = [str(c).zfill(6) for c in codes]
    if not codes:
        return []
    marks = ",".join("?" * len(codes))
    rows = con.execute(
        f"SELECT code, ex_date, dividend_per_share, per_share_bonus, allotment_ratio, src "
        f"FROM adj_event_best WHERE code IN ({marks}) AND ex_date BETWEEN ? AND ? "
        f"ORDER BY code, ex_date", (*codes, int(start), int(end))).fetchall()
    out = []
    for code, ex, dps, psb, allot, src in rows:
        out.append({"code": str(code).zfill(6), "ex_date": int(ex),
                    "dividend_per_share": float(dps or 0.0),
                    "per_share_bonus": float(psb or 0.0),
                    "allotment_ratio": float(allot or 0.0), "src": src})
    return out


def db_fingerprint(db_path: str, codes: list, start: int, end: int,
                   con=None) -> dict:
    """内容指纹：输入切片级别（可复现）+ 表级概览（可追溯）。"""
    own = con is None
    con = con or connect_ro(db_path)
    try:
        codes_l = [str(c).zfill(6) for c in codes]
        marks = ",".join("?" * len(codes_l)) or "''"
        fp = {"schema": SCHEMA_VERSION, "db_path": os.path.basename(db_path),
              "tables": {}}
        for tbl, cond in (("kline_unadj", f"code IN ({marks}) AND date BETWEEN ? AND ?"),
                          ("suspend_history", f"code IN ({marks}) AND end_date >= ?"),
                          ("st_history", f"code IN ({marks}) AND end_date >= ?"),
                          ("adj_event_best", f"code IN ({marks}) AND ex_date BETWEEN ? AND ?")):
            try:
                if tbl == "kline_unadj":
                    q = f"SELECT COUNT(*), MIN(date), MAX(date) FROM {tbl} WHERE {cond}"
                    args = (*codes_l, int(start), int(end))
                elif tbl == "adj_event_best":
                    q = f"SELECT COUNT(*), MIN(ex_date), MAX(ex_date) FROM {tbl} WHERE {cond}"
                    args = (*codes_l, int(start), int(end))
                else:
                    q = f"SELECT COUNT(*), MIN(start_date), MAX(start_date) FROM {tbl} WHERE {cond}"
                    args = (*codes_l, int(start))
                n, mn, mx = con.execute(q, args).fetchone()
                fp["tables"][tbl] = {"rows": int(n or 0), "min_date": mn, "max_date": mx}
            except sqlite3.Error as e:
                fp["tables"][tbl] = {"error": str(e)}
        fp["db_size"] = os.path.getsize(db_path)
        return fp
    finally:
        if own:
            con.close()


def from_db(db_path: str, codes: list, start: int, end: int,
            schedule: list | None = None, universe: list | None = None) -> PanelInputs:
    """从主库构建输入（唯一数据入口）。"""
    con = connect_ro(db_path)
    try:
        cal, bad = load_calendar(con, start, end)
        uni = sorted({str(c).zfill(6) for c in (universe or codes)})
        bars = load_bars(con, uni, start, end)
        if not bars:
            raise PanelError("区间内无行情（检查代码/日期/未复权表覆盖）")
        fp = db_fingerprint(db_path, uni, start, end, con=con)
        present = sorted({b.code for b in bars})
        inputs = PanelInputs(
            bars=bars, calendar=cal, universe=present,
            suspended=load_suspended(con, present, start, end),
            is_st=load_st(con, present, start, end),
            bad_days=bad, listed_date=load_listed_date(con, present),
            corporate_actions=load_corporate_actions(con, present, start, end),
            schedule=list(schedule or []),
            source={"db": fp, "requested_codes": uni, "present_codes": present})
        return inputs
    finally:
        con.close()


# ══════════════════════════════════════════════════════════════════
# 2. 归档（冻结输入）
# ══════════════════════════════════════════════════════════════════
def to_archive(inputs: PanelInputs, run_dir: str) -> dict:
    """把输入写成归档文件，返回 {相对路径: sha256}。"""
    d = os.path.join(run_dir, "inputs")
    os.makedirs(d, exist_ok=True)
    files = {}

    def _p(name: str) -> str:
        return os.path.join(d, name)

    rows = [{"code": b.code, "date": b.date, "open": b.open, "high": b.high,
             "low": b.low, "close": b.close, "volume": b.volume} for b in inputs.bars]
    files["inputs/bars.csv"] = util.write_csv(
        _p("bars.csv"), rows, ["code", "date", "open", "high", "low", "close", "volume"])
    files["inputs/calendar.csv"] = util.write_csv(
        _p("calendar.csv"), [{"date": x} for x in inputs.calendar], ["date"])
    files["inputs/suspended.csv"] = util.write_csv(
        _p("suspended.csv"), [{"code": c, "date": x} for c, x in inputs.suspended],
        ["code", "date"])
    files["inputs/st.csv"] = util.write_csv(
        _p("st.csv"), [{"code": c, "date": x} for c, x in inputs.is_st], ["code", "date"])
    files["inputs/listed.csv"] = util.write_csv(
        _p("listed.csv"), [{"code": c, "listed_date": v}
                           for c, v in sorted(inputs.listed_date.items())],
        ["code", "listed_date"])
    files["inputs/corporate_actions.csv"] = util.write_csv(
        _p("corporate_actions.csv"),
        [{"code": e["code"], "ex_date": e["ex_date"],
          "dividend_per_share": e.get("dividend_per_share", 0.0),
          "per_share_bonus": e.get("per_share_bonus", 0.0),
          "allotment_ratio": e.get("allotment_ratio", 0.0)} for e in inputs.corporate_actions],
        ["code", "ex_date", "dividend_per_share", "per_share_bonus", "allotment_ratio"])
    files["inputs/schedule.json"] = util.write_json(
        _p("schedule.json"),
        [{"signal_date": int(t.signal_date),
          "weights": {str(k): float(v) for k, v in sorted(t.weights.items())},
          "note": t.note} for t in inputs.schedule])
    files["inputs/meta.json"] = util.write_json(_p("meta.json"), {
        "schema": SCHEMA_VERSION,
        "universe": inputs.universe,
        "bad_days": inputs.bad_days,
        "source": inputs.source,
        "counts": {"bars": len(inputs.bars), "calendar": len(inputs.calendar),
                   "suspended": len(inputs.suspended), "st": len(inputs.is_st),
                   "corporate_actions": len(inputs.corporate_actions),
                   "schedule": len(inputs.schedule)},
    })
    files["inputs/ARCHIVE_SHA256"] = util.write_json(
        _p("ARCHIVE_SHA256"), {"digest": util.archive_digest(files), "files": files})
    return files


def from_archive(run_dir: str) -> PanelInputs:
    """仅从归档重建输入（**不读主库**，用于离线重放）。"""
    d = os.path.join(run_dir, "inputs")
    for f in REQUIRED_ARCHIVE_FILES:
        if not os.path.exists(os.path.join(d, f)):
            raise PanelError(f"归档缺失：inputs/{f}")
    meta = util.read_json(os.path.join(d, "meta.json"))
    if meta.get("schema") != SCHEMA_VERSION:
        raise PanelError(f"归档 schema 不匹配：{meta.get('schema')} != {SCHEMA_VERSION}")
    bars = [Bar(code=r["code"], date=int(r["date"]), open=float(r["open"]),
                high=float(r["high"]), low=float(r["low"]), close=float(r["close"]),
                volume=float(r.get("volume") or 0.0))
            for r in util.read_csv(os.path.join(d, "bars.csv"))]
    calendar = [int(r["date"]) for r in util.read_csv(os.path.join(d, "calendar.csv"))]
    sched = [TargetPortfolio(int(r["signal_date"]),
                             {str(k): float(v) for k, v in (r.get("weights") or {}).items()},
                             r.get("note", ""))
             for r in util.read_json(os.path.join(d, "schedule.json"))]
    return PanelInputs(
        bars=bars, calendar=calendar, universe=meta.get("universe") or [],
        suspended=[(r["code"], int(r["date"]))
                   for r in util.read_csv(os.path.join(d, "suspended.csv"))],
        is_st=[(r["code"], int(r["date"]))
               for r in util.read_csv(os.path.join(d, "st.csv"))],
        bad_days=[int(x) for x in (meta.get("bad_days") or [])],
        listed_date={r["code"]: int(r["listed_date"])
                     for r in util.read_csv(os.path.join(d, "listed.csv"))
                     if r.get("listed_date")},
        corporate_actions=[{"code": r["code"], "ex_date": int(r["ex_date"]),
                            "dividend_per_share": float(r.get("dividend_per_share") or 0),
                            "per_share_bonus": float(r.get("per_share_bonus") or 0),
                            "allotment_ratio": float(r.get("allotment_ratio") or 0)}
                           for r in util.read_csv(os.path.join(d, "corporate_actions.csv"))],
        schedule=sched, source=meta.get("source") or {})
