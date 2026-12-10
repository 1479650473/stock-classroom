# -*- coding: utf-8 -*-
"""舆情雷达 —— 接 DeepSeek Search API 抓个股/板块新闻，并用风险词标注「可能暴雷」。

## 为什么做这个
2026-10-22：持仓 002659 单日 −7.63%（大盘 −1.5%/深证 −3%/创业板 −4.4% 的系统性下跌），
但**更根本的问题是：我们的「排雷」只查基本面（盈利/负债/ST/立案），完全看不到消息面。**
一条减持/业绩预告/问询函就能让个股单日大跌，而系统里没有任何一环会因此报警。

→ 本模块把「消息面」做成软件的一等公民：可查询、可缓存、可按风险词打标、可展示。

## 数据源
DeepSeek 自研搜索引擎：
  POST https://api.deepseek.com/v1/tools/search
  · 计费：**每 1000 次成功请求 5 元**（失败/无结果不计费）
  · QPS 100
  · 返回字段：title/url/snippet/summary/date/authority/rerank_score

因为按次计费，这里**必须缓存**（默认 30 分钟），避免页面刷新反复扣费。

## Key 的读取顺序（都不落代码、不进 git）
1. 环境变量 `DEEPSEEK_API_KEY`
2. `shared_workspace/tools/.ds_search_key`（单行纯文本，位于所有 git 仓库之外）

## 风险词标注（为什么这么设计）
不是"让模型判断利空"，而是**先做可解释的规则打标**：
命中「立案/调查/减持/亏损/退市/问询/处罚/质押/诉讼/预亏/停牌」等词 → 标 `risk`。
这样每条风险都有**出处词**，不会出现"模型说有利空"这种无法验证的结论。
"""
import hashlib
import json
import os
import time
import urllib.error
import urllib.request

from flask import Blueprint, request

from ..envelope import ok, err

bp = Blueprint("news", __name__, url_prefix="/api/news")

API = "https://api.deepseek.com/v1/tools/search"
# 缓存目录：backend/cache/news
_CACHE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "cache", "news")
_TTL = 1800  # 30 分钟

# 风险词 → 分类（用于给新闻打标，全部可解释、可回溯到具体词）
RISK_WORDS = {
    "监管": ["立案", "调查", "问询函", "警示函", "监管函", "处罚", "违规", "处罚决定", "纪律处分"],
    "业绩": ["预亏", "亏损", "业绩下滑", "净利下降", "商誉减值", "计提", "下修", "预减"],
    "资金": ["减持", "质押", "平仓", "司法拍卖", "冻结", "资金占用", "担保逾期", "违约"],
    "退市": ["退市", "ST", "*ST", "暂停上市", "面值退市", "财务造假"],
    "诉讼": ["诉讼", "仲裁", "起诉", "被执行", "失信"],
    "经营": ["停产", "停工", "失控", "辞职", "离职", "解散", "清算"],
}


def _api_key() -> str | None:
    k = os.environ.get("DEEPSEEK_API_KEY")
    if k:
        return k.strip()
    # 退回到 shared_workspace/tools/.ds_search_key（在 repo 之外，不随 git 发布）
    # 用「向上找 shared_workspace」而不是数 dirname 层数 —— 后者极易算错
    # （本文件在 <root>/projects/stock-classroom/backend/api/blueprints/news.py，
    #  到 <root> 要走 6 层，第一版少算 2 层导致读不到 key）。
    d = os.path.dirname(os.path.abspath(__file__))
    for _ in range(8):
        cand = os.path.join(d, "shared_workspace", "tools", ".ds_search_key")
        if os.path.isfile(cand):
            try:
                return open(cand, encoding="utf-8").read().strip() or None
            except Exception:
                return None
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return None


def _cache_path(query: str, count: int) -> str:
    h = hashlib.sha1(f"{query}|{count}".encode("utf-8")).hexdigest()[:16]
    return os.path.join(_CACHE, f"{h}.json")


def _cache_get(query: str, count: int):
    p = _cache_path(query, count)
    if not os.path.isfile(p):
        return None
    try:
        d = json.load(open(p, encoding="utf-8"))
        if time.time() - d.get("_ts", 0) > _TTL:
            return None
        return d
    except Exception:
        return None


def _cache_put(query: str, count: int, data: dict):
    try:
        os.makedirs(_CACHE, exist_ok=True)
        d = dict(data)
        d["_ts"] = time.time()
        d["_query"] = query
        json.dump(d, open(_cache_path(query, count), "w", encoding="utf-8"),
                  ensure_ascii=False, indent=1)
    except Exception:
        pass


