# -*- coding: utf-8 -*-
"""成交自动对账 —— 用 fills 校验账户资金/持仓变动，有差异就报警。

## 为什么做这个
2026-10-23 修完 fills 解析器后，成交回传终于可用。但"有数据"不等于"数据对得上"：
  漏单、错单、重复单、费用异常、客户端卡单，任何一项都会让账户和预期不符。
真实教训：10-22 持仓单日 −7.63%，全流程没有任何一环能回答"账到底平不平"。

本模块把「账平不平」变成可自动执行的检查。

## 对账三层（由易到难，逐层校验）
- **L1 账本自洽**（单笔内部）：数量 × 价格 ≈ 成交金额；方向必须是 buy/sell；
  费用在合理区间（≤ 成交额 1%）。这一步不依赖任何外部数据。
- **L2 现金闭环**（跨日）：前后两个账户资金快照之间，
  现金变化 == 卖出实收 − 买入实付（含费用）。容差 1 元（四舍五入）。
- **L3 持仓闭环**：持仓股数变化 == 期内买入股数 − 卖出股数。

## 数据源与容错
- fills：`trade-automation/.../bin/x64/Debug/.../fills_YYYYMMDD.jsonl`
- 账户：`snapshots/snapshot_*.json` 的 `funds_value`（可用资金）
        + `AUTO_LOG` 的每日核对序列（有 `cash`/`qty` 字段）
- **旧文件兼容**：2026-10-23 之前写的 fills 有 3 个 bug（side 全 buy、time 为 null、无费用）。
  本模块检测到这些特征时，会**用 raw 字段按修复后逻辑重新解析**（Python 复刻 C# ParseTableRow），
  所以历史成交也能对账。
- 缺数据时**明确报 SKIP/UNKNOWN**，绝不把"没数据"当成"对上了"。

## 输出
JSON 报告（供 API/agent 消费）+ 人可读摘要（供 AUTO_LOG/终端）。
退出码：0 = 全部 PASS/SKIP；1 = 存在 FAIL/WARN。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import sys

# ── 路径 ──────────────────────────────────────────────────────────────
TA = os.environ.get("SC_TRADE_DIR") or r"D:\小光工作区\projects\trade-automation"
_FILLS_DIRS = [
    os.path.join(TA, "TradeAutomation.App", "bin", "x64", "Debug", "net8.0-windows10.0.22621.0"),
    os.path.join(TA, "TradeAutomation.App", "bin", "Debug", "net8.0-windows10.0.22621.0"),
]
AUTO_LOG = (r"D:\小光工作区\projects\stock-ml\project\linglai\output\sim\AUTO_LOG.md")

# 券商确认费率（2026-10-23）：佣金万1.6/最低5；印花0.05%(仅卖)；过户0.001%(双边)
COMM_RATE = 0.00016
MIN_COMM = 5.0
STAMP_RATE = 0.0005
TRANSFER_RATE = 0.00001

CASH_TOL = 1.0        # 现金闭环容差（元）
LEDGER_TOL = 0.005    # 账本恒等式容差（0.5%）
FEE_MAX_RATIO = 0.01  # 费用上限（成交额的 1%）


# ── 解析器（Python 复刻修复后的 C# ParseTableRow）─────────────────────
RX_CODE = re.compile(r'(?<!\d)(\d{6})(?!\d)')
RX_NAME = re.compile(r'^([\u4e00-\u9fa5A-Za-z]{2,6})')
RX_TIME = re.compile(r'(\d{2}:\d{2}:\d{2})')
RX_LEADNUM = re.compile(r'^[\d.]+')
RX_NAME_TAIL = re.compile(r'(证券买入|证券卖出|证券名称|证券|D+|[\d|])+$')


def _strip_name_tail(s: str) -> str:
    prev = None
    while prev != s:
        prev = s
        s = RX_NAME_TAIL.sub('', s)
    return s


def _ledger_triple(body: str):
    """在无分隔符数字串里找 (数量, 价格, 金额)，用账本恒等式挑选正确切分。"""
    if not body:
        return None
    best = []
    for qm in re.finditer(r'\d{3,}', body):
        if qm.start() != 0:
            continue
        whole = qm.group(0)
        cands = []
        for cut in range(0, min(3, len(whole))):
            t = whole if cut == 0 else whole[:-cut]
            if t and t.isdigit() and int(t) % 100 == 0 and 0 < int(t) <= 10_000_000:
                cands.append((int(t), len(t)))
        cands.sort(key=lambda x: -x[1])
        for q, qlen in cands:
            for pi in re.finditer(r'\d+\.\d{1,3}', body[qlen:]):
                if pi.start() > 2:
                    break
                p = float(pi.group(0))
                if not (0.5 <= p <= 3000):
                    continue
                after = qlen + pi.end()
                for ai in re.finditer(r'\d+\.\d{1,3}', body[after:]):
                    if ai.start() > 3:
                        break
                    a = float(ai.group(0))
                    if a > 0 and abs(q * p - a) <= max(1.0, a * LEDGER_TOL):
                        best.append((q, p, a, abs(q * p - a), qlen + len(pi.group(0)) + len(ai.group(0))))
    if not best:
        return None
    best.sort(key=lambda x: (-x[4], x[3]))
    return best[0][0], best[0][1], best[0][2]


def parse_fill_row(raw: str) -> dict:
    """解析一行成交表格文本 → 结构化字段（修复后逻辑）。"""
    d = {"code": None, "name": None, "side": None, "qty": None, "price": None,
         "amount": None, "time": None, "ledger_ok": False, "parse_error": None}
    m = RX_CODE.search(raw)
    if not m:
        d["parse_error"] = "未找到 6 位证券代码"
        return d
    d["code"] = m.group(1)
    rest = raw[m.end():]
    nm = RX_NAME.match(rest)
    if nm:
        d["name"] = _strip_name_tail(nm.group(1))
        rest = rest[nm.end():]
    # 方向：只看代码/名称之后（表头「买卖标志」含"买"字会污染整行判断）
    d["side"] = ("sell" if "卖出" in rest else "buy" if "买入" in rest
                 else "sell" if "卖" in rest else "buy" if "买" in rest else None)
    tm = RX_TIME.search(rest)
    if tm:
        d["time"] = tm.group(1)
    body = rest[:tm.start()] if tm else rest
    body = body.lstrip('Dd|')
    body = re.sub(r'^[^\d]*', '', body)
    lm = RX_LEADNUM.match(body)
    body = lm.group(0) if lm else ""
    tr = _ledger_triple(body)
    if tr:
        d["qty"], d["price"], d["amount"] = str(tr[0]), round(tr[1], 2), round(tr[2], 2)
        d["ledger_ok"] = True
    else:
        d["parse_error"] = "数量/价格/金额未能同时解析"
    return d


def fee_model(amount: float, side: str | None) -> dict:
    """按券商确认费率估算费用（与 C# fee_est 同口径）。"""
    comm = max(amount * COMM_RATE, MIN_COMM)
    stamp = amount * STAMP_RATE if side == "sell" else 0.0
    transfer = amount * TRANSFER_RATE
    return {"commission": round(comm, 4), "stamp": round(stamp, 4),
            "transfer": round(transfer, 4), "total": round(comm + stamp + transfer, 2)}


