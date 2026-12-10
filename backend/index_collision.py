# -*- coding: utf-8 -*-
"""指数/股票裸码碰撞守卫 —— 抓取侧拦截「指数行被当成股票写库」。

## 背景（两次事故）
- 2026-10-25 换库后仍出现 `000001` 混着上证指数（close≈3700 vs 平安银行≈11）；
- 2026-11-01 修复脚本删了 4,197 行，但**管线每天又把指数行写回去**：
  实测 11-04 仍有 `399001/000300/399006` 各 1 行（日期 20261030）、`000016` 1 行。

根因：A 股裸 6 位码存在**跨市场碰撞**——
  `000001` 既是深市股票（平安银行）又是上证指数（sh000001）；
  `000016` 是深康佳A / 上证50；`000300` 沪深300；`000688` 国城矿业 / 科创50；
  `399001` 深证成指、`399006` 创业板指（这两个没有同名股票，但仍会被裸码写入）。

## 判定（与 `backend/strategy/fix_index_collision.py` 同一谓词，不猜）
库里同时存在**带前缀的指数序列**（sh000001 / sz399001 …）。
对每个裸码 c：若存在 sh{c} 或 sz{c}，且同一天 `c.close` 与指数 `close` 相对差 < 0.1%
→ 该行是指数行，**丢弃**。

本模块被 `data_manager._bulk_insert_kline()` 调用，覆盖所有写 kline 的路径
（每日更 `update_codes`、补数 `catch_up_missing`、回填脚本）。
可用环境变量 `SC_DISABLE_INDEX_GUARD=1` 临时关闭（排障用，正常不要关）。
"""
from __future__ import annotations

import os
import re
import time

TOL = 0.001                     # 相对差容忍 0.1%
PREFIXES = ("sh", "sz")
# 兜底清单：即使当年表里暂时查不到前缀序列，也按这张表拦（防止"指数序列缺失时漏拦"）
KNOWN_TWINS = {
    "000001": "sh000001", "000016": "sh000016", "000300": "sh000300",
    "000688": "sh000688", "399001": "sz399001", "399006": "sz399006",
}
_TWIN_CACHE = {"at": 0.0, "map": {}}
_TWIN_TTL = 300.0               # 秒；5 分钟刷新一次，跟得上新指数


def _year_tables(conn) -> list[str]:
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'kline_%'").fetchall()
    except Exception:  # noqa: BLE001
        return []
    return [r[0] for r in rows if re.fullmatch(r"kline_\d{4}", r[0])]


def twin_map(conn) -> dict[str, str]:
    """裸码 → 带前缀指数码 的映射（缓存 5 分钟）。

    数据来源：最近几个年份表里实际存在的前缀代码（实测只有 6 个），
    再与 KNOWN_TWINS 合并兜底。扫描代价 ~0.01s/表（PK 前缀索引）。
    """
    now = time.time()
    if _TWIN_CACHE["map"] and now - _TWIN_CACHE["at"] < _TWIN_TTL:
        return _TWIN_CACHE["map"]
    twins = dict(KNOWN_TWINS)
    tables = _year_tables(conn)
    # 只扫最近 3 年（更老的指数序列对"当日写入"没有意义）
    for t in sorted(tables, reverse=True)[:3]:
        try:
            rows = conn.execute(
                f"SELECT DISTINCT code FROM {t} WHERE code GLOB 'sh*' OR code GLOB 'sz*'").fetchall()
        except Exception:  # noqa: BLE001
            continue
        for (code,) in rows:
            if isinstance(code, str) and len(code) == 8 and code[:2] in PREFIXES and code[2:].isdigit():
                twins.setdefault(code[2:], code)
    _TWIN_CACHE["map"] = twins
    _TWIN_CACHE["at"] = now
    return twins


def _index_closes(conn, prefixed: str, years: set[str]) -> dict[str, float]:
    """取某个指数序列在给定年份的 {date: close}。"""
    out: dict[str, float] = {}
    for y in sorted(years):
        t = f"kline_{y}"
        try:
            for d, c in conn.execute(
                    f"SELECT date, close FROM {t} WHERE code=? AND close>0", (prefixed,)):
                dv = str(d)
                out[dv.replace("-", "")[:8] if "-" in dv else dv[:8]] = float(c)
        except Exception:  # noqa: BLE001
            continue
    return out


def filter_rows(conn, rows):
    """过滤指数污染行。

    rows: `_bulk_insert_kline` 期望的元组序列（row[0]=code, row[1]=date, row[5]=close）
    返回 (kept_rows, dropped)  dropped = {"count": n, "codes": {"000001": 3, ...}}
    """
    if not rows:
        return rows, {"count": 0, "codes": {}}
    if os.environ.get("SC_DISABLE_INDEX_GUARD") == "1":
        return rows, {"count": 0, "codes": {}}
    twins = twin_map(conn)
    # 本批次里涉及的"可能碰撞"的裸码
    involved = {str(r[0]) for r in rows if len(r) > 5 and str(r[0]) in twins}
    if not involved:
        return rows, {"count": 0, "codes": {}}
    years = {str(r[1])[:4] for r in rows if len(r) > 1 and len(str(r[1])) >= 4}
    idx = {bare: _index_closes(conn, twins[bare], years) for bare in involved}

    kept, dropped_codes = [], {}
    for r in rows:
        code = str(r[0]) if len(r) > 0 else ""
        if code in idx and len(r) > 5:
            d = str(r[1])[:8]
            ic = idx[code].get(d)
            try:
                c = float(r[5])
            except Exception:  # noqa: BLE001
                c = None
            if ic and c is not None and ic > 0 and abs(c / ic - 1) < TOL:
                dropped_codes[code] = dropped_codes.get(code, 0) + 1
                continue
        kept.append(r)
    return kept, {"count": sum(dropped_codes.values()), "codes": dropped_codes}


def scan_collisions(conn, years=None) -> dict:
    """只读扫描：统计库里现存多少指数污染行（供体检/周检用）。"""
    twins = twin_map(conn)
    out = {}
    tabs = _year_tables(conn)
    if years:
        tabs = [t for t in tabs if t[-4:] in {str(y) for y in years}]
    for t in tabs:
        for bare, pref in twins.items():
            try:
                row = conn.execute(
                    f"""SELECT COUNT(*) FROM {t} a JOIN {t} b
                        ON a.date=b.date AND b.code=? AND b.close>0
                        WHERE a.code=? AND a.close>0 AND ABS(a.close/b.close-1) < ?""",
                    (pref, bare, TOL)).fetchone()
                if row and row[0]:
                    out.setdefault(bare, {})[t] = row[0]
            except Exception:  # noqa: BLE001
                continue
    return out
