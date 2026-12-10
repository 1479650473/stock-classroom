# -*- coding: utf-8 -*-
"""P0-1 派生 ST/退市 状态历史（数据源：data/notices.db 的 528 万条公告）。

**为什么做**：A 股涨跌幅规则里只有一条会影响涨跌停价计算的例外 ——
**主板 ST/*ST 的涨跌幅是 ±5%（其余主板 ±10%，创业板/科创板 ±20%，北交所 ±30%）**。
本脚本把"哪只票在哪些时间段是主板 ST"还原出来，供 `derive_limit_events.py` 正确算涨跌停价。

**数据源为什么是公告**：
  公告标题的**名称前缀**是"公告发布当时"的股票简称（如 `*ST国华:关于...`），
  因此按 code 把公告按时间排序，就能观察到简称的 ST 状态变化；
  再叠加"被实施风险警示 / 撤销风险警示"这类**事件标题**校正起止日。

产出（写入 data/kline.db）：
  st_event(code, ann_date, kind, title)                —— 事件级证据
  st_history(code, start_date, end_date, source, n_obs) —— 区间结果，end='99999999' 表示至今

用法:
  .\\.update-venv\\Scripts\\python.exe scripts\\derive_st_history.py --apply
"""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
KLINE = os.path.join(DATA, "kline.db")
NOTICES = os.path.join(DATA, "notices.db")

# 主板代码前缀（±10% 基准；只有这些票的 ST 才改变幅度）
MAINBOARD = ("600", "601", "603", "605", "000", "001", "002", "003")
MB_SQL = " OR ".join(f"code LIKE '{p}%'" for p in MAINBOARD)

ST_HEAD = re.compile(r"^(\d{6}[:：])?\s*(\*?ST)")
START_PAT = re.compile(r"(被实施|实施)(退市风险警示|其他风险警示)")
STOP_PAT = re.compile(r"撤销(退市风险警示|其他风险警示|其他特别处理|风险警示|特别处理)")
NOISE = ("进展", "提示", "可能", "申请", "意见", "说明", "核查", "问询", "预计", "预判",
         "叠加", "关注函", "回复", "答复", "决定书", "终止上市", "退市整理")

DDL = [
    """CREATE TABLE IF NOT EXISTS st_event (
        code TEXT, ann_date TEXT, kind TEXT, title TEXT,
        PRIMARY KEY (code, ann_date, kind))""",
    """CREATE TABLE IF NOT EXISTS st_history (
        code TEXT, start_date TEXT, end_date TEXT, source TEXT, n_obs INTEGER,
        PRIMARY KEY (code, start_date))""",
    "CREATE INDEX IF NOT EXISTS idx_st_history_code ON st_history(code, start_date)",
]


def _uri(p, mode="ro"):
    q = os.path.abspath(p).replace("\\", "/")
    if not q.startswith("/"):
        q = "/" + q
    return f"file:{q}?mode={mode}"


def is_mainboard(code: str) -> bool:
    return code[:3] in MAINBOARD


def st_head(head: str) -> bool:
    return bool(ST_HEAD.match(head))


def is_noise(title: str) -> bool:
    return any(w in title for w in NOISE)


def extract_events(rw) -> int:
    rw.execute("ATTACH DATABASE ? AS n", (_uri(NOTICES),))
    rows = rw.execute(
        "SELECT date, code, SUBSTR(title,1,80) FROM n.notices "
        "WHERE (title LIKE '%风险警示%' OR title LIKE '%特别处理%') "
        f"AND ({MB_SQL})").fetchall()
    print(f"  候选公告 {len(rows):,} 条")
    out = []
    for d, code, head in rows:
        if is_noise(head):
            continue
        if STOP_PAT.search(head):
            out.append((code, d, "stop", head[:120]))
        elif START_PAT.search(head):
            out.append((code, d, "start", head[:120]))
    rw.executemany("INSERT OR IGNORE INTO st_event VALUES (?,?,?,?)", out)
    rw.commit()
    rw.execute("DETACH DATABASE n")
    return len(out)


def build_history(rw) -> int:
    """流式扫描公告（按 code,date 排序），逐 code 压缩成区间。内存 O(1)。"""
    ev = {}
    for code, d, kind in rw.execute("SELECT code, ann_date, kind FROM st_event"):
        ev.setdefault(code, []).append((d, 1 if kind == "start" else 0))
    for v in ev.values():
        v.sort()

    ro = sqlite3.connect(_uri(NOTICES), uri=True, timeout=300)
    cur = ro.execute(
        f"SELECT code, date, SUBSTR(title,1,24) FROM notices WHERE {MB_SQL} ORDER BY code, date")
    out = []
    cur_code = None
    obs = []          # [(date, flag)] 当前 code 的观测
    n_codes = 0

    def flush(code, obs):
        if not code:
            return
        anchors = {}
        for d, f in obs:
            anchors[d] = max(anchors.get(d, 0), f)
        e = dict(ev.get(code, []))
        merged = dict(anchors)
        for d, st in e.items():
            merged[d] = st                      # 事件日优先
        seq = sorted(merged.items())
        if not seq:
            return
        st0, start = seq[0][1], seq[0][0]
        ivs = []
        for d, st in seq[1:]:
            if st != st0:
                ivs.append((start, d, st0))
                st0, start = st, d
        ivs.append((start, "99999999", st0))
        n_st = sum(1 for _s, _e, st in ivs if st)
        for s, e2, st in ivs:
            if st:
                out.append((code, s, e2, "notices", n_st))

    for code, d, head in cur:
        if code != cur_code:
            flush(cur_code, obs)
            cur_code, obs = code, []
            n_codes += 1
        obs.append((d, 1 if st_head(head) else 0))
    flush(cur_code, obs)
    ro.close()
    print(f"  扫描主板 code {n_codes:,} 个，产出区间 {len(out):,} 个")
    rw.executemany("INSERT OR REPLACE INTO st_history VALUES (?,?,?,?,?)", out)
    rw.commit()
    return len(out)