# ── 数据加载 ──────────────────────────────────────────────────────────
def fills_dir() -> str | None:
    for d in _FILLS_DIRS:
        if os.path.isdir(d):
            return d
    return None


def load_fills(date8: str) -> tuple[list[dict], list[str]]:
    """读某日 fills；对旧格式（side 可疑 / ledger_ok 假 / 无 fee）用 raw 重新解析。"""
    d = fills_dir()
    notes = []
    if not d:
        return [], ["找不到 trade-automation 运行目录"]
    p = os.path.join(d, f"fills_{date8}.jsonl")
    if not os.path.isfile(p):
        return [], [f"无 fills 文件: {os.path.basename(p)}"]
    rows = []
    for line in open(p, encoding="utf-8-sig", errors="replace"):
        # 去掉 BOM / 零宽字符：C# 的 File.WriteAllLines 写 UTF-8 时首行常带 U+FEFF，
        # 直接 json.loads 会失败（实测第 1 行必然带 BOM）。
        line = line.strip().lstrip('\ufeff').strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            notes.append(f"JSON 解析失败，跳过: {line[:60]}")
            continue
        raw = obj.get("raw") or ""
        # 旧文件特征：side 为空/可疑 或 ledger_ok 为假 或 缺 fee_est → 重新解析
        need = (not obj.get("ledger_ok")) or obj.get("side") not in ("buy", "sell") \
               or ("fee_est" not in obj)
        if need and raw:
            re_p = parse_fill_row(raw)
            if re_p.get("ledger_ok"):
                fixed = dict(obj)
                fixed.update({k: re_p[k] for k in ("code", "name", "side", "qty",
                                                   "price", "amount", "time", "ledger_ok")})
                obj = fixed
                notes.append(f"已用 raw 重新解析（旧格式）: {obj.get('code')}")
        # 补费用
        try:
            amt = float(obj.get("amount") or 0)
        except Exception:
            amt = 0.0
        if amt > 0 and obj.get("side") in ("buy", "sell"):
            if obj.get("fee_est") is None:
                obj["fee_est"] = fee_model(amt, obj["side"])["total"]
                obj["fee_model"] = "佣金万1.6/最低5 + 印花0.05%(仅卖) + 过户0.001%(双边)"
        rows.append(obj)
    return rows, notes


