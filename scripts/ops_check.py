# -*- coding: utf-8 -*-
"""ops_check.py — 数据库 + 管线 一键巡检(供人工/交接后的定时任务使用).

用法:
  python scripts/ops_check.py          # 人类可读报告; 有缺口/异常时 exit=1
  python scripts/ops_check.py --json   # 机器可读(供 agent 判断)

检查项:
  1) 上次 update_daily 运行状态(marker: 时间/状态/ok/异常步骤/补全结果)
  2) 全库新鲜度: 关键表 MAX(date) vs 最近交易日(含 T+1 宽限) + 审计缺口/幽灵日期
  3) 分钟线/磁盘/DB 大小 + 是否有 update_daily 正在跑
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sqlite3
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "backend"))

DATA = os.path.join(ROOT, "data")
MARKER = os.path.join(DATA, "update_marker.json")
CAL_FILE = os.path.join(DATA, "trade_calendar.json")
KLINE_DB = os.path.join(DATA, "kline.db")
MINUTE_DB = os.path.join(DATA, "minute.db")

# (表, 日期列, 相对最近交易日的允许落后[交易日])
FRESH = [
    ("fund_flow_daily", "date", 0),
    ("lhb_daily", "trade_date", 1),
    ("margin_daily", "date", 1),
    ("limit_up", "date", 0),
    ("industry_pe", "date", 0),
    ("market_daily", "date", 0),
    ("board_daily", "date", 0),
    ("north_flow", "date", 0),
    ("high_low", "date", 0),
    ("etf_daily", "date", 1),
]


def _d8(d) -> str:
    return str(d or "").replace("-", "")[:8]


def _dash(d) -> str:
    d = _d8(d)
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) == 8 else ""


def _trading_days(cal):
    return sorted(cal or [])


def _lag_td(cal, last, ref):
    """last 相对 ref 落后几个交易日(按日历)."""
    a, b = _dash(last), _dash(ref)
    if not a or not b or a >= b:
        return 0
    if not cal:
        return 99
    return sum(1 for d in cal if a < d <= b)


def _marker_info():
    try:
        m = json.load(open(MARKER, encoding="utf-8"))
    except Exception:
        return {"exists": False}
    steps = m.get("steps") or {}
    bad = []
    for k, v in steps.items():
        if isinstance(v, dict):
            if v.get("error"):
                bad.append(f"{k}: {str(v['error'])[:80]}")
            elif isinstance(v.get("errors"), int) and v["errors"] > 0 and not v.get("updated"):
                bad.append(f"{k}: errors={v['errors']}/{v.get('total')}")
        elif isinstance(v, str) and v not in ("ok", "no_enabled", "skipped", "disabled"):
            bad.append(f"{k}: {v[:80]}")
        elif isinstance(v, list):
            fails = [e for e in v if isinstance(e, dict) and e.get("status") == "error"]
            if fails:
                bad.append(f"{k}: {len(fails)}/{len(v)} 个失败")
    return {
        "exists": True,
        "started": m.get("started"),
        "finished": m.get("finished"),
        "state": m.get("_run_state"),
        "ok": m.get("ok"),
        "skipped": m.get("skipped"),
        "elapsed": m.get("elapsed"),
        "bad_steps": bad,
        "audit": (m.get("audit") or {}).get("summary"),
        "catchup_keys": sorted((m.get("catchup") or {}).keys()) if isinstance(m.get("catchup"), dict) else [],
        "freshness": (m.get("freshness_recheck") or {}).get("summary"),
    }


def _procs():
    """返回 {update_daily: n, minute: n} (None=无法判断)."""
    try:
        w = subprocess.run(
            ["wmic", "process", "where", "name='python.exe'", "get", "ProcessId,CommandLine"],
            capture_output=True, text=True, timeout=20, errors="replace").stdout
        ds = sum(1 for ln in w.splitlines() if "update_daily" in ln)
        ms = sum(1 for ln in w.splitlines() if "rebuild_minute" in ln)
        if ds or ms or "python.exe" in w.lower():
            return {"update_daily": ds, "minute": ms}
    except Exception:
        pass
    try:
        out = subprocess.run(["tasklist", "/fi", "imagename eq python.exe", "/fo", "csv", "/nh"],
                             capture_output=True, text=True, timeout=15, errors="replace").stdout
        n = sum(1 for ln in out.splitlines() if "python" in ln.lower())
        return {"update_daily": None, "minute": None, "python_total": n}
    except Exception:
        return {"update_daily": None, "minute": None}


def _disk():
    import shutil
    try:
        t = shutil.disk_usage(DATA)
        return {"total_gb": round(t.total / 1e9, 1), "free_gb": round(t.free / 1e9, 1)}
    except Exception:
        return {}


def collect():
    now = __import__("datetime").datetime.now()
    today = now.strftime("%Y-%m-%d")
    cal = set()
    try:
        cal = set(json.load(open(CAL_FILE, encoding="utf-8")))
    except Exception:
        pass
    cal = {d for d in cal if d <= today}   # 只用到今天为止的日历

    out = {"time": now.strftime("%Y-%m-%d %H:%M"), "today": today,
           "is_trade_day": today in cal if cal else None,
           "marker": _marker_info(), "tables": {}, "problems": []}

    # 最近交易日 = kline 与日历的较小者
    kmax = ""
    try:
        c = sqlite3.connect(KLINE_DB, timeout=30)
        k = c.execute(f"SELECT MAX(date) FROM kline_{today[:4]}").fetchone()
        kmax = _d8(k[0]) if k and k[0] else ""
        out["tables"]["kline_daily"] = {"max": kmax, "allow_lag_td": 0,
                                        "lag_td": 0, "ok": bool(kmax)}
        if not kmax:
            out["problems"].append("K线为空")
        for table, col, allow in FRESH:
            try:
                r = c.execute(f"SELECT MAX({col}) FROM {table}").fetchone()
                v = _d8(r[0]) if r and r[0] else ""
            except Exception:
                v = ""
            lag = _lag_td(cal, v, kmax)
            item = {"max": v, "allow_lag_td": allow, "lag_td": lag,
                    "ok": bool(v) and lag <= allow}
            out["tables"][table] = item
            if not item["ok"]:
                out["problems"].append(f"{table} 落后 {lag} 交易日(允许 {allow}): max={v or '空'}")
        c.close()
    except Exception as e:
        out["problems"].append(f"kline.db 读取失败: {str(e)[:80]}")
    out["kline_max"] = kmax

    # 分钟线
    try:
        m = sqlite3.connect(MINUTE_DB, timeout=60)
        r = m.execute("SELECT MAX(dt) FROM kline_min5").fetchone()
        m.close()
        mm = str(r[0]) if r and r[0] else ""
        lag = _lag_td(cal, _d8(mm), kmax)
        out["minute"] = {"max": mm, "lag_td": lag, "ok": bool(mm) and lag <= 0}
        if not out["minute"]["ok"]:
            out["problems"].append(f"分钟线落后 {lag} 交易日: max={mm or '空'}")
    except Exception as e:
        out["minute"] = {"error": str(e)[:80]}
        out["problems"].append(f"分钟线读取失败: {str(e)[:80]}")

    # 审计(缺口/幽灵日期)
    try:
        from backend import catchup as cu
        a = cu.audit(cal, today, MARKER)
        out["audit"] = {"summary": cu.audit_text(a), "ref": a.get("ref"),
                        "capped": a.get("ref_capped_to_kline"),
                        "missing_total": a.get("missing_total")}
        if a.get("missing_total"):
            out["problems"].append(f"审计缺口: {cu.audit_text(a)}")
        try:
            g = cu.ghost_dates()
            out["ghost_dates"] = g or {}
            if g:
                out["problems"].append(f"幽灵日期: {g}")
        except Exception:
            out["ghost_dates"] = {}
    except Exception as e:
        out["audit"] = {"error": str(e)[:100]}
        out["problems"].append(f"审计失败: {str(e)[:80]}")

    # 进程 / 磁盘 / 库大小
    out["procs"] = _procs()
    out["disk"] = _disk()
    out["db_sizes"] = {os.path.basename(p): round(os.path.getsize(p) / 1e6, 1)
                       for p in glob.glob(os.path.join(DATA, "*.db"))}

    m_info = out["marker"]
    if m_info.get("state") == "running":
        out["problems"].append("marker 显示 update_daily 仍在 running(若进程不存在=静默死亡)")
    if m_info.get("ok") is False:
        out["problems"].append("上次 run ok=false")
    if m_info.get("bad_steps"):
        out["problems"].append("上次 run 异常步骤: " + "; ".join(m_info["bad_steps"][:4]))
    return out


def render(o) -> str:
    L = []
    L.append(f"══ ops_check {o['time']}  (交易日: {'是' if o['is_trade_day'] else '否'}) ══")
    m = o.get("marker") or {}
    if not m.get("exists"):
        L.append("!! 无 update_marker.json")
    else:
        L.append(f"上次运行: {m.get('started')} → {m.get('finished') or '未完成'} | "
                 f"state={m.get('state')} ok={m.get('ok')} skipped={m.get('skipped')} "
                 f"elapsed={m.get('elapsed')}")
        if m.get("bad_steps"):
            L.append("  异常步骤: " + "; ".join(m["bad_steps"][:6]))
        if m.get("audit"):
            L.append("  运行前审计: " + str(m["audit"]))
        if m.get("catchup_keys"):
            L.append("  补全项: " + ",".join(m["catchup_keys"]))
        if m.get("freshness"):
            L.append("  后复核: " + str(m["freshness"]))
    L.append("")
    L.append(f"最新交易日(K线): {o.get('kline_max')}")
    for t, v in (o.get("tables") or {}).items():
        flag = "OK " if v.get("ok") else "!! "
        L.append(f"  {flag}{t:16s} max={v.get('max') or '空':10s} 落后{v.get('lag_td')}交易日"
                 f"(允许{v.get('allow_lag_td')})")
    mi = o.get("minute") or {}
    L.append(f"  {'OK ' if mi.get('ok') else '!! '}minute(5min)    max={mi.get('max') or mi.get('error')} 落后{mi.get('lag_td')}交易日")
    L.append("")
    a = o.get("audit") or {}
    L.append("审计: " + str(a.get("summary") or a.get("error")))
    p = o.get("procs") or {}
    L.append(f"进程: update_daily={p.get('update_daily')} minute={p.get('minute')}")
    d = o.get("disk") or {}
    L.append(f"磁盘: 剩余 {d.get('free_gb')}GB / {d.get('total_gb')}GB")
    L.append("库大小: " + ", ".join(f"{k}={v}MB" for k, v in sorted((o.get("db_sizes") or {}).items(),
                                                                    key=lambda kv: -kv[1])[:6]))
    L.append("")
    if o.get("problems"):
        L.append("发现问题:")
        for x in o["problems"]:
            L.append("  - " + x)
        L.append("→ 处置手册: docs/OPS_HANDOVER.md 第 5/6 节")
    else:
        L.append("结论: 全部正常 ✓")
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--repair", action="store_true",
                    help="检测到缺口时自动执行 catchup 补全(可能耗时: K线/分钟线/全市场资金流)")
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(errors="replace")   # GBK 控制台不因 ✓ 等符号崩溃
    except Exception:
        pass
    o = collect()
    if args.repair:
        try:
            from backend import catchup as cu
            cal = set(json.load(open(CAL_FILE, encoding="utf-8")))
            today = o["today"]
            a2 = cu.audit(cal, today, MARKER)
            if a2.get("missing_total"):
                if not args.json:
                    print(f"[repair] 审计发现缺口 -> 执行补全: {cu.audit_text(a2)}", flush=True)
                r = cu.run_catchup(a2, cal, today, kline=True)
                if not args.json:
                    print("[repair] 结果:", json.dumps(r, ensure_ascii=False)[:800], flush=True)
                o = collect()
                o["repaired"] = True
            else:
                o["repaired"] = False
        except Exception as e:
            o["repair_error"] = str(e)[:200]
            o["problems"].append(f"repair 失败: {str(e)[:120]}")
    if args.json:
        print(json.dumps(o, ensure_ascii=False, indent=2, default=str))
    else:
        print(render(o))
    sys.exit(0 if not o["problems"] else 1)


if __name__ == "__main__":
    main()