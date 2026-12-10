# -*- coding: utf-8 -*-
"""审计 `kline_daily`（前复权）的全部调用方，产出分类清单与迁移优先级。

背景：`stock-classroom/data/kline.db` 的 `kline_daily` 是**前复权(qfq)** 序列。
前复权只能用于 K 线视觉展示；**成交价、结算金额、as-of 特征都不能用它**。

本脚本只做静态扫描 + 归类，不改任何代码。

用法：
  cd stock-classroom
  python scripts/audit_kline_consumers.py                     # 打印
  python scripts/audit_kline_consumers.py --out docs/KLINE_DATA_GOVERNANCE_AUDIT.json
  python scripts/audit_kline_consumers.py --md  docs/KLINE_DATA_GOVERNANCE_AUDIT.md
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 分类：pattern → (类别, 是否必须迁到未复权, 理由)
RULES = [
    ("backend/api/blueprints/kline.py",
     ("展示", False, "K 线图表接口；前复权无跳空，视觉正确，保留")),
    ("backend/api/blueprints/",
     ("API/运维", None, "多为状态查询；逐个确认是否含成交价")),
    ("backend/strategy/",
     ("回测/策略", True, "回测成交价与收益率必须用未复权 + 公司行为账本")),
    ("backend/trade_engine/",
     ("交易引擎", True, "撮合与结算必须有真实可成交价")),
    ("backend/trader/",
     ("交易员/模拟盘", True, "持仓估值与成交必须用未复权")),
    ("backend/paper_worker.py",
     ("纸面盘", True, "模拟成交与结算")),
    ("backend/alpha/",
     ("截面因子/组合", True, "as-of 特征不能用被未来分红修正过的价格")),
    ("backend/factor_engine/",
     ("因子引擎", True, "同上")),
    ("backend/metrics.py",
     ("指标统计", None, "取决于被谁调用；若参与收益计算则需迁移")),
    ("backend/data_manager.py",
     ("数据写入", False, "负责抓取与写库；应**新增**未复权通道，不覆盖现有 qfq 表")),
    ("backend/update_daily.py",
     ("数据管道", False, "同上")),
    ("backend/catchup.py",
     ("数据补全", False, "同上")),
    ("scripts/",
     ("维护脚本", None, "逐个确认：rebuild/catchup 类保留 qfq；verify_* 类必须迁移")),
]

EXCLUDE_FILES = {
    # 这些是本轮新增的「未复权通道 / 接入层 / 审计脚本」，只在注释里提到 kline_daily
    "scripts/audit_kline_consumers.py",
    "backend/raw_price_source.py",
    "scripts/verify_replay_env_consistency.py",
    "backend/api/blueprints/replay_env.py",
}

MUST_PATTERNS = {    "verify_": ("回测验证", True, "verify_* 脚本产出回测结论，必须重算"),
    "rebuild_": ("数据重建", False, "写库维护，保留 qfq"),
    "backfill": ("数据补全", False, "写库维护，保留 qfq"),
    "check_data": ("数据体检", False, "只看完整性，不看价格语义"),
    "prefetch": ("数据预取", False, "缓存用"),
}


def classify(rel: str):
    for pat, info in MUST_PATTERNS.items():
        if pat in os.path.basename(rel):
            return info
    for pat, info in RULES:
        if rel.startswith(pat):
            return info
    return ("未分类", None, "需人工确认")


def scan():
    files = []
    for base in ("backend", "scripts"):
        root = os.path.join(ROOT, base)
        for dirpath, _dirs, names in os.walk(root):
            if any(x in dirpath for x in ("__pycache__", ".venv", "archive")):
                continue
            for n in names:
                if not n.endswith(".py"):
                    continue
                full = os.path.join(dirpath, n)
                rel = os.path.relpath(full, ROOT).replace("\\", "/")
                try:
                    txt = open(full, encoding="utf-8", errors="ignore").read()
                except OSError:
                    continue
                hits = [m.start() for m in re.finditer(r"kline_daily", txt)]
                if not hits:
                    continue
                # 只在注释/docstring 里提到 kline_daily 的新文件不算消费方
                if rel in EXCLUDE_FILES:
                    continue
                lines = sorted({txt[:h].count("\n") + 1 for h in hits})
                # 粗判是否包含 SQL 读取 / 写入
                reads = bool(re.search(r"SELECT[^;]{0,400}kline_daily", txt, re.S | re.I))
                writes = bool(re.search(r"(INSERT|REPLACE|UPDATE|DELETE)[^;]{0,200}kline_daily",
                                        txt, re.S | re.I))
                files.append({"file": rel, "hits": len(hits), "lines": lines[:12],
                              "reads": reads, "writes": writes,
                              "category": classify(rel)[0],
                              "needs_raw": classify(rel)[1],
                              "reason": classify(rel)[2]})
    return files


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=None)
    ap.add_argument("--md", default=None)
    a = ap.parse_args()

    files = scan()
    files.sort(key=lambda x: (-x["hits"], x["file"]))
    cat = Counter(f["category"] for f in files)
    must = [f for f in files if f["needs_raw"] is True]
    unknown = [f for f in files if f["needs_raw"] is None]

    summary = {
        "generated_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
        "total_files": len(files),
        "total_hits": sum(f["hits"] for f in files),
        "by_category": dict(cat),
        "must_migrate": len(must),
        "need_review": len(unknown),
        "files": files,
        "must_migrate_list": [f["file"] for f in must],
        "need_review_list": [f["file"] for f in unknown],
    }

    if a.out:
        os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=1)
        print("已写入", a.out)

    if a.md:
        lines = ["# `kline_daily`（前复权）调用方审计", "",
                 f"生成时间：{summary['generated_at']}", "",
                 f"- 涉及文件 **{summary['total_files']}** 个，引用 **{summary['total_hits']}** 处",
                 f"- **必须迁移到未复权：{summary['must_migrate']} 个文件**",
                 f"- 需人工确认：{summary['need_review']} 个文件", "",
                 "## 按类别", "", "| 类别 | 文件数 |", "|---|---|"]
        for k, v in cat.most_common():
            lines.append(f"| {k} | {v} |")
        lines += ["", "## 明细", "",
                  "| 文件 | 引用 | 读 | 写 | 类别 | 需迁未复权 | 理由 |",
                  "|---|---|---|---|---|---|---|"]
        for f in files:
            nr = {True: "**是**", False: "否", None: "待确认"}[f["needs_raw"]]
            lines.append(f"| `{f['file']}` | {f['hits']} | {'✓' if f['reads'] else ''} | "
                         f"{'✓' if f['writes'] else ''} | {f['category']} | {nr} | {f['reason']} |")
        os.makedirs(os.path.dirname(os.path.abspath(a.md)), exist_ok=True)
        with open(a.md, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines))
        print("已写入", a.md)

    print(f"\n文件 {summary['total_files']} 个 / 引用 {summary['total_hits']} 处")
    for k, v in cat.most_common():
        print(f"  {k:12s} {v}")
    print(f"\n必须迁移：{summary['must_migrate']} 个")
    for x in summary["must_migrate_list"]:
        print("   -", x)
    print(f"\n需人工确认：{summary['need_review']} 个")
    for x in summary["need_review_list"]:
        print("   ?", x)
    return 0


if __name__ == "__main__":
    sys.exit(main())