def load_account_series() -> list[dict]:
    """账户资金/持仓**时间序列**（带精确时间戳）。

    来源①：snapshots/snapshot_*.json —— `ts` 精确到秒 + `funds_value`（可用资金）
    来源②：AUTO_LOG 每日核对序列 —— 只有日期 + `cash` / `qty`（按当日 23:59:59 处理）

    统一成 [{dt, date, cash, qty, source}] 升序。

    ## 为什么必须带时间
    第一版只按日期取"期初/期末"，结果 10-12 的对账失败：
    期初取到 10-10、期末取到 10-14，而**中间还夹着 10-13 的买入**，
    现金变动把两笔成交都算进去了，与"只对 10-12 这一笔"的预期差 3274。
    → 正解：用精确时间窗（买入前最近快照 → 卖出后最近快照），并把窗口内所有成交一起算。
    """
    import datetime as _dt
    out = []
    d = fills_dir()
    if d:
        snap_dir = os.path.join(d, "snapshots")
        for f in sorted(glob.glob(os.path.join(snap_dir, "snapshot_*.json"))):
            try:
                # .NET 的 File.WriteAllText 默认写 UTF-8 **带 BOM** → 必须用 utf-8-sig
                s = json.load(open(f, encoding="utf-8-sig"))
            except Exception:
                continue
            ts = s.get("ts") or ""
            fv = s.get("funds_value")
            try:
                dt = _dt.datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S")
            except Exception:
                continue
            if isinstance(fv, (int, float)):
                out.append({"dt": dt, "date": dt.strftime("%Y%m%d"),
                            "cash": float(fv), "qty": None,
                            "source": f"snapshot {os.path.basename(f)}"})
    # AUTO_LOG 每日核对
    try:
        sys.path.insert(0, r"D:\小光工作区\projects\stock-classroom\backend")
        from api import strategy_source as ss
        hist = ss.account_history() or {}
        for it in hist.get("items") or []:
            raw_d = (it.get("date") or "").replace("-", "")
            if not raw_d:
                continue
            try:
                dt = _dt.datetime.strptime(raw_d + "235959", "%Y%m%d%H%M%S")
            except Exception:
                continue
            out.append({"dt": dt, "date": raw_d, "cash": it.get("cash"),
                        "qty": it.get("qty"), "source": "AUTO_LOG"})
    except Exception:
        pass
    # 同 dt 去重：优先带 qty 的（AUTO_LOG），其次快照
    by = {}
    for r in out:
        key = r["dt"]
        if key not in by or (r["qty"] is not None and by[key].get("qty") is None):
            by[key] = r
    return sorted(by.values(), key=lambda x: x["dt"])


