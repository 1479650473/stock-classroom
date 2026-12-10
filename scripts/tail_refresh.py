# -*- coding: utf-8 -*-
"""tail_refresh.py — 收盘后数据终版复核（21:45 定时器 + 手工可跑）。

背景（2026-11-06/07 实测）：
- update_daily 17:00 起跑，K线步骤 17:24、ETF 步骤 17:49 时行情源当天日线尚未发布（源晚间才更新），
  尾盘步骤只拿到 T-1；若任务又被 0xC000013A 终止，则整日数据缺失。
- update_daily 的校验只看「最大日期」，不校验「同日行数」，所以 11-06 缺 303 只股票/1668 只 ETF
  时仍显示「K线最新=20261106 ✓」。

本脚本做三件事：
1. 用最近交易日跑 `repair_day`（幂等：只补缺失代码，补齐即快速退出）
2. 跑 `etf_flow_sync`（ETF 日快照 + 宽基分类 + 申赎口径净流入累积）
3. 覆盖率校验：K线当日行数 vs 上一交易日（差异 >1% 报警），ETF 当日覆盖率（<90% 报警）
   —— 校验失败返回 1，由任务/看门狗告警。
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KLINE = os.path.join(ROOT, "data", "kline.db")
PY = os.path.join(ROOT, ".update-venv", "Scripts", "python.exe")
LOGDIR = os.path.join(ROOT, "data", "logs")
TAG = datetime.now().strftime("%Y%m%d")


def log(msg: str):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        with open(os.path.join(LOGDIR, "tail_refresh.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        # 计划任务里偶发 PermissionError（文件被 bat 重定向句柄占用等）——不能让日志失败阻断复核
        pass


def latest_trade_date() -> str:
    con = sqlite3.connect(f"file:{os.path.abspath(KLINE).replace(os.sep, '/')}?mode=ro", uri=True, timeout=60)
    try:
        row = con.execute("SELECT MAX(date) FROM trade_day WHERE is_good=1 AND date<=?",
                          (datetime.now().strftime("%Y%m%d"),)).fetchone()
        return str(row[0]) if row and row[0] else ""
    finally:
        con.close()


def coverage(date: str) -> dict:
    con = sqlite3.connect(f"file:{os.path.abspath(KLINE).replace(os.sep, '/')}?mode=ro", uri=True, timeout=60)
    try:
        y = date[:4]
        prev = con.execute("SELECT MAX(date) FROM trade_day WHERE date<?", (date,)).fetchone()[0]
        n_today = con.execute(f"SELECT COUNT(*) FROM kline_{y} WHERE date=?", (date,)).fetchone()[0]
        n_prev = con.execute(f"SELECT COUNT(*) FROM kline_{y} WHERE date=?", (prev,)).fetchone()[0]
        etf_today = con.execute("SELECT COUNT(*) FROM etf_daily WHERE date=?", (date,)).fetchone()[0]
        etf_prev = con.execute("SELECT COUNT(*) FROM etf_daily WHERE date=?", (prev,)).fetchone()[0]
        return {"date": date, "prev": prev, "kline": n_today, "kline_prev": n_prev,
                "etf": etf_today, "etf_prev": etf_prev}
    finally:
        con.close()


def main() -> int:
    date = latest_trade_date()
    if not date:
        log("!! 无法确定最近交易日")
        return 1
    log(f"══ tail_refresh 开始：最近交易日 {date} ══")
    rc = 0

    # 1) 补缺失股票/ETF（幂等）
    try:
        _rr = subprocess.run([PY, "-u", os.path.join(ROOT, "scripts", "repair_day.py"),
                              "--date", date, "--scope", "all", "--workers", "8", "--budget", "1200"],
                             cwd=ROOT, timeout=2700, check=False)
        if _rr.returncode:
            log(f"!! repair_day rc={_rr.returncode}")
            globals()["LAST_REPAIR_RC"] = _rr.returncode
    except Exception as e:  # noqa: BLE001
        log(f"!! repair_day 异常: {type(e).__name__}: {str(e)[:160]}")

    # 1.5) 资金流补漏（2026-11-08 task-9 接入 fill 链路）
    #   update_daily 的 ⑬ 步若因管线被中断而整段缺失，`repair_day` **只补股票/ETF K线、不补资金流**
    #   → 历史上就出现过 fund_flow_daily 连续 0 行（FF 信号降级）。这里显式补
    #   "落后于最新交易日"的股票；`--stale` 只选落后者，正常日 = 0 只、秒退。
    try:
        _rf = subprocess.run([PY, "-u", os.path.join(ROOT, "scripts", "fill_fund_flow_missing.py"),
                              "--stale", "--interval", "0.5", "--budget", "900"],
                             cwd=ROOT, timeout=1200, check=False)
        if _rf.returncode != 0:
            log(f"!! 资金流补漏未完成 rc={_rf.returncode}（仍有失败或预算用尽，下次继续）")
            rc = 1
    except Exception as e:  # noqa: BLE001
        log(f"!! 资金流补漏异常: {type(e).__name__}: {str(e)[:160]}")
        rc = 1

    # 2) ETF 快照 + 资金流
    try:
        subprocess.run([PY, "-u", os.path.join(ROOT, "scripts", "etf_flow_sync.py"), "--mode", "daily"],
                       cwd=ROOT, timeout=600, check=False)
    except Exception as e:  # noqa: BLE001
        log(f"!! etf_flow_sync 异常: {type(e).__name__}: {str(e)[:160]}")
    # 3) 覆盖率校验
    try:
        c = coverage(date)
        log(f"覆盖率: K线 {c['kline']} 行（上一交易日 {c['kline_prev']}）| ETF {c['etf']} 只（上一交易日 {c['etf_prev']}）")
        if c["kline_prev"] and c["kline"] < c["kline_prev"] * 0.99:
            log(f"!! K线覆盖率不足: {c['kline']}/{c['kline_prev']}（{c['kline']/max(c['kline_prev'],1):.1%}）")
            rc = 1
        if c["etf_prev"] and c["etf"] < c["etf_prev"] * 0.90:
            log(f"!! ETF 覆盖率不足: {c['etf']}/{c['etf_prev']}（{c['etf']/max(c['etf_prev'],1):.1%}）")
            rc = 1
    except Exception as e:  # noqa: BLE001
        log(f"!! 覆盖率校验异常: {type(e).__name__}: {str(e)[:160]}")
        rc = 1

    # 4) 统一数据新鲜度断言（2026-11-14 task-9 接入，每日跑）
    #    上面只校验 K线/ETF 当日行数；`check_freshness.py` 覆盖全部关键表的三层断言
    #    （日期 / 表行数 / 关键字段），并检测幽灵日期与轮换型表，FAIL 时 exit 1。
    try:
        _fk = subprocess.run([PY, "-u", os.path.join(ROOT, "scripts", "check_freshness.py"), "--quiet"],
                             cwd=ROOT, timeout=300, check=False)
        if _fk.returncode != 0:
            log("!! 数据新鲜度断言未通过（明细见上）→ rc=1，须修复后再供下游使用")
            rc = 1
        else:
            log("数据新鲜度断言: 通过")
    except Exception as e:  # noqa: BLE001
        log(f"!! 新鲜度断言异常: {type(e).__name__}: {str(e)[:160]}")
        rc = 1

    rc = max(rc, globals().get("LAST_REPAIR_RC", 0))
    log(f"══ tail_refresh 结束 rc={rc} ══")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