def search_raw(query: str, count: int = 10, need_content: bool = False) -> dict:
    """调 DeepSeek Search（带 30 分钟磁盘缓存）。返回 {results: [...], cached: bool}。"""
    cached = _cache_get(query, count)
    if cached is not None:
        cached["cached"] = True
        return cached
    key = _api_key()
    if not key:
        raise RuntimeError("未配置 DeepSeek API Key（环境变量 DEEPSEEK_API_KEY 或 "
                           "shared_workspace/tools/.ds_search_key）")
    body = json.dumps({"query": query, "count": max(1, min(50, count)),
                       "need_content": bool(need_content)}).encode("utf-8")
    req = urllib.request.Request(
        API, data=body, method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise RuntimeError(f"Search API HTTP {e.code}: {detail}") from e
    data["cached"] = False
    _cache_put(query, count, data)
    return data


def tag_risks(results: list[dict]) -> list[dict]:
    """给每条结果打风险标签 —— 命中词一并返回，保证结论可追溯。"""
    out = []
    for r in results or []:
        text = " ".join(str(r.get(k) or "") for k in ("title", "snippet", "summary"))
        hits = []
        cats = set()
        for cat, words in RISK_WORDS.items():
            for w in words:
                if w in text:
                    hits.append(w)
                    cats.add(cat)
        item = dict(r)
        item["risk_hits"] = sorted(set(hits))
        item["risk_cats"] = sorted(cats)
        item["is_risk"] = bool(hits)
        out.append(item)
    # 有风险的排前面，其次按 rerank_score
    out.sort(key=lambda x: (not x["is_risk"], -(x.get("rerank_score") or 0)))
    return out


def _brief(item: dict) -> dict:
    """裁剪返回字段，别把整页正文塞给前端。"""
    return {
        "title": item.get("title"),
        "url": item.get("url"),
        "snippet": item.get("snippet"),
        "summary": item.get("summary"),
        "site_name": item.get("site_name"),
        "date": item.get("date"),
        "authority": item.get("authority"),
        "rerank_score": item.get("rerank_score"),
        "risk_hits": item.get("risk_hits") or [],
        "risk_cats": item.get("risk_cats") or [],
        "is_risk": bool(item.get("is_risk")),
    }


def stock_news(code: str, name: str = "", count: int = 10) -> dict:
    """个股舆情：名称+代码搜索，另加一条「风险词」定向搜索提高负面召回。"""
    code = str(code).zfill(6)
    tag = f"{name} {code}".strip() if name else code
    main_q = f"{tag} 公告 新闻"
    risk_q = f"{tag} 减持 OR 立案 OR 亏损 OR 问询函 OR 退市 OR 处罚"
    results = []
    errors = []
    try:
        d1 = search_raw(main_q, count)
        results.extend(d1.get("results") or [])
    except Exception as e:
        errors.append(str(e))
    try:
        d2 = search_raw(risk_q, min(10, count))
        results.extend(d2.get("results") or [])
    except Exception as e:
        errors.append(str(e))
    # 按 url 去重
    seen, uniq = set(), []
    for r in results:
        u = r.get("url")
        if u and u in seen:
            continue
        seen.add(u)
        uniq.append(r)
    tagged = tag_risks(uniq)
    return {
        "code": code,
        "name": name,
        "queries": [main_q, risk_q],
        "total": len(tagged),
        "risk_count": sum(1 for x in tagged if x["is_risk"]),
        "items": [_brief(x) for x in tagged[:max(count, 10)]],
        "errors": errors,
    }


# ── 路由 ────────────────────────────────────────────────────────────────

@bp.route("/health")
def health():
    k = _api_key()
    return ok({
        "configured": bool(k),
        "key_tail": (k[-4:] if k else None),
        "cache_dir": _CACHE,
        "ttl_sec": _TTL,
        "pricing": "DeepSeek Search：每 1000 次成功请求 5 元（失败/无结果不计费）",
    })


@bp.route("/briefing")
def briefing():
    """**盘前舆情简报** —— 把「当前持仓 + 买入候选」的舆情一次查完并汇总风险。

    ## 为什么接进盘前流程
    2026-10-22 教训：系统的排雷（risk_check）只查基本面，消息面是空白。
    盘前决策卡只显示 rank/FF/排雷，**看不到"这只票最近有没有减持/诉讼/业绩预警"**。
    本接口把消息面直接并进盘前视角。

    ## 口径
    · 标的来源与行动卡一致：持仓取 `load_position()`，买入候选取最新决策里
      `ff_ok=True` 且 pred 最高者（与策略选股口径保持同源，不另立一套）
    · 每个标的两条搜索（主查询 + 风险词定向），结果按 URL 去重
    · 有 30 分钟缓存，盘前反复打开不会重复计费

    查询参数：`count` 每只股票取几条（默认 6，1~10）
    """
    count = request.args.get("count", type=int) or 6
    count = max(1, min(10, count))
    out = {"stocks": [], "errors": []}
    try:
        from .. import strategy_source as ss
    except Exception as e:
        return err(500, "import_failed", str(e))

    # 名称解析：持仓记录里没有名称，从决策/池子补（否则界面上只显示代码）
    def _name_of(code: str) -> str:
        c = str(code).zfill(6)
        try:
            for it in (ss.load_decision() or {}).get("items") or []:
                if str(it.get("code")).zfill(6) == c and it.get("name"):
                    return it["name"]
        except Exception:
            pass
        try:
            return (ss.load_pool() or {}).get(c, {}).get("name") or ""
        except Exception:
            return ""

    targets = []
    # 1) 持仓
    try:
        pos = ss.load_position() or {}
        if pos.get("code"):
            code = str(pos["code"]).zfill(6)
            targets.append({"code": code,
                            "name": pos.get("name") or _name_of(code),
                            "role": "持仓"})
    except Exception as e:
        out["errors"].append(f"读取持仓失败: {e}")

    # 2) 买入候选（与行动卡同源：最新决策中 ff_ok=True 的最高 pred）
    try:
        dec = ss.load_decision()
        items = (dec or {}).get("items") or []
        cand = [x for x in items if x.get("ff_ok")]
        cand.sort(key=lambda x: -(x.get("pred") or 0))
        if cand:
            c = cand[0]
            targets.append({"code": str(c["code"]).zfill(6),
                            "name": c.get("name") or "",
                            "role": "买入候选", "rank": c.get("rank")})
    except Exception as e:
        out["errors"].append(f"读取决策失败: {e}")

    for t in targets:
        try:
            d = stock_news(t["code"], t["name"], count)
            # 简报只保留风险条 + 前几条，避免响应过大
            risk_items = [it for it in d["items"] if it["is_risk"]][:5]
            out["stocks"].append({
                "code": t["code"], "name": t["name"], "role": t.get("role"),
                "rank": t.get("rank"),
                "total": d["total"],
                "risk_count": d["risk_count"],
                "risk_items": risk_items,
                "top_items": d["items"][:3],
                "errors": d.get("errors") or [],
            })
        except Exception as e:
            out["stocks"].append({"code": t["code"], "name": t.get("name"),
                                  "role": t.get("role"), "error": str(e),
                                  "risk_items": [], "top_items": []})
    out["risk_total"] = sum(s.get("risk_count") or 0 for s in out["stocks"])
    out["note"] = ("风险标签为规则打标（命中风险词），会有误报，必须点开原文核对；"
                   "结果缓存 30 分钟，按次计费 5 元/千次")
    return ok(out)


@bp.route("/search")
def search():
    """通用搜索：?q=关键词&count=10&content=0"""
    q = (request.args.get("q") or "").strip()
    if not q:
        return err(400, "bad_query", "q 不能为空")
    if len(q) > 128:
        return err(400, "bad_query", "q 最长 128 字符")
    count = request.args.get("count", type=int) or 10
    need = request.args.get("content", "0") in ("1", "true", "yes")
    try:
        d = search_raw(q, count, need)
    except Exception as e:
        return err(502, "search_failed", str(e))
    tagged = tag_risks(d.get("results") or [])
    return ok({
        "query": q,
        "cached": d.get("cached", False),
        "total": len(tagged),
        "items": [_brief(x) for x in tagged],
    })


@bp.route("/stock/<code>")
def stock(code):
    """个股舆情：?name=凯文教育&count=10"""
    if not (code.isdigit() and len(code) == 6):
        return err(400, "bad_code", "code 需为 6 位数字")
    name = (request.args.get("name") or "").strip()
    count = request.args.get("count", type=int) or 10
    try:
        return ok(stock_news(code, name, count))
    except Exception as e:
        return err(502, "search_failed", str(e))


@bp.route("/batch", methods=["POST"])
def batch():
    """批量舆情（给持仓/候选一起查）：body {"stocks":[{"code","name"}...]}"""
    body = request.get_json(silent=True) or {}
    stocks = body.get("stocks") or []
    if not isinstance(stocks, list) or not stocks:
        return err(400, "bad_body", 'body 需要 {"stocks":[{"code":"002659","name":"凯文教育"}]}')
    if len(stocks) > 5:
        return err(400, "too_many", "一次最多 5 只（控制调用量）")
    out = []
    for s in stocks:
        c = str(s.get("code") or "").strip()
        if not (c.isdigit() and len(c) == 6):
            continue
        try:
            out.append(stock_news(c, str(s.get("name") or ""), 8))
        except Exception as e:
            out.append({"code": c, "name": s.get("name"), "error": str(e), "items": []})
    return ok({"stocks": out})
