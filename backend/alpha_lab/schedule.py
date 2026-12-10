# -*- coding: utf-8 -*-
"""Alpha Lab · 定时研究（每日自动跑一轮 + 每周自动出周报）。

设计：
  · 与"AI 定时自主交易"(scheduler_bp) 互相独立：本模块只管**研究**，不碰交易/账户；
  · 每日任务：director.run_cycle(1)（写规格→冻结→跑→审计→日志），报告写 data/alpha_lab_reports/daily_YYYYMMDD.md；
  · 每周任务：汇总最近 7 天的课题（判定分布 / GA vs 随机 / 失败项），写 weekly_YYYY-Www.md；
  · 幂等：同一自然日/同一 ISO 周只跑一次（last_run_day / last_weekly_week）；
  · 所有结论都带「未经真正未来盲测，pass 也只代表可进入下一轮」的声明。
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

from ..api import jobman
from ..api.paths import DATA_DIR

CFG_PATH = os.path.join(str(DATA_DIR), "alpha_lab_schedule.json")
REPORT_DIR = os.path.join(str(DATA_DIR), "alpha_lab_reports")

_DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "at": "02:30",                 # 每日运行时间（本地时区）
    "cycles": 1,                   # 每天几轮（1~3）
    "goal": "",                    # 给 agent 的研究目标（可空）
    "weekly_enabled": True,
    "weekly_weekday": 7,           # ISO 星期几出周报（1=周一 … 7=周日）
    "weekly_at": "09:00",
    "last_run_day": "",
    "last_weekly_week": "",
    "last_job_id": "",
    "last_report": "",
    "last_weekly_report": "",
}

_LOCK = threading.Lock()
_THREAD: Optional[threading.Thread] = None
_STARTED = False


# ─────────────────────────── 配置 ───────────────────────────

def _load() -> Dict[str, Any]:
    cfg = dict(_DEFAULTS)
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f) or {})
    except (OSError, ValueError):
        pass
    return cfg


def _save(cfg: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(CFG_PATH), exist_ok=True)
    with open(CFG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)


def _parse_hhmm(s: str, default: str) -> tuple:
    try:
        h, m = str(s).split(":")
        h, m = int(h), int(m)
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except Exception:
        pass
    h, m = default.split(":")
    return int(h), int(m)


def _next_run_text(cfg: Dict[str, Any]) -> str:
    if not cfg.get("enabled"):
        return "未启用"
    h, m = _parse_hhmm(cfg.get("at"), "02:30")
    now = time.localtime()
    today = time.strftime("%Y-%m-%d", now)
    if time.strftime("%Y-%m-%d") == cfg.get("last_run_day"):
        return f"明天 {h:02d}:{m:02d}（今天已跑过）"
    target = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, h, m, 0, 0, 0, -1))
    if time.time() >= target:
        return "今天已到点（本轮调度器将尽快触发）"
    return f"今天 {h:02d}:{m:02d}"


def get_config() -> Dict[str, Any]:
    cfg = _load()
    return {
        **cfg,
        "next_run": _next_run_text(cfg),
        "enabled": bool(cfg.get("enabled")),
        "report_dir": REPORT_DIR,
        "reports": list_reports()[:12],
        "rules": [
            "每日任务只跑 1~3 轮 agent 研究；每轮都要预注册 + 审计，agent 无权宣布成功",
            "周报只汇总已有课题的判定，不新增结论、不改历史",
            "判定 pass 也只代表可进入下一轮，不代表可交易 alpha",
        ],
    }


def save_config(body: Dict[str, Any]) -> Dict[str, Any]:
    cfg = _load()
    for key in ("enabled", "at", "cycles", "goal", "weekly_enabled",
                "weekly_weekday", "weekly_at"):
        if key in body:
            cfg[key] = body[key]
    # 规范化
    cfg["enabled"] = bool(cfg.get("enabled"))
    cfg["weekly_enabled"] = bool(cfg.get("weekly_enabled"))
    cfg["cycles"] = max(1, min(3, int(cfg.get("cycles") or 1)))
    _parse_hhmm(cfg.get("at"), "02:30")
    try:
        wd = int(cfg.get("weekly_weekday") or 7)
    except (TypeError, ValueError):
        wd = 7
    cfg["weekly_weekday"] = max(1, min(7, wd))
    _parse_hhmm(cfg.get("weekly_at"), "09:00")
    _save(cfg)
    ensure_started()
    return get_config()


# ─────────────────────────── 报告生成 ───────────────────────────

def _md_header(title: str) -> str:
    return (f"# {title}\n\n"
            "> 自动生成（Alpha Lab 定时研究）。**未经真正未来盲测**；"
            "审计 pass 只代表可进入下一轮，不代表可交易 alpha。\n\n")


def _study_line(st: Dict[str, Any]) -> str:
    verdict = st.get("verdict") or "pending"
    icon = {"pass": "✅", "weak": "⚠️", "fail": "❌"}.get(verdict, "·")
    return (f"- {icon} **#{st['id']} {st.get('title', '')}** "
            f"（{st.get('state')} / {verdict}，{st.get('created_by')}，{st.get('created_at')}）\n"
            f"  - 判定理由：{(st.get('verdict_reason') or '')[:180]}\n")


def write_daily_report(cycle_result: Dict[str, Any], cfg: Dict[str, Any]) -> str:
    os.makedirs(REPORT_DIR, exist_ok=True)
    day = time.strftime("%Y%m%d")
    path = os.path.join(REPORT_DIR, f"daily_{day}.md")
    lines = [_md_header(f"Alpha Lab 每日研究 · {time.strftime('%Y-%m-%d')}"),
             f"- 触发方式：{'定时' if cfg.get('enabled') else '手动'}\n",
             f"- 研究目标：{cfg.get('goal') or '（未指定，由 agent 自行选题）'}\n",
             f"- 轮数：{cfg.get('cycles')}\n\n## 本轮结果\n\n"]
    cycles = (cycle_result or {}).get("cycles") or []
    if not cycles:
        lines.append("- 本轮没有产出（可能是引擎不可用或 LLM 未配置）\n")
    for c in cycles:
        icon = {"pass": "✅", "weak": "⚠️", "fail": "❌"}.get(c.get("verdict"), "·")
        lines.append(f"### {icon} 第 {c.get('cycle')} 轮 · 课题 #{c.get('study_id')}\n\n")
        lines.append(f"- 标题：{c.get('title')}\n")
        lines.append(f"- 判定：{c.get('verdict_label')} — {(c.get('reason') or '')[:220]}\n")
        agg = c.get("aggregate") or {}
        if agg:
            lines.append(f"- GA−随机 均值：{agg.get('ga_minus_random_mean')}，"
                         f"种子胜率 {agg.get('ga_wins')}/{agg.get('n_seeds')}，"
                         f"样本外 {agg.get('oos_days')} 天\n")
        note = (c.get("note") or "").strip()
        if note:
            lines.append(f"\n研究日志：\n\n> {note[:800]}\n")
        lines.append("\n")
    lines.append("\n## 结论纪律\n\n"
                 "- 本轮所有结论只对本次预注册规格成立；不得外推到其他窗口/预算/池。\n"
                 "- 负结果同样是有价值的证据：它说明在当前搜索空间/预算下该方向没有增量。\n")
    with open(path, "w", encoding="utf-8") as f:
        f.write("".join(lines))
    return path


def _recent_studies(days: int = 7) -> List[Dict[str, Any]]:
    from . import registry as REG
    items = REG.list_studies(limit=200)
    cutoff = time.time() - days * 86400
    out = []
    for it in items:
        try:
            ts = time.mktime(time.strptime(it.get("created_at") or "", "%Y-%m-%d %H:%M:%S"))
        except Exception:
            continue
        if ts >= cutoff:
            out.append(it)
    return out


def write_weekly_report() -> str:
    os.makedirs(REPORT_DIR, exist_ok=True)
    iso = time.localtime()
    week = time.strftime("%G-W%V", iso)
    path = os.path.join(REPORT_DIR, f"weekly_{week}.md")
    studies = _recent_studies(7)
    by_verdict: Dict[str, int] = {}
    for s in studies:
        by_verdict[s.get("verdict") or "pending"] = by_verdict.get(s.get("verdict") or "pending", 0) + 1
    lines = [_md_header(f"Alpha Lab 周报 · {week}"),
             f"- 统计窗口：最近 7 天（截至 {time.strftime('%Y-%m-%d %H:%M')}）\n",
             f"- 新课题数：{len(studies)}；判定分布：{by_verdict}\n\n## 课题清单\n\n"]
    if not studies:
        lines.append("- 本周没有新增课题。\n")
    for st in sorted(studies, key=lambda x: x.get("id") or 0, reverse=True):
        lines.append(_study_line(st))
    lines.append("\n## 本周教训（自动提取）\n\n")
    fails = [s for s in studies if s.get("verdict") == "fail"]
    weaks = [s for s in studies if s.get("verdict") == "weak"]
    passes = [s for s in studies if s.get("verdict") == "pass"]
    lines.append(f"- 通过审计：{len(passes)} 个（pass 仅代表可进下一轮）\n")
    lines.append(f"- 证据不足：{len(weaks)} 个 → 需要更大样本/更明确的预注册\n")
    lines.append(f"- 未通过：{len(fails)} 个 → 负结果应记录进结论台账，避免重复尝试\n")
    lines.append("")
    with open(path, "w", encoding="utf-8") as f:
        f.write("".join(lines))
    return path


def list_reports() -> List[Dict[str, Any]]:
    if not os.path.isdir(REPORT_DIR):
        return []
    out = []
    for name in sorted(os.listdir(REPORT_DIR), reverse=True):
        if not name.endswith(".md"):
            continue
        path = os.path.join(REPORT_DIR, name)
        try:
            st = os.stat(path)
        except OSError:
            continue
        out.append({
            "name": name,
            "kind": "weekly" if name.startswith("weekly_") else "daily",
            "size": st.st_size,
            "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
        })
    return out


def read_report(name: str) -> Optional[Dict[str, Any]]:
    if not name or "/" in name or "\\" in name or not name.endswith(".md"):
        return None
    path = os.path.join(REPORT_DIR, name)
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return None
    return {"name": name, "text": text,
            "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(path)))}


# ─────────────────────────── 任务执行 ───────────────────────────

def _daily_runner(payload: Dict, on_progress=None) -> Dict[str, Any]:
    from . import director as DIR
    cfg = payload.get("cfg") or {}
    out = DIR.run_cycle(goal=cfg.get("goal") or "",
                        cycles=int(cfg.get("cycles") or 1),
                        progress=on_progress)
    path = write_daily_report(out, cfg)
    cur = _load()
    cur["last_report"] = os.path.basename(path)
    cur["last_run_day"] = time.strftime("%Y-%m-%d")
    _save(cur)
    return {"report": os.path.basename(path), "cycles": out.get("cycles") or []}


def run_now(cfg_override: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    cfg = _load()
    if cfg_override:
        cfg = {**cfg, **cfg_override}
    job = jobman.submit("alpha_lab_daily", _daily_runner, {"cfg": cfg})
    cur = _load()
    cur["last_job_id"] = job.get("job_id")
    _save(cur)
    return {"job": job, "config": get_config()}


def _weekly_runner(payload: Dict) -> Dict[str, Any]:
    path = write_weekly_report()
    cur = _load()
    cur["last_weekly_report"] = os.path.basename(path)
    cur["last_weekly_week"] = time.strftime("%G-W%V")
    _save(cur)
    return {"report": os.path.basename(path)}


def run_weekly_now() -> Dict[str, Any]:
    job = jobman.submit("alpha_lab_weekly", lambda payload: _weekly_runner(payload), {})
    return {"job": job}


# ─────────────────────────── 守护线程 ───────────────────────────

def _loop() -> None:
    while True:
        try:
            cfg = _load()
            now = time.localtime()
            today = time.strftime("%Y-%m-%d", now)
            # 每日
            if cfg.get("enabled") and cfg.get("last_run_day") != today:
                h, m = _parse_hhmm(cfg.get("at"), "02:30")
                if (now.tm_hour, now.tm_min) >= (h, m):
                    _save({**_load(), "last_run_day": today})  # 先占位，避免重复触发
                    jobman.submit("alpha_lab_daily", _daily_runner, {"cfg": cfg})
            # 每周
            if cfg.get("weekly_enabled"):
                iso_week = time.strftime("%G-W%V", now)
                iso_wd = 7 - ((now.tm_wday + 1) % 7)  # 周一=1…周日=7
                h, m = _parse_hhmm(cfg.get("weekly_at"), "09:00")
                if (iso_wd == int(cfg.get("weekly_weekday") or 7)
                        and (now.tm_hour, now.tm_min) >= (h, m)
                        and cfg.get("last_weekly_week") != iso_week):
                    _save({**_load(), "last_weekly_week": iso_week})
                    jobman.submit("alpha_lab_weekly",
                                  lambda payload: _weekly_runner(payload), {})
        except Exception:
            pass
        time.sleep(60)


def ensure_started() -> None:
    global _THREAD, _STARTED
    with _LOCK:
        if _STARTED and _THREAD and _THREAD.is_alive():
            return
        _THREAD = threading.Thread(target=_loop, name="alpha-lab-scheduler", daemon=True)
        _THREAD.start()
        _STARTED = True
        os.makedirs(REPORT_DIR, exist_ok=True)
