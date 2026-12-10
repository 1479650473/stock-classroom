# -*- coding: utf-8 -*-
"""公司自主运行循环（native harness）。

老板打开自主运行后，后台线程在群聊 idle 时按议程自动给主管发任务；
主管仍按“派员工 → 审计 → final”流程跑，不会绕过审计或自动批准写操作。

刻意保持简单：
- 状态持久化到一个 JSON；
- 单线程、单进程，不重复启动；
- 有间隔、每日上限、运行历史；
- 群忙/有待审批时跳过本轮，不排队轰炸模型。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

LOGGER = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 300
DEFAULT_MAX_RUNS_PER_DAY = 24
MIN_INTERVAL_SECONDS = 30
MAX_INTERVAL_SECONDS = 6 * 3600
STATE_VERSION = 1

DEFAULT_AGENDA: list[dict[str, str]] = [
    {
        "id": "data_quality",
        "title": "数据健康与污染治理",
        "prompt": (
            "检查当前行情/财务/公告数据健康，重点看指数裸码污染、listed_date 缺失、"
            "复权口径混用。需要修复时派给对员工并给可执行方案；只读优先，写库/改代码必须走审批。"
        ),
    },
    {
        "id": "factor_model",
        "title": "Alpha 因子模型推进",
        "prompt": (
            "基于当前项目里的 Alpha 因子研究状态，推进一个可验证的小步："
            "复算/核对一个指标、修正一个口径问题，或跑一个受控小实验。"
            "必须遵守时间切分、成本和基准规范；不要只输出计划，要有工具依据和下一步。"
        ),
    },
    {
        "id": "trading_model",
        "title": "交易模型问题复核",
        "prompt": (
            "复核现役交易模型/策略的已知问题：回测口径、成本、涨跌停/停牌过滤、"
            "样本外表现。派给策略/模型部做一次可验证的核对，给出证据和结论。"
        ),
    },
    {
        "id": "engineering",
        "title": "工程问题清理",
        "prompt": (
            "检查当前公司软件/工具链的已知工程问题（如 repo_search 失效、数据访问、接口异常），"
            "派工程部定位并给出最小修复方案；涉及写代码/写库必须走审批。"
        ),
    },
    {
        "id": "risk_review",
        "title": "风险与账本复核",
        "prompt": (
            "核对公司资金簿、风控限额和账面异常，优先处理会阻断模型研究/运行的问题；"
            "需要处置的逐条列出并说明是否需要老板决定。"
        ),
    },
]


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _default_path() -> Path:
    return _project_root() / "data" / "harness" / "company-autonomy.json"


class CompanyAutonomy:
    """后台自主运行器；线程只负责在 idle 时投递议程。"""

    def __init__(
        self,
        manager_factory: Callable[[], Any],
        path: Path | None = None,
        *,
        auto_start: bool = False,
    ) -> None:
        self._manager_factory = manager_factory
        self.path = Path(path) if path is not None else _default_path()
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.state = self._load()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if auto_start or os.environ.get("SC_COMPANY_AUTONOMY", "").strip() in {"1", "true", "yes", "on"}:
            self.start()

    # ---------- persistence ----------
    def _defaults(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "enabled": False,
            "interval_seconds": DEFAULT_INTERVAL_SECONDS,
            "max_runs_per_day": DEFAULT_MAX_RUNS_PER_DAY,
            "agenda": list(DEFAULT_AGENDA),
            "cursor": 0,
            "sent": 0,
            "runs_today": 0,
            "day": "",
            "last_sent_at": "",
            "last_prompt": "",
            "last_error": "",
            "recent": [],
        }

    def _load(self) -> dict[str, Any]:
        defaults = self._defaults()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return defaults
        if not isinstance(raw, dict):
            return defaults
        merged = {**defaults, **raw}
        if not isinstance(merged.get("agenda"), list) or not merged["agenda"]:
            merged["agenda"] = list(DEFAULT_AGENDA)
        return merged

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    # ---------- public API ----------
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self.state, ensure_ascii=False))

    def start(self, *, loop: bool = True) -> dict[str, Any]:
        with self._lock:
            self.state["enabled"] = True
            self._save()
            if loop:
                self._ensure_thread()
        return self.snapshot()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self.state["enabled"] = False
            self._save()
        return self.snapshot()

    def update(
        self,
        *,
        interval_seconds: int | None = None,
        max_runs_per_day: int | None = None,
        agenda: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if interval_seconds is not None:
                self.state["interval_seconds"] = max(
                    MIN_INTERVAL_SECONDS, min(int(interval_seconds), MAX_INTERVAL_SECONDS)
                )
            if max_runs_per_day is not None:
                self.state["max_runs_per_day"] = max(1, min(int(max_runs_per_day), 100))
            if agenda:
                clean: list[dict[str, str]] = []
                for item in agenda:
                    if not isinstance(item, dict):
                        continue
                    prompt = str(item.get("prompt") or "").strip()
                    if not prompt:
                        continue
                    clean.append(
                        {
                            "id": str(item.get("id") or f"custom-{len(clean)+1}")[:60],
                            "title": str(item.get("title") or "自定义议程")[:120],
                            "prompt": prompt[:4000],
                        }
                    )
                if clean:
                    self.state["agenda"] = clean
                    self.state["cursor"] = 0
            self._save()
        return self.snapshot()

    def run_once(self, force: bool = False) -> dict[str, Any]:
        """在 idle 时投递下一条议程；返回本轮结果。"""
        with self._lock:
            if not self.state.get("enabled") and not force:
                return {"sent": False, "reason": "disabled", "state": self.snapshot()}
            try:
                manager = self._manager_factory()
                group = manager.group_state()
            except Exception as exc:  # noqa: BLE001
                self.state["last_error"] = f"group_state_failed: {exc}"[:300]
                self._save()
                return {"sent": False, "reason": "manager_unavailable", "state": self.snapshot()}
            if str(group.get("status")) == "running":
                return {"sent": False, "reason": "group_busy", "state": self.snapshot()}
            day = date.today().isoformat()
            if self.state.get("day") != day:
                self.state["day"] = day
                self.state["runs_today"] = 0
            if int(self.state.get("runs_today") or 0) >= int(self.state.get("max_runs_per_day") or 0):
                return {"sent": False, "reason": "daily_limit", "state": self.snapshot()}
            agenda = self.state.get("agenda") or DEFAULT_AGENDA
            index = int(self.state.get("cursor") or 0) % len(agenda)
            item = agenda[index]
            prompt = (
                f"[公司自主运行 · 第 {int(self.state.get('sent') or 0) + 1} 轮]\n"
                "老板已开启自主运行；当前无人值守。请你按主管流程派活、审计、final 汇报。\n"
                f"本轮议程：{item.get('title', '')}\n{item.get('prompt', '')}\n"
                "要求：先给可验证结论，不要只回计划；没有工具证据不要编造；"
                "需要写库/改代码/真实交易时走审批，不要自动批准。"
            )
            try:
                accepted = manager.group_prompt(prompt)
                if not accepted.get("accepted", False):
                    raise RuntimeError(str(accepted)[:200])
            except Exception as exc:  # noqa: BLE001
                self.state["last_error"] = f"group_prompt_failed: {exc}"[:300]
                self._save()
                return {"sent": False, "reason": "prompt_failed", "state": self.snapshot()}
            now = datetime.now().astimezone().isoformat(timespec="seconds")
            self.state["sent"] = int(self.state.get("sent") or 0) + 1
            self.state["runs_today"] = int(self.state.get("runs_today") or 0) + 1
            self.state["cursor"] = (index + 1) % len(agenda)
            self.state["last_sent_at"] = now
            self.state["last_prompt"] = prompt[:1200]
            self.state["last_error"] = ""
            recent = list(self.state.get("recent") or [])
            recent.insert(0, {"title": item.get("title", ""), "at": now, "status": "sent"})
            self.state["recent"] = recent[:20]
            self._save()
            return {"sent": True, "agenda": item.get("title", ""), "state": self.snapshot()}

    # ---------- loop ----------
    def _ensure_thread(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="company-autonomy", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                with self._lock:
                    enabled = bool(self.state.get("enabled"))
                    interval = int(self.state.get("interval_seconds") or DEFAULT_INTERVAL_SECONDS)
                    last = str(self.state.get("last_sent_at") or "")
                if enabled:
                    due = True
                    if last:
                        try:
                            due = (
                                datetime.now().astimezone()
                                - datetime.fromisoformat(last)
                            ).total_seconds() >= interval
                        except ValueError:
                            due = True
                    if due:
                        result = self.run_once()
                        if not result.get("sent") and result.get("reason") in {
                            "daily_limit",
                            "disabled",
                        }:
                            # 不再每分钟尝试；等状态变化或次日
                            time.sleep(min(interval, 60))
            except Exception:  # noqa: BLE001
                LOGGER.exception("company autonomy loop error")
            time.sleep(5)


__all__ = ["CompanyAutonomy", "DEFAULT_AGENDA"]
