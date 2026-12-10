# -*- coding: utf-8 -*-
"""Alpha Lab · 研究主管（Director）—— 让内置 agent 自主跑一轮完整研究。

它不是"让 LLM 随便写个公式然后吹结果"，而是：
    读上下文（历史课题/结论/数据窗口）
      → 写一份**预注册规格**（可被推翻的假设 + 预算 + 判定门）
      → 冻结（算 manifest）
      → 跑（GA vs 同预算随机 + 样本外 + 成本 + canary）
      → 审计（A1..A9 硬检查）
      → 写研究日志（必须如实引用审计判定，不许把 fail 说成"有潜力"）

护栏（在代码里强制，不靠 prompt 自觉）：
  · 预算上限：pop ≤ 48 / gens ≤ 12 / codes ≤ 240 / 种子固定 3 个；
  · 窗口不得越过预留盲测（2026-01-01 起）；
  · agent 输出不合规 → 回退到模板规格并记录，不让脏 spec 进注册表；
  · 单次请求最多 3 轮，且每轮假设必须不同。
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Dict, List, Optional

from . import registry as REG
from . import service as SVC
from . import spec as SPEC

AGENT_SPEC_LIMITS = {
    "pop_max": 48, "gens_max": 12, "codes_max": 240,
    "seeds": [7, 2026, 3407],
    "window_min_start": "2020-01-01",
    "window_max_end": "2025-12-31",
}

_SYSTEM = """你是「Alpha Lab」的因子研究主管，在一个 A 股量化研究软件里工作。
你的唯一目标是**得出经得起审计的结论**，不是"搜出好看的因子"。

【硬性纪律 —— 违反任何一条，这一轮研究作废】
1. 先写可被推翻的假设（hypothesis）：必须包含"如果结果为 X，说明 Y 不成立"这类可证伪表述。
2. 只能调参，不能改口径：切分规则、标签定义、基准、成本口径、判定门都是固定的。
3. 绝对不许碰预留盲测区间（2026-01-01 及以后）；你的 window.end 必须 ≤ 2025-12-31。
4. 预算必须克制：这是 CPU 遗传搜索，一次运行约 1-4 分钟；
   pop 16~48、gens 4~12、codes 60~240、种子固定 [7,2026,3407]。
5. 对照必须是**同预算随机搜索**（系统自动执行，你不用操心），所以你的假设要能回答：
   "GA 比随机多出来的那点搜索智能，到底值不值？"
5b. 假设里的数值门槛必须写进 decision.min_mean_diff，单位是**小数收益**：
   要 +2pp 就写 0.02（不是 2.0，也不是 "2%"）。审计会把 decision.min_mean_diff 当硬门槛，
   文本里写了但字段里没写 = 没有预注册门槛。
6. 如果结果跑输随机，你必须直说"没有增量"，并提出一个更小的验证实验或建议关闭方向。
   禁止用"有潜力/接近显著/样本不足"给负结论涂脂抹粉。