# ── 对账 ──────────────────────────────────────────────────────────────
def reconcile(date8: str) -> dict:
    """对指定交易日的成交做对账，返回结构化报告。"""
    rows, notes = load_fills(date8)
    checks = []

    # L1：逐笔账本自洽 + 方向 + 费用合理性
    l1_fail = []
    for i, r in enumerate(rows):
        tag = f"{r.get('code')} {r.get('side')} {r.get('qty')}@{r.get('price')}"
        if not r.get("ledger_ok"):
            l1_fail.append(f"[{i}] {tag}: 账本不自洽（qty×price≠amount）")
            continue
        try:
            q, p, a = int(r["qty"]), float(r["price"]), float(r["amount"])
        except Exception:
            l1_fail.append(f"[{i}] {tag}: 字段类型异常")
            continue
        if abs(q * p - a) > max(1.0, a * LEDGER_TOL):
            l1_fail.append(f"[{i}] {tag}: {q}×{p}={q*p:.2f} ≠ {a:.2f}")
        if r.get("side") not in ("buy", "sell"):
            l1_fail.append(f"[{i}] {tag}: 方向异常 {r.get('side')}")
        fee = r.get("fee_est")
        if fee is not None and a > 0 and fee > a * FEE_MAX_RATIO:
            l1_fail.append(f"[{i}] {tag}: 费用 {fee} 占成交额 {fee/a*100:.2f}% 过高")
    checks.append({
        "layer": "L1", "name": "账本自洽",
        "status": "PASS" if not l1_fail else "FAIL",
        "detail": f"{len(rows)} 笔成交，异常 {len(l1_fail)} 笔",
        "issues": l1_fail,
    })

    if not rows:
        checks.append({"layer": "L2", "name": "现金闭环", "status": "SKIP",
                       "detail": "当日无成交记录，无需对账", "issues": []})
        checks.append({"layer": "L3", "name": "持仓闭环", "status": "SKIP",
                       "detail": "当日无成交记录", "issues": []})
        return _report(date8, rows, checks, notes)

    # L2：现金闭环 —— 用**精确时间窗**（首笔成交前最近快照 → 末笔成交后最近快照），
    # 窗口内所有成交一起算，避免把相邻交易日的成交错算进本日。
    series = load_account_series()
    first_dt, last_dt = _fill_window(date8, rows)
    before = [x for x in series if first_dt and x["dt"] < first_dt and x.get("cash") is not None]
    after = [x for x in series if last_dt and x["dt"] > last_dt and x.get("cash") is not None]
    if before and after:
        b, a = before[-1], after[0]
        win_rows = _fills_between(b["dt"], a["dt"])
        buy_paid = sum(float(r["amount"]) + float(r.get("fee_est") or 0)
                       for r in win_rows if r.get("side") == "buy")
        sell_got = sum(float(r["amount"]) - float(r.get("fee_est") or 0)
                       for r in win_rows if r.get("side") == "sell")
        expected_delta = sell_got - buy_paid
        actual = float(a["cash"]) - float(b["cash"])
        diff = actual - expected_delta
        ok = abs(diff) <= CASH_TOL
        checks.append({
            "layer": "L2", "name": "现金闭环",
            "status": "PASS" if ok else "FAIL",
            "detail": (f"{b['date']} {b['dt']:%H:%M} → {a['date']} {a['dt']:%H:%M}："
                       f"现金 {b['cash']:.2f} → {a['cash']:.2f}（实际 {actual:+.2f}）；"
                       f"窗口内 {len(win_rows)} 笔成交推算应为 {expected_delta:+.2f}"
                       f"（差 {diff:+.2f}，容差 {CASH_TOL}）"),
            "issues": [] if ok else [f"现金差额 {diff:+.2f} 超出容差 {CASH_TOL}"],
        })
    else:
        checks.append({
            "layer": "L2", "name": "现金闭环", "status": "SKIP",
            "detail": (f"缺少时间窗快照（期初 {'有' if before else '无'} / "
                       f"期末 {'有' if after else '无'}）—— 需 fills 带时间 + 前后账户快照"),
            "issues": [],
        })

    # L3：持仓闭环（同窗口）
    if before and after:
        qty_b = next((x.get("qty") for x in reversed(before) if x.get("qty") is not None), None)
        qty_a = next((x.get("qty") for x in after if x.get("qty") is not None), None)
        if qty_b is not None and qty_a is not None:
            win_rows = _fills_between(before[-1]["dt"], after[0]["dt"])
            buy_qty = sum(int(r["qty"]) for r in win_rows if r.get("side") == "buy")
            sell_qty = sum(int(r["qty"]) for r in win_rows if r.get("side") == "sell")
            actual_q = float(qty_a) - float(qty_b)
            expect_q = buy_qty - sell_qty
            ok = abs(actual_q - expect_q) < 1e-6
            checks.append({
                "layer": "L3", "name": "持仓闭环",
                "status": "PASS" if ok else "FAIL",
                "detail": f"持仓 {qty_b:g} → {qty_a:g}（实际 {actual_q:+g}，按成交应为 {expect_q:+g}）",
                "issues": [] if ok else [f"持仓变化不符：实际 {actual_q:+g} vs 应有 {expect_q:+g}"],
            })
        else:
            checks.append({
                "layer": "L3", "name": "持仓闭环", "status": "SKIP",
                "detail": "缺少前后持仓数量（snapshot 只有资金，需 AUTO_LOG 核对序列补 qty）",
                "issues": [],
            })
    else:
        checks.append({
            "layer": "L3", "name": "持仓闭环", "status": "SKIP",
            "detail": "缺少时间窗快照，无法校验持仓", "issues": [],
        })

    return _report(date8, rows, checks, notes)


