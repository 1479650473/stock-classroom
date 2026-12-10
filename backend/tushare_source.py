# -*- coding: utf-8 -*-
"""tushare_source.py — Tushare Pro 数据源(免费 120 积分权限范围).

可用接口(实测):
  - stock_basic   股票基础资料(上市日期/行业/地区/市场)
  - daily_basic   每日指标(PE/PE_TTM/PB/PS/换手/量比/股息率/总市值/流通市值)
  - namechange    股票曾用名(含 ST 历史)
  - dividend      分红送股
  - share_float   限售解禁
  - index_basic/index_daily 指数(交叉验证用)
  - daily/weekly/monthly    行情(交叉验证用)
无权限(需 2000 积分): concept/concept_detail/top10_holders/top10_floatholders/
  top_list/margin_detail/moneyflow/fina_indicator/stk_managers 等

token 读取: backend/configs/settings.json → tushare.token (不入库)
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import List, Dict

log = logging.getLogger("tushare_source")

_PRO = None
_LAST_CALL = 0.0
_MIN_INTERVAL = 1.2   # 免费积分频次保守节流


def _token() -> str:
    """读 token: backend/configs/settings.json → 环境变量 TUSHARE_TOKEN."""
    try:
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "configs", "settings.json")
        with open(p, encoding="utf-8") as f:
            return (json.load(f).get("tushare") or {}).get("token", "")
    except Exception:
        pass
    return os.environ.get("TUSHARE_TOKEN", "")


def get_pro():
    """惰性初始化 pro_api(带节流)."""
    global _PRO, _LAST_CALL
    if _PRO is None:
        import tushare as ts
        tok = _token()
        if not tok:
            raise RuntimeError("Tushare token 未配置(backend/configs/settings.json → tushare.token)")
        ts.set_token(tok)
        _PRO = ts.pro_api()
    # 节流
    elapsed = time.time() - _LAST_CALL
    if elapsed < _MIN_INTERVAL:
        time.sleep(_MIN_INTERVAL - elapsed)
    _LAST_CALL = time.time()
    return _PRO


def fetch_stock_basic(status_list=("L",)) -> List[Dict]:
    """股票基础资料. 免费权限 stock_basic 限 1次/分钟 → 默认只拉在市(L).

    status: L=在市 D=退市 P=暂停; 多状态调用间隔 62s.
    """
    pro = get_pro()
    out = []
    for i, status in enumerate(status_list):
        if i > 0:
            time.sleep(62)   # 免费频次 1次/分钟
        try:
            df = pro.stock_basic(exchange="", list_status=status,
                                 fields="ts_code,symbol,name,area,industry,market,list_date,delist_date")
            if df is not None and not df.empty:
                for _, r in df.iterrows():
                    out.append({
                        "ts_code": str(r["ts_code"]), "code": str(r["symbol"]),
                        "name": str(r["name"]), "area": str(r.get("area") or ""),
                        "industry": str(r.get("industry") or ""),
                        "market": str(r.get("market") or ""),
                        "list_date": str(r.get("list_date") or ""),
                        "delist_date": str(r.get("delist_date") or ""),
                        "status": status,
                    })
        except Exception as e:
            log.warning("stock_basic(%s) 失败: %s", status, str(e)[:60])
    return out


def fetch_daily_basic(trade_date: str) -> List[tuple]:
    """每日指标(全市场一次). trade_date=YYYYMMDD.

    返回 [(code, date, close, turnover_rate, volume_ratio, pe, pe_ttm, pb, ps_ttm,
            dv_ratio, total_mv, circ_mv)]
    """
    pro = get_pro()
    df = pro.daily_basic(trade_date=trade_date)
    if df is None or df.empty:
        return []
    rows = []
    for _, r in df.iterrows():
        try:
            code = str(r["ts_code"]).split(".")[0]
            def _f(k):
                v = r.get(k)
                try:
                    x = float(v)
                    return x if x == x else None
                except (TypeError, ValueError):
                    return None
            rows.append((code, trade_date, _f("close"), _f("turnover_rate"), _f("volume_ratio"),
                         _f("pe"), _f("pe_ttm"), _f("pb"), _f("ps_ttm"), _f("dv_ratio"),
                         _f("total_mv"), _f("circ_mv")))
        except Exception:
            continue
    return rows


def fetch_namechange() -> List[Dict]:
    """股票曾用名(全市场, 含 ST 历史)."""
    pro = get_pro()
    try:
        df = pro.namechange()
        if df is None or df.empty:
            return []
        out = []
        for _, r in df.iterrows():
            out.append({
                "ts_code": str(r["ts_code"]), "name": str(r["name"]),
                "start_date": str(r.get("start_date") or ""),
                "end_date": str(r.get("end_date") or ""),
                "ann_date": str(r.get("ann_date") or ""),
                "change_reason": str(r.get("change_reason") or ""),
            })
        return out
    except Exception as e:
        log.warning("namechange 失败: %s", str(e)[:60])
        return []


def fetch_dividend(ts_code: str) -> List[Dict]:
    """单股分红送股历史."""
    pro = get_pro()
    try:
        df = pro.dividend(ts_code=ts_code)
        if df is None or df.empty:
            return []
        out = []
        for _, r in df.iterrows():
            out.append({
                "ts_code": str(r["ts_code"]), "end_date": str(r.get("end_date") or ""),
                "ann_date": str(r.get("ann_date") or ""), "div_proc": str(r.get("div_proc") or ""),
                "stk_div": r.get("stk_div"), "cash_div": r.get("cash_div"),
                "cash_div_tax": r.get("cash_div_tax"), "record_date": str(r.get("record_date") or ""),
                "ex_date": str(r.get("ex_date") or ""), "pay_date": str(r.get("pay_date") or ""),
            })
        return out
    except Exception as e:
        log.warning("dividend(%s) 失败: %s", ts_code, str(e)[:60])
        return []


def fetch_share_float(ts_code: str) -> List[Dict]:
    """单股限售解禁历史."""
    pro = get_pro()
    try:
        df = pro.share_float(ts_code=ts_code)
        if df is None or df.empty:
            return []
        out = []
        for _, r in df.iterrows():
            out.append({
                "ts_code": str(r["ts_code"]), "ann_date": str(r.get("ann_date") or ""),
                "float_date": str(r.get("float_date") or ""),
                "float_share": r.get("float_share"), "float_ratio": r.get("float_ratio"),
                "holder_name": str(r.get("holder_name") or ""),
                "share_type": str(r.get("share_type") or ""),
            })
        return out
    except Exception as e:
        log.warning("share_float(%s) 失败: %s", ts_code, str(e)[:60])
        return []