【输出格式】只输出一个 JSON 对象（不要 markdown 代码块、不要解释文字）：
{
  "title": "≤40字标题",
  "hypothesis": "≥40字、可证伪的假设（含阈值与失败含义）",
  "universe": {"codes": 180, "min_amount": 50000000, "exclude_st": true, "as_of": "2021-07-01"},
  "window": {"start": "2021-07-01", "end": "2025-06-30", "train_ratio": 0.8, "embargo_days": 10},
  "search": {"pop": 32, "gens": 8, "max_nodes": 10, "top": 5},
  "evaluation": {"topk": 20, "hold": 5, "cost_one_way_bp": 5.0, "sensitivity_bp": [2.0, 5.0, 8.0]},
  "seeds": [7, 2026, 3407],
  "decision": {"require_beats_random": true, "min_mean_diff": 0.02,
                "min_positive_seed_ratio": 0.66, "min_oos_days": 120},
  "exploratory": false,
  "notes": "为什么这样设计（一句话）"
}
"""

_SUMMARY_SYSTEM = """你是量化研究主管，正在为一次因子搜索结果写**研究日志**。
要求：
- 先给结论，并明确引用审计判定（pass / weak / fail）；pass 也只能说"可进入下一轮"，不能说"有 alpha"；
- 用数字说话：GA−随机 配对差、种子胜率、样本外天数、成本敏感性、canary IC 跌幅；
- 指出这次实验**不能证明什么**；
- 最后给"下一步"：要么一个更小的验证实验（写清判据），要么"建议关闭该方向"。
- 300 字以内，中文，不要客套话；
- **不要使用 markdown 标记**（不要用 ** 加粗、不要标题符号），纯文本即可（页面按纯文本渲染）。"""


# ─────────────────────────── LLM 调用 ───────────────────────────

def _llm():
    """返回 (LLMClient 类, LLMError 类) —— 注意是**类**，调用方自己实例化。"""
    from ..agent.llm_client import LLMClient, LLMError
    return LLMClient, LLMError


def _complete(client, system: str, user: str, budgets=(2000, 4000),
              temperature: float = 0.4) -> str:
    """调 LLM 并保证拿到非空文本。

    deepseek-flash 是推理模型：token 预算先被 reasoning 吃掉，content 才输出；
    预算太小会得到空串（finish_reason=length）。所以按 2000→4000 逐级重试。
    """
    for mt in budgets:
        try:
            txt = client.complete(system, user, max_tokens=int(mt), temperature=temperature)
        except Exception:
            txt = ""
        if txt and txt.strip():
            return txt.strip()
    return ""


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    """从 LLM 输出里抠出第一个完整的 JSON 对象（容忍前后废话/代码块）。"""
    if not text:
        return None
    s = text.strip()
    # 去掉 ```json ``` 包裹
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.S)
    if m:
        s = m.group(1)
    start = s.find("{")
    if start < 0:
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(s)):
        ch = s[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(s[start:i + 1])
                except json.JSONDecodeError:
                    return None
    return None


def build_context(memory: int = 6) -> str:
    """给 LLM 的上下文：最近课题 + 审计结论 + 数据窗口提示。"""
    recent = REG.recent_for_context(memory)
    stats = REG.stats()
    lines = [
        f"注册表现状：共 {stats.get('total', 0)} 个课题，"
        f"按状态 {stats.get('by_state', {})}，按判定 {stats.get('by_verdict', {})}。",
        "",
        "最近课题（越靠前越新）：",
    ]
    if not recent:
        lines.append("  （还没有课题，这是第一次）")
    for r in recent:
        gv = r.get("ga_vs_random")
        gv_s = f"{gv * 100:+.2f}pp" if isinstance(gv, (int, float)) else "无数据"
        lines.append(
            f"  · #{r['id']} [{r['state']}/{r['verdict']}] {r['title']}"
            f"（{r['created_by']}）GA−随机={gv_s}；假设：{r['hypothesis'][:120]}")
    lines += [
        "",
        "可用的数据窗口：2021-07-01 ~ 2025-12-31（2026 起为预留盲测，禁用）。",
        "提示：A 股中盘池（codes 150~220、min_amount 5e7）通常比大盘池更有区分度；",
        "hold 5~10 日是常见持有期；成本 5bp 单边；样本外天数要 ≥120。",
        "请基于以上写下一个**与历史课题不同**的假设。",
    ]
    return "\n".join(lines)


def _sanitize_agent_spec(raw: Dict[str, Any], goal: str = "") -> Dict[str, Any]:
    """把 agent 输出夹到允许范围内（越界就改写，不报错；改写会记在 notes 里）。"""
    spec = json.loads(json.dumps(raw, ensure_ascii=False))  # deep copy
    lim = AGENT_SPEC_LIMITS
    notes = [spec.get("notes") or ""]

    u = spec.setdefault("universe", {})
    u["codes"] = min(int(u.get("codes") or 180), lim["codes_max"])
    u["codes"] = max(u["codes"], 60)
    u.setdefault("min_amount", 5e7)
    u.setdefault("exclude_st", True)
    u.setdefault("include_bj", False)
    if not u.get("as_of"):
        u["as_of"] = (spec.get("window") or {}).get("start") or "2021-07-01"

    w = spec.setdefault("window", {})
    w.setdefault("start", "2021-07-01")
    w.setdefault("end", "2025-06-30")
    w["end"] = min(str(w["end"]), lim["window_max_end"])
    if str(w["start"]) < lim["window_min_start"]:
        w["start"] = lim["window_min_start"]
        notes.append("窗口起点被夹到 2020-01-01（agent 越界）")
    w.setdefault("train_ratio", 0.8)
    w.setdefault("embargo_days", 10)

    s = spec.setdefault("search", {})
    s["pop"] = min(max(int(s.get("pop") or 32), 16), lim["pop_max"])
    s["gens"] = min(max(int(s.get("gens") or 8), 4), lim["gens_max"])
    s.setdefault("max_nodes", 10)
    s.setdefault("top", 5)
    s.pop("seed", None)  # 种子由 seeds 决定

    ev = spec.setdefault("evaluation", {})
    ev.setdefault("topk", 20)
    ev.setdefault("hold", 5)
    ev.setdefault("cost_one_way_bp", 5.0)
    if not ev.get("sensitivity_bp"):
        ev["sensitivity_bp"] = [2.0, 5.0, 8.0]
    spec["seeds"] = list(lim["seeds"])
    spec["exploratory"] = False
    spec["engine"] = "ga_numpy"
    dec = spec.setdefault("decision", {})
    dec.setdefault("require_beats_random", True)
    try:
        mmd = float(dec.get("min_mean_diff") or 0.0)
    except (TypeError, ValueError):
        mmd = 0.0
    if abs(mmd) > 0.5:
        # 模型常把 "+2pp" 写成 2.0；按百分数误写解释，并留痕
        fixed = mmd / 100.0
        notes.append(f"min_mean_diff 由 {mmd} 修正为 {fixed:.4f}（按百分数误写处理）")
        mmd = fixed
    dec["min_mean_diff"] = max(-0.5, min(0.5, mmd))
    dec.setdefault("min_positive_seed_ratio", 0.66)
    spec.setdefault("reserved_holdout", dict(SPEC.DEFAULT_RESERVED_HOLDOUT))

    if goal:
        notes.append(f"目标：{goal}")
    spec["notes"] = "；".join(n for n in notes if n)[:400]
    return spec


def propose(goal: str = "") -> Dict[str, Any]:
    """让 LLM 写规格；失败则回退模板（并在 notes 里标明）。"""
    fallback_used = False
    raw_text = ""
    model = None
    try:
        LLMClient, LLMError = _llm()
        client = LLMClient()
        model = getattr(client, "model", None)
        user = build_context() + (f"\n\n本轮研究目标（用户提出，必须优先满足）：{goal}" if goal else "")
        raw_text = _complete(client, _SYSTEM, user, budgets=(2000, 4000), temperature=0.5)
        if not raw_text:
            fallback_used = True
            raw_text = "LLM 返回空文本（可能是推理模型 reasoning 吃光了 token 预算）"
    except Exception as e:  # 无 key / 网络失败 → 回退
        fallback_used = True
        raw_text = f"LLM 调用失败：{type(e).__name__}: {e}"

    raw = _extract_json(raw_text)
    if not isinstance(raw, dict):
        fallback_used = True
        raw = SPEC.default_spec()

    spec = _sanitize_agent_spec(raw, goal)
    if fallback_used:
        spec["notes"] = ("（agent 输出不合规，已回退到模板规格）" + spec.get("notes", ""))[:400]
    return {
        "spec": spec,
        "fallback_used": fallback_used,
        "raw_text": raw_text[:4000],
        "llm_ok": not fallback_used,
        "model": model,
    }


def summarize(study: Dict[str, Any], result: Dict[str, Any], audit: Dict[str, Any]) -> str:
    """让 LLM 写研究日志（失败则用确定性文字，保证永远有记录）。"""
    aggr = result.get("aggregate") or {}
    can = result.get("canary") or {}
    ctx = result.get("context") or {}
    facts = {
        "title": study.get("title"),
        "hypothesis": study.get("hypothesis"),
        "verdict": audit.get("verdict"),
        "verdict_label": audit.get("verdict_label"),
        "audit_reason": audit.get("reason"),
        "failed_checks": [c["id"] + " " + c["name"] for c in audit.get("checks") or []
                          if c.get("level") == "fail"],
        "warn_checks": [c["id"] + " " + c["name"] for c in audit.get("checks") or []
                        if c.get("level") == "warn"],
        "ga_minus_random_mean": aggr.get("ga_minus_random_mean"),
        "ga_wins": aggr.get("ga_wins"), "n_seeds": aggr.get("n_seeds"),
        "oos_days": ctx.get("oos_days"), "window": f"{ctx.get('start')}~{ctx.get('end')}",
        "per_seed_diff": aggr.get("ga_minus_random_by_seed"),
        "causality_ok": (result.get("causality") or {}).get("ok"),
        "causality_points": [p.get("date") for p in
                             (result.get("causality") or {}).get("points") or []],
        "canary_ic_drop_stats": can.get("drop_ratio"),
        "canary_noise_floor": can.get("noise_floor"),
        "cost_rows": [{"bp": r.get("bp"), "ex_ann": r.get("ex_ann")}
                      for r in (result.get("cost_sensitivity") or {}).get("rows") or []],
        "bench_ann_oos": aggr.get("bench_ann_oos"),
    }
    try:
        LLMClient, LLMError = _llm()
        client = LLMClient()
        text = _complete(client, _SUMMARY_SYSTEM,
                         "以下是本次实验的结构化事实，请据此写研究日志：\n"
                         + json.dumps(facts, ensure_ascii=False, indent=1),
                         budgets=(1200, 2400), temperature=0.4)
        if text.strip():
            return text.strip()[:1200]
    except Exception:
        pass
    # 确定性兜底
    gv = aggr.get("ga_minus_random_mean")
    gv_s = f"{gv * 100:+.2f}pp" if isinstance(gv, (int, float)) else "无数据"
    return (
        f"结论：{audit.get('verdict_label')}（{audit.get('reason')}）。"
        f"GA−随机 配对差均值 {gv_s}，种子胜率 {aggr.get('ga_wins')}/{aggr.get('n_seeds')}，"
        f"样本外 {ctx.get('oos_days')} 天，canary IC 跌幅 "
        f"{(can.get('drop_ratio') or 0) * 100:.0f}%。"
        f"注意：即使 pass 也只代表可进入下一轮，不代表有可交易 alpha。"
    )


# ─────────────────────────── 一轮完整研究 ───────────────────────────

def run_cycle(goal: str = "", cycles: int = 1,
              progress: Optional[Callable] = None) -> Dict[str, Any]:
    cycles = max(1, min(3, int(cycles or 1)))
    out: List[Dict[str, Any]] = []
    seen_titles: List[str] = []
    t0 = time.time()

    def emit(msg: str, pct: int, **extra) -> None:
        if progress:
            try:
                progress({"msg": msg, "pct": max(0, min(100, pct)), **extra})
            except Exception:
                pass

    for i in range(cycles):
        base = int(100 * i / cycles)
        span = int(100 / cycles)
        emit(f"第 {i + 1}/{cycles} 轮：agent 正在写预注册规格 …", base + 2, cycle=i + 1)
        prop = propose(goal if i == 0 else
                       f"{goal}（上一轮结论见上下文；请提出不同的假设）")
        spec = prop["spec"]
        if spec["title"] in seen_titles:
            spec["title"] = spec["title"][:34] + f"·v{i + 1}"
        seen_titles.append(spec["title"])

        emit(f"第 {i + 1} 轮：创建课题并冻结（算 manifest）…", base + span * 20 // 100)
        st = SVC.create_study(spec, created_by="agent")
        st = SVC.freeze_study(st["id"])
        emit(f"第 {i + 1} 轮：开跑（{spec['search']['pop']}×{spec['search']['gens']} × "
             f"{len(spec['seeds'])} 种子 + 同预算随机）…", base + span * 25 // 100)

        def sub(p: Dict) -> None:
            sub_pct = base + span * 25 // 100 + int(span * 0.7 * (p.get("pct") or 0) / 100)
            emit(p.get("msg") or "运行中…", sub_pct, **_safe(p))

        try:
            res = SVC.run_sync(st["id"], progress=sub)
        except Exception as e:
            out.append({"cycle": i + 1, "study_id": st["id"], "title": spec["title"],
                        "error": f"{getattr(e, 'code', 'error')}: {getattr(e, 'message', str(e))}",
                        "llm_ok": prop["llm_ok"]})
            REG.add_note(st["id"], f"agent 轮次失败：{e}", "agent", "error")
            break

        emit(f"第 {i + 1} 轮：写研究日志 …", base + span * 92 // 100)
        try:
            note = summarize(st, res["result"], res["audit"])
        except Exception as e:
            note = f"（日志生成失败：{e}）"
        REG.add_note(st["id"], note, "agent", "analysis")

        study = REG.get_study(st["id"], with_children=False) or {}
        out.append({
            "cycle": i + 1,
            "study_id": st["id"],
            "title": study.get("title"),
            "hypothesis": study.get("hypothesis"),
            "verdict": res["audit"]["verdict"],
            "verdict_label": res["audit"]["verdict_label"],
            "reason": res["audit"]["reason"],
            "aggregate": res["result"].get("aggregate"),
            "canary": res["result"].get("canary"),
            "note": note,
            "llm_ok": prop["llm_ok"],
            "fallback_used": prop["fallback_used"],
            "model": prop.get("model"),
        })
        emit(f"第 {i + 1} 轮完成：{res['audit']['verdict_label']}", base + span)

    return {
        "cycles": out,
        "n_cycles": len(out),
        "goal": goal,
        "elapsed_sec": round(time.time() - t0, 1),
        "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _safe(p: Dict[str, Any]) -> Dict[str, Any]:
    """只把可 JSON 化的进度字段透传（避免 formula 等大对象进 SSE）。"""
    out = {}
    for k in ("seed", "best_formula", "universe", "split_date", "folds", "aggregate"):
        if k in p and p[k] is not None:
            out[k] = p[k]
    return out
