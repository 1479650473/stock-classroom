# -*- coding: utf-8 -*-
"""港股 / 美股行情同步（国信证券官方 skills 接口）→ `data/hk_us.db`。

数据源：国信证券「小信智慧助手」官方接口 `https://dgzt.guosen.com.cn/skills`
- 实时/批量快照：`/gsnews/market/agentbot/queryCombHQ/1.0`
- 近 N 日历史：`/gsnews/market/agentbot/queryPastHQInfo/1.0`
鉴权：API Key（`apiKey` 参数），从环境变量 `GS_API_KEY` 或
`D:\\小光工作区\\shared_workspace\\tools\\.guosen_skills_key` 读取（**不入库、不打印**）。

## 表（data/hk_us.db）
- `hk_us_meta`：自选标的清单（code/market/name/set_code）
- `hk_us_quote`：实时快照（按 code+交易日，盘中多次运行覆盖为最新）
- `hk_us_daily`：近 N 日历史日K（含复权前价格、涨跌幅、振幅、MA）

## 用法
```bat
.\\\\.update-venv\\\\Scripts\\\\python.exe scripts\\\\hk_us_sync.py --mode daily          # ~15s（10 只）
.\\\\.update-venv\\\\Scripts\\\\python.exe scripts\\\\hk_us_sync.py --mode full --days 500  # 首次回填
```
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import ssl
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "data", "hk_us.db")
LOGDIR = os.path.join(ROOT, "data", "logs")
KEY_FILE = r"D:\小光工作区\shared_workspace\tools\.guosen_skills_key"
BASE = "https://dgzt.guosen.com.cn/skills"
SOFT_NAME = "goldsun_skills"
SKILL_NAME = "gs-stock-market-query"
SLEEP = 1.0

# 自选标的：code, market, name, set_code（-1=港股, 74=美股）
UNIVERSE = [
    ("00700", "HK", "腾讯控股", -1),
    ("09988", "HK", "阿里巴巴-W", -1),
    ("03690", "HK", "美团-W", -1),
    ("00939", "HK", "建设银行", -1),
    ("01810", "HK", "小米集团-W", -1),
    ("AAPL", "US", "苹果", 74),
    ("MSFT", "US", "微软", 74),
    ("NVDA", "US", "英伟达", 74),
    ("TSLA", "US", "特斯拉", 74),
    ("GOOGL", "US", "谷歌-A", 74),
]

DDL = [
    """CREATE TABLE IF NOT EXISTS hk_us_meta (
        code TEXT, market TEXT, name TEXT, set_code INTEGER, updated_at TEXT,
        PRIMARY KEY (code, market))""",
    """CREATE TABLE IF NOT EXISTS hk_us_quote (
        code TEXT, market TEXT, name TEXT, date TEXT, hqdate TEXT, quote_time TEXT,
        now REAL, open REAL, high REAL, low REAL, prev_close REAL,
        pct REAL, chg REAL, volume REAL, amount REAL, amplitude REAL,
        belonghy TEXT, set_code TEXT, fetched_at TEXT,
        PRIMARY KEY (code, date))""",
    """CREATE TABLE IF NOT EXISTS hk_us_daily (
        code TEXT, market TEXT, date TEXT, open REAL, high REAL, low REAL, close REAL,
        pct REAL, chg REAL, volume REAL, amount REAL, amplitude REAL,
        ma5 REAL, ma10 REAL,
        PRIMARY KEY (code, date))""",
]


def log(msg: str):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    try:
        os.makedirs(LOGDIR, exist_ok=True)
        with open(os.path.join(LOGDIR, "hk_us.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def api_key() -> str:
    k = os.environ.get("GS_API_KEY", "").strip()
    if k:
        return k
    if os.path.exists(KEY_FILE):
        return open(KEY_FILE, encoding="utf-8").read().strip()
    raise RuntimeError("缺少 GS_API_KEY（环境变量或 .guosen_skills_key）")


def num(v):
    """把 '420.800' / '85.154亿' / '2009.740万' / '-2.23' 转成 float。"""
    if v is None:
        return None
    s = str(v).strip().replace(",", "")
    if not s or s in ("-", "--"):
        return None
    mult = 1.0
    if s.endswith("万亿"):
        mult, s = 1e12, s[:-2]
    elif s.endswith("亿"):
        mult, s = 1e8, s[:-1]
    elif s.endswith("万"):
        mult, s = 1e4, s[:-1]
    try:
        return float(s) * mult
    except Exception:  # noqa: BLE001
        return None


def _ssl_context():
    """国信接口的 TLS 需要 legacy renegotiation + 弱 cipher（官方脚本也是这样绕过的）。

    ⚠️ 安全提示：该服务 TLS 配置过旧，任何客户端都必须关闭证书校验才能连通；
    这意味着密钥与行情走的是"无法验证服务器身份"的通道。仅建议在可信网络使用，
    并建议向国信反馈升级 TLS 配置。
    """
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        try:
            ctx.set_ciphers("ALL:@SECLEVEL=0")
        except Exception:  # noqa: BLE001
            pass
        ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
        return ctx
    except Exception:  # noqa: BLE001
        return ssl._create_unverified_context()  # noqa: SLF001


def get(url: str, params: dict, retries: int = 3):
    params = dict(params)
    params.update({"softName": SOFT_NAME, "skillName": SKILL_NAME, "apiKey": api_key()})
    qs = urllib.parse.urlencode(params)
    full = f"{url}?{qs}"
    ctx = _ssl_context()
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(full, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=25, context=ctx) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    log(f"!! 请求失败 {url.split('/')[-1]}: {type(last).__name__}: {str(last)[:120]}")
    return None


def sync_quotes(con) -> int:
    """批量实时行情（1 次请求 10 只）→ hk_us_quote + 当日 hk_us_daily。"""
    codes = [x[0] for x in UNIVERSE]
    sets = [x[3] for x in UNIVERSE]
    j = get(f"{BASE}/gsnews/market/agentbot/queryCombHQ/1.0",
            {"code": ",".join(codes), "setCode": ",".join(str(s) for s in sets), "target": 3})
    arr = (j or {}).get("data") or []
    if not arr:
        log(f"!! 批量行情为空: {json.dumps(j, ensure_ascii=False)[:150]}")
        return 0
    now = datetime.now().isoformat(timespec="seconds")
    umap = {x[0]: x for x in UNIVERSE}
    qrows, drows = [], []
    for x in arr:
        code = str(x.get("code") or "").strip()
        meta = umap.get(code)
        if not meta:
            continue
        _, market, name, _ = meta
        nm = str(x.get("name") or name)
        date = str(x.get("hqdate") or x.get("date") or "")[:8]
        nowp = num(x.get("now"))
        qrows.append((code, market, nm, date, date, str(x.get("time") or ""),
                      nowp, num(x.get("open")), num(x.get("max")), num(x.get("min")),
                      num(x.get("close")), num(x.get("priceChangePct")), num(x.get("priceChange")),
                      num(x.get("vol")), num(x.get("amount")), num(x.get("amplitude")),
                      str(x.get("belonghy") or ""), str(x.get("setCode") or ""), now))
        if nowp:
            drows.append((code, market, date, num(x.get("open")), num(x.get("max")),
                          num(x.get("min")), nowp, num(x.get("priceChangePct")),
                          num(x.get("priceChange")), num(x.get("vol")), num(x.get("amount")),
                          num(x.get("amplitude")), None, None))
    con.executemany(
        "INSERT OR REPLACE INTO hk_us_quote VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", qrows)
    con.executemany(
        "INSERT OR REPLACE INTO hk_us_daily "
        "(code,market,date,open,high,low,close,pct,chg,volume,amount,amplitude,ma5,ma10) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", drows)
    con.executemany(
        "INSERT OR REPLACE INTO hk_us_meta VALUES (?,?,?,?,?)",
        [(c, m, n, s, now) for c, m, n, s in UNIVERSE])
    con.commit()
    log(f"实时快照: {len(qrows)} 只 → hk_us_quote / 当日 hk_us_daily")
    return len(qrows)


def sync_history(con, days: int) -> int:
    """逐只拉近 days 个交易日日K → hk_us_daily。"""
    total = 0
    for code, market, name, set_code in UNIVERSE:
        j = get(f"{BASE}/gsnews/market/agentbot/queryPastHQInfo/1.0",
                {"code": code, "setCode": str(set_code), "wantNums": str(days),
                 "target": 3, "mas": "5,10"})
        arr = ((j or {}).get("object") or {}).get("dailyHQList") or []
        rows = []
        for x in arr:
            d = str(x.get("date") or "")[:8]
            if not d:
                continue
            rows.append((code, market, d, num(x.get("open")), num(x.get("max")),
                         num(x.get("min")), num(x.get("close")), num(x.get("priceChangePct")),
                         num(x.get("priceChange")), num(x.get("vol")), num(x.get("amount")),
                         num(x.get("amplitude")), num(x.get("ma5")), num(x.get("ma10"))))
        con.executemany(
            "INSERT OR REPLACE INTO hk_us_daily "
            "(code,market,date,open,high,low,close,pct,chg,volume,amount,amplitude,ma5,ma10) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        con.commit()
        total += len(rows)
        log(f"历史 {code} {name}: {len(rows)} 行")
        time.sleep(SLEEP)
    return total


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=("daily", "full"), default="daily")
    ap.add_argument("--days", type=int, default=500, help="full 模式回填的交易日数")
    a = ap.parse_args()
    os.makedirs(LOGDIR, exist_ok=True)
    con = sqlite3.connect(DB, timeout=600)
    con.execute("PRAGMA journal_mode=WAL")
    for ddl in DDL:
        con.execute(ddl)
    con.commit()
    t0 = time.time()
    try:
        if a.mode == "daily":
            log("══ 港股/美股行情同步 daily ══")
            n = sync_quotes(con)
            h = sync_history(con, days=30)   # 每日顺带刷新最近 30 日，自愈
            log(f"══ daily 完成: 快照 {n} 只, 历史 {h} 行, 耗时 {time.time()-t0:.0f}s ══")
        else:
            log(f"══ 港股/美股行情 full 回填（{a.days} 日）══")
            sync_quotes(con)
            h = sync_history(con, days=a.days)
            log(f"══ full 完成: 历史 {h} 行, 耗时 {time.time()-t0:.0f}s ══")
        stat = con.execute("SELECT COUNT(*), COUNT(DISTINCT code), MIN(date), MAX(date) FROM hk_us_daily").fetchone()
        log(f"库内 hk_us_daily: {stat[0]} 行 / {stat[1]} 只 / {stat[2]} ~ {stat[3]}")
        return 0
    except Exception as e:  # noqa: BLE001
        log(f"!! 失败: {type(e).__name__}: {str(e)[:300]}")
        return 1
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
