# -*- coding: utf-8 -*-
"""探测通达信（MIT：mootdx/tdxpy）能力：连通性/日线/分钟线深度/除权除息/财务。

用独立 venv:
  .\.tdx-venv\Scripts\python.exe scripts\tdx_probe.py
自选服务器（mootdx 默认 bestip 为空，必须显式给）：
  TDX_SERVER=124.71.187.122:7709
"""
import os
import time
import traceback

SERVERS = []
_env = os.environ.get("TDX_SERVER", "")
if _env and ":" in _env:
    h, p = _env.split(":")
    SERVERS.append((h, int(p)))
SERVERS += [("124.71.187.122", 7709), ("122.51.120.217", 7709)]


def hr(t):
    print("\n" + "=" * 78)
    print(t)


client = None
hr("1. 连通性")
from mootdx.quotes import Quotes

for sv in SERVERS:
    try:
        t0 = time.time()
        client = Quotes.factory(market="std", server=sv, timeout=10)
        q = client.quotes(symbol=["600519", "000001"])
        print(f"  [OK] {sv[0]}:{sv[1]}  connect={time.time()-t0:.1f}s  quotes={len(q)} 行")
        print(f"  列: {list(q.columns)[:16]}")
        if len(q):
            print(q.head(2).to_string()[:520])
        break
    except Exception as e:  # noqa: BLE001
        print(f"  [FAIL] {sv[0]}:{sv[1]}  {type(e).__name__}: {str(e)[:140]}")
        client = None
if client is None:
    print("所有服务器不可用 → 放弃")
    raise SystemExit(1)

hr("2. 日线（frequency=9）深度")
for off in (800, 2000, 8000):
    try:
        t0 = time.time()
        df = client.bars(symbol="600519", frequency=9, offset=off)
        n = 0 if df is None else len(df)
        rng = ""
        if n:
            d2 = df.reset_index()
            c0 = d2.columns[0]
            rng = f"  {d2[c0].iloc[0]} ~ {d2[c0].iloc[-1]}"
        print(f"  offset={off}: {n} 根{rng}  ({time.time()-t0:.1f}s)")
    except Exception as e:  # noqa: BLE001
        print(f"  offset={off}: ERR {type(e).__name__}: {str(e)[:110]}")

hr("3. 分钟线深度（0=5min, 1=15min, 2=30min, 3=60min, 7=1min, 8=1min）")
for freq, name in ((0, "5min"), (8, "1min"), (7, "1min-alt")):
    for off in (800, 8000):
        try:
            t0 = time.time()
            df = client.bars(symbol="600519", frequency=freq, offset=off)
            n = 0 if df is None else len(df)
            rng = ""
            if n:
                d2 = df.reset_index()
                c0 = d2.columns[0]
                rng = f"  {d2[c0].iloc[0]} ~ {d2[c0].iloc[-1]}"
            print(f"  {name} offset={off}: {n} 根{rng}  ({time.time()-t0:.1f}s)")
        except Exception as e:  # noqa: BLE001
            print(f"  {name} offset={off}: ERR {type(e).__name__}: {str(e)[:110]}")

hr("4. 除权除息 xdxr（对照我们的 adj_event）")
try:
    x = client.xdxr(symbol="600519")
    n = 0 if x is None else len(x)
    print(f"  返回 {n} 行")
    if n:
        print(f"  列: {list(x.columns)}")
        print(x.tail(5).to_string()[:700])
except Exception as e:  # noqa: BLE001
    print(f"  ERR {type(e).__name__}: {str(e)[:150]}")
    traceback.print_exc(limit=2)

hr("5. 财务 finance / F10")
for meth in ("finance", "F10"):
    try:
        f = getattr(client, meth)(symbol="600519")
        kind = type(f).__name__
        ln = len(f) if hasattr(f, "__len__") else "?"
        print(f"  {meth}: {kind} len={ln}")
        if hasattr(f, "head"):
            print(f.head(3).to_string()[:600])
        elif isinstance(f, dict):
            print(f"  keys: {list(f)[:12]}")
    except Exception as e:  # noqa: BLE001
        print(f"  {meth}: ERR {type(e).__name__}: {str(e)[:140]}")
