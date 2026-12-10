# -*- coding: utf-8 -*-
"""生成 JUMP 前视影响清单（data/alpha_jump_affected.json）。

背景：2026-11-06 发现 `JUMP` 算子用时间轴全局 zscore（前视），已修复为扩张窗口。
修复前产生的 alpha.db 公式/运行指标含前视，不可引用；本脚本扫描并落盘清单，
`/api/alpha/runs` 与前端历史运行据此打「⚠前视」标签。

用法（cwd = stock-classroom）：
    python scripts/audit_jump_impact.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from backend.api.paths import DATA_DIR  # noqa: E402

DB = os.path.join(str(DATA_DIR), "alpha.db")
OUT = os.path.join(str(DATA_DIR), "alpha_jump_affected.json")


def main() -> int:
    if not os.path.exists(DB):
        print(f"没有 {DB}（还没跑过挖掘）")
        return 0
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT id, run_id, formula FROM alpha_formula "
            "WHERE tokens LIKE '%JUMP%' OR formula LIKE '%JUMP%'").fetchall()
        run_ids = sorted({int(r["run_id"]) for r in rows})
        total_runs = con.execute("SELECT COUNT(*) n FROM alpha_run").fetchone()["n"]
        payload = {
            "issue": "JUMP operator used time-axis global zscore (lookahead)",
            "found_at": "2026-11-06",
            "fixed_at": "2026-11-06",
            "fix": "扩张窗口 zscore（min_periods=60），严格因果；"
                   "回归测试 tests/test_alpha_dsl_causality.py",
            "detected_by": "Alpha Lab 审计 A6（截断面板重建特征→逐元素比对）",
            "affected_run_ids": run_ids,
            "affected_formula_count": len(rows),
            "total_runs": int(total_runs),
            "note": ("这些运行/公式在旧 JUMP 实现下计算，其指标含前视、不可引用；"
                     "需要用修复后的引擎重跑。"),
            "sample_formulas": [r["formula"] for r in rows[:8]],
        }
        with open(OUT, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
        print(f"→ {OUT}")
        print(f"  受影响运行 {len(run_ids)}/{total_runs} 次，公式 {len(rows)} 条")
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
