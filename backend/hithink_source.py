# -*- coding: utf-8 -*-
"""同花顺官方金融数据服务（fuyao / hithink-finance）的最小只读客户端。

为什么接它
----------
1. **口径权威化**：Market Dumps 提供「全市场 10 年**未复权**日K + **全历史复权事件**
   （分红/送股/配股）」。我们主库目前只有 qfq（基准随除权漂移，历史上已因此对齐困难），
   有了原始价 + 事件，可以自己推算任意复权口径，并校验现有 qfq。
2. **补空白数据类型**：财务报表三大表、指数成分、估值快照、炸板/连板/热榜/异动、集合竞价。
3. **K线第二数据源**：周检长期报「日K只有一个源」，这是官方第二源。

不提供：分钟K / tick / Level-2 / 港股美股 / 宏观 / 公告原文（公告我们已有 notices.db）。

鉴权
----
所有 `/api/**` 需要请求头 `X-api-key`。Key 获取路径见 `docs/HITHINK_SOURCE.md`。
本机读取顺序：环境变量 `HITHINK_API_KEY` → `shared_workspace/tools/.hithink_key`。

约定
----
* 统一响应信封：`{code, message, request_id, data}`，**HTTP 恒 200**，业务错误看 `code`。
* 限流：HTTP 429 或 `code=4001`；本模块内置最小请求间隔 + 429 退避。
* 历史K线：单只、仅日线、窗口 ≤10 年；`adjust` ∈ {none, forward, backward}。
* 估值/竞价等批量接口：单次最多 100 个 thscode。
* Market Dumps：先签名拿 S3 预签名 URL（约 5 分钟有效），再下载 Parquet。
  注意 `code=2003` = 该 capability 未开通（dump 权限需单独申请）。
"""
from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request

BASE_URL = "https://fuyao.aicubes.cn"
TIMEOUT = 30.0
MIN_INTERVAL = 0.25          # 秒；避免触发动态限流
_KEY_CANDIDATES = (
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                 "..", "..", "shared_workspace", "tools", ".hithink_key"),
)

_last_call = 0.0


class HithinkError(RuntimeError):
    def __init__(self, code, message, path=""):
        self.code = code
        self.message = message
        self.path = path
        super().__init__(f"hithink code={code} {message} ({path})")


def api_key() -> str | None:
    k = os.environ.get("HITHINK_API_KEY", "").strip()
    if k:
        return k
    for p in _KEY_CANDIDATES:
        p = os.path.abspath(p)
        if os.path.exists(p):
            try:
                v = open(p, encoding="utf-8").read().lstrip("\ufeff").strip()
                if v:
                    return v
            except Exception:  # noqa: BLE001
                pass
    return None


def _throttle() -> None:
    global _last_call
    dt = time.time() - _last_call
    if dt < MIN_INTERVAL:
        time.sleep(MIN_INTERVAL - dt)
    _last_call = time.time()


def request(path: str, params: dict | None = None, retries: int = 3) -> dict:
    """GET /api…，返回 data 字段。失败抛 HithinkError。"""
    key = api_key()
    url = BASE_URL + path
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    headers = {"Accept": "application/json"}
    if key:
        headers["X-api-key"] = key
    last_err = None
    for attempt in range(retries):
        _throttle()
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                body = r.read().decode("utf-8", "replace")
                status = r.status
        except Exception as e:  # noqa: BLE001  网络层
            last_err = e
            time.sleep(1.5 * (attempt + 1))
            continue
        try:
            env = json.loads(body)
        except Exception:  # noqa: BLE001
            raise HithinkError(-1, f"非 JSON 响应(HTTP {status}): {body[:120]}", path) from None
        code = env.get("code")
        if code == 0:
            return env.get("data") or {}
        # 限流退避
        if code == 4001 or status == 429:
            time.sleep(3.0 * (attempt + 1))
            last_err = HithinkError(code, env.get("message") or "rate limited", path)
            continue
        raise HithinkError(code, env.get("message") or "", path)
    if isinstance(last_err, HithinkError):
        raise last_err
    raise HithinkError(-2, f"重试 {retries} 次仍失败: {last_err}", path)