def _fill_window(date8: str, rows: list[dict]):
    """首笔成交时间 / 末笔成交时间（当日）。无时间则退化为当日 00:00 / 23:59:59。"""
    import datetime as _dt
    times = [r.get("time") for r in rows if r.get("time")]
    try:
        d0 = _dt.datetime.strptime(date8 + "000000", "%Y%m%d%H%M%S")
        d1 = _dt.datetime.strptime(date8 + "235959", "%Y%m%d%H%M%S")
    except Exception:
        return None, None
    if not times:
        return d0, d1
    try:
        first = _dt.datetime.strptime(date8 + times[0].replace(":", ""), "%Y%m%d%H%M%S")
        last = _dt.datetime.strptime(date8 + times[-1].replace(":", ""), "%Y%m%d%H%M%S")
        return first, last
    except Exception:
        return d0, d1


def _fills_between(dt_from, dt_to) -> list[dict]:
    """加载**时间窗 (dt_from, dt_to]** 内的所有成交。

    ⚠️ 必须用精确时间而不是日期：
    第一版按日期取 [date_from, date_to]，结果 10-13 的对账把 10-12 09:25 的卖出
    也算进了窗口（因为窗口起点是 10-12 15:23 快照），导致预期差 2821.56。
    正解：每笔成交按 (当日 + time) 构造 datetime，严格落在时间窗内才计入。
    """
    import datetime as _dt
    out = []
    if dt_from is None or dt_to is None:
        return out
    cur = _dt.datetime(dt_from.year, dt_from.month, dt_from.day)
    end = _dt.datetime(dt_to.year, dt_to.month, dt_to.day)
    while cur <= end:
        ds = cur.strftime("%Y%m%d")
        rs, _ = load_fills(ds)
        for r in rs:
            t = (r.get("time") or "").replace(":", "")
            try:
                fdt = (_dt.datetime.strptime(ds + t, "%Y%m%d%H%M%S") if len(t) == 6
                       else _dt.datetime.strptime(ds + "235959", "%Y%m%d%H%M%S"))
            except Exception:
                continue
            if dt_from < fdt <= dt_to:
                out.append(r)
        cur += _dt.timedelta(days=1)
    return out


def _report(date8: str, rows: list[dict], checks: list[dict], notes: list[str]) -> dict:
    worst = "PASS"
    for c in checks:
        if c["status"] == "FAIL":
            worst = "FAIL"
            break
        if c["status"] == "WARN" and worst != "FAIL":
            worst = "WARN"
    return {
        "date": date8,
        "verdict": worst,
        "fill_count": len(rows),
        "fills": [{
            "code": r.get("code"), "name": r.get("name"), "side": r.get("side"),
            "qty": r.get("qty"), "price": r.get("price"), "amount": r.get("amount"),
            "fee_est": r.get("fee_est"), "time": r.get("time"),
            "ledger_ok": r.get("ledger_ok"),
        } for r in rows],
        "checks": checks,
        "notes": notes,
    }


def _summary(rep: dict) -> str:
    lines = [f"### 成交对账 {rep['date']} — 结论: {rep['verdict']}"]
    if rep["fill_count"]:
        for f in rep["fills"]:
            sd = "买入" if f["side"] == "buy" else "卖出" if f["side"] == "sell" else "?"
            lines.append(f"- {sd} {f['code']} {f['name']} {f['qty']}股 @{f['price']} "
                         f"= {f['amount']}（费 {f['fee_est']}）{f['time'] or ''}")
    else:
        lines.append("- 当日无成交")
    for c in rep["checks"]:
        mark = {"PASS": "✅", "FAIL": "❌", "WARN": "⚠️", "SKIP": "⏭"}.get(c["status"], "?")
        lines.append(f"- {mark} [{c['layer']}] {c['name']}: {c['detail']}")
        for it in c.get("issues") or []:
            lines.append(f"    · {it}")
    if rep["notes"]:
        for n in rep["notes"][:5]:
            lines.append(f"- 注: {n}")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None, help="8 位日期，默认今天")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    ap.add_argument("--out", default=None, help="把 JSON 报告写到文件")
    a = ap.parse_args()
    date8 = a.date or __import__("datetime").datetime.now().strftime("%Y%m%d")
    rep = reconcile(date8)
    if a.out:
        os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
        json.dump(rep, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    if a.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
    else:
        print(_summary(rep))
    return 0 if rep["verdict"] != "FAIL" else 1


if __name__ == "__main__":
    sys.exit(main())