def add_current_name_fallback(rw) -> int:
    """公告覆盖不到的当前 ST 股（如 2016 前就 ST 且无公告），用 stock_list 当前简称补一段。"""
    rows = rw.execute("""SELECT code, name, last_date FROM stock_list
                         WHERE name LIKE '%ST%'""").fetchall()
    add = []
    for code, name, last in rows:
        if not is_mainboard(code):
            continue
        covered = rw.execute(
            "SELECT COUNT(*) FROM st_history WHERE code=? AND end_date='99999999'", (code,)).fetchone()[0]
        if covered:
            continue
        add.append((code, "20160101", "99999999", "current_name", 0))
    rw.executemany("INSERT OR REPLACE INTO st_history VALUES (?,?,?,?,?)", add)
    rw.commit()
    return len(add)


def sanitize(rw) -> int:
    """收口「已退市/不在名录」的开放区间：否则它们会被算成"至今仍 ST"，污染逐期计数。

    这类票没有 K 线 → 不会产生 limit_event，对涨跌停派生无影响；收口只为统计干净。
    """
    n = 0
    rows = rw.execute(
        "SELECT DISTINCT code FROM st_history WHERE end_date='99999999'").fetchall()
    for (code,) in rows:
        if rw.execute("SELECT COUNT(*) FROM stock_list WHERE code=?", (code,)).fetchone()[0]:
            continue
        last = None
        for y in range(2026, 2015, -1):
            t = f"kline_{y}"
            try:
                v = rw.execute(f'SELECT MAX(date) FROM "{t}" WHERE code=?', (code,)).fetchone()[0]
            except sqlite3.OperationalError:
                v = None
            if v:
                last = v
                break
        rw.execute(
            "UPDATE st_history SET end_date=?, source=source||'+delisted_clamped' "
            "WHERE code=? AND end_date='99999999'", (last or "20160101", code))
        n += 1
    rw.commit()
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="确认写库（默认也是写库，此参数仅为显式确认）")
    a = ap.parse_args()
    if not os.path.exists(NOTICES):
        print(f"FATAL: {NOTICES} 不存在")
        return 1
    rw = sqlite3.connect(_uri(KLINE, "rw"), uri=True, timeout=600)
    for d in DDL:
        rw.execute(d)
    rw.commit()
    print("=== 0. 清空重建 ===")
    rw.execute("DELETE FROM st_event")
    rw.execute("DELETE FROM st_history")
    rw.commit()

    print("=== 1. 抽 ST 事件 ===")
    n_ev = extract_events(rw)
    print(f"  st_event {n_ev:,} 条 | {rw.execute('SELECT kind, COUNT(*) FROM st_event GROUP BY kind').fetchall()}")

    print("=== 2. 合成 ST 区间（流式）===")
    n_iv = build_history(rw)
    print(f"  st_history {n_iv:,} 个区间")

    print("=== 3. 当前 ST 兜底 ===")
    n_fb = add_current_name_fallback(rw)
    print(f"  current_name 兜底 {n_fb:,} 条")

    print("=== 3.5 收口退市股开放区间 ===")
    n_cl = sanitize(rw)
    print(f"  收口 {n_cl} 条（已退市/不在名录）")

    print("=== 4. 校验 ===")
    total = rw.execute("SELECT COUNT(DISTINCT code) FROM st_history").fetchone()[0]
    now = rw.execute("SELECT COUNT(DISTINCT code) FROM st_history WHERE end_date='99999999'").fetchone()[0]
    print(f"  涉及 code {total} 只 | 当前仍 ST {now} 只")
    print("  逐期 ST 主板股数（抽查）:")
    for q in ("20160630", "20180629", "20200630", "20220630", "20230630",
              "20240628", "20250630", "20260630", "20261023"):
        n = rw.execute(
            "SELECT COUNT(DISTINCT code) FROM st_history WHERE start_date<=? AND end_date>?", (q, q)
        ).fetchone()[0]
        print(f"    {q}: {n}")
    lst = rw.execute("SELECT COUNT(*) FROM stock_list WHERE name LIKE '%ST%'").fetchone()[0]
    inter = rw.execute("""SELECT COUNT(*) FROM st_history h WHERE h.end_date='99999999' AND h.code IN
                          (SELECT code FROM stock_list WHERE name LIKE '%ST%')""").fetchone()[0]
    mb_lst = rw.execute("""SELECT COUNT(*) FROM stock_list WHERE name LIKE '%ST%' AND (""" + MB_SQL + ")").fetchone()[0]
    print(f"  stock_list 当前 ST 共 {lst}（其中主板 {mb_lst}）；与推导「至今 ST」交集 {inter}")
    rw.close()
    print("\n完成。" + ("" if a.apply else "（未加 --apply，但本脚本为幂等重建，数据已写入）"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