# ─────────────────────────── 连通性 / 鉴权自检 ───────────────────────────

def check() -> dict:
    """不带业务参数地探一次，用于判断 ① 网络 ② Key ③ dump 权限。"""
    out = {"base_url": BASE_URL, "key_present": bool(api_key())}
    probes = {
        "prices_snapshot": ("/api/a-share/prices/snapshot", {"thscodes": "600519.SH"}),
        "calendar": ("/api/a-share/calendar/trading-days", None),
        "dump_daily_k": ("/api/dump/market-dumps/daily-k/download-url", None),
    }
    for name, (path, params) in probes.items():
        try:
            request(path, params, retries=1)
            out[name] = "OK"
        except HithinkError as e:
            out[name] = f"code={e.code} {e.message[:60]}"
        except Exception as e:  # noqa: BLE001
            out[name] = f"{type(e).__name__}: {str(e)[:60]}"
    return out


# ─────────────────────────── 数据接口 ───────────────────────────

def prices_historical(thscode: str, start_ms: int, end_ms: int, adjust: str = "forward") -> list:
    """单只日K。窗口 ≤10 年。返回 [{date_ms, open_price, ...}]。"""
    d = request("/api/a-share/prices/historical",
                {"thscode": thscode, "interval": "1d", "start": start_ms,
                 "end": end_ms, "adjust": adjust})
    return d.get("item") or []


def valuations_snapshot(thscodes: list) -> list:
    """批量估值快照（PE/PB/PS/PCF）。单次 ≤100 个 thscode。"""
    if len(thscodes) > 100:
        raise ValueError("单次最多 100 个 thscode，请分批")
    d = request("/api/a-share/valuations/snapshot",
                {"thscodes": ",".join(thscodes)})
    return d.get("item") or []


def financials(thscode: str, kind: str = "income", limit: int = 20,
               start_ms: int | None = None, end_ms: int | None = None) -> list:
    """财务报表。kind ∈ {income, balance, cashflow, indicators}；limit ∈ [1,20] 期。"""
    path = {"income": "/api/a-share/financials/income-statements",
            "balance": "/api/a-share/financials/balance-sheets",
            "cashflow": "/api/a-share/financials/cash-flow-statements",
            "indicators": "/api/a-share/financials/indicators"}[kind]
    if start_ms is not None and end_ms is not None:
        params = {"thscode": thscode, "start": start_ms, "end": end_ms}
    else:
        params = {"thscode": thscode, "limit": limit}
    return request(path, params).get("item") or []


def index_constituents(index_code: str) -> list:
    """指数/同花顺板块成分股（当前成分）。"""
    return request("/api/a-share-index/constituents/ths-stock-list",
                   {"thscode": index_code}).get("item") or []


DUMP_PATHS = {
    "daily-k": "/api/dump/market-dumps/daily-k/download-url",           # 全市场 10 年未复权日K
    "daily-k-10d": "/api/dump/market-dumps/daily-k-10d/download-url",   # 最近 10 交易日
    "adjustment-factors": "/api/dump/market-dumps/adjustment-factors/download-url",
}


def dump_presigned_url(kind: str = "daily-k") -> str:
    """取 Market Dumps 的 S3 预签名 URL（约 5 分钟有效，立即下载，不要持久化）。

    注意：需要账号具备「全市场 dump 权限」，否则 code=2003。
    """
    d = request(DUMP_PATHS[kind])
    url = d.get("presigned_url")
    if not url:
        raise HithinkError(-3, f"响应无 presigned_url: {str(d)[:120]}", DUMP_PATHS[kind])
    return url


if __name__ == "__main__":
    import sys
    print(json.dumps(check(), ensure_ascii=False, indent=1))
    if "--download" in sys.argv:
        kind = "daily-k"
        for i, a in enumerate(sys.argv):
            if a == "--kind" and i + 1 < len(sys.argv):
                kind = sys.argv[i + 1]
        print("presigned:", dump_presigned_url(kind)[:120] + "…")
