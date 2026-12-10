# -*- coding: utf-8 -*-
"""一次性迁移：把 stock-ml 的数据库引用统一指向 stock-classroom 主库（口径归一）。

原理（关键技巧）:
    只改写"字符串字面量"这一层，不碰调用结构。
    因为 `os.path.join(ROOT, "data", "<绝对路径>")` 在 ntpath 下会被绝对末段直接吃掉，
    `f"file:{os.path.join(...)}?mode=ro"` 也会自然得到正确 URI，
    `Path(x)/"data"/ABS`、`.as_uri()` 同理。
    所以把裸文件名 `"kline.db"` 换成绝对路径即可覆盖全部 429 处调用，无需改调用写法。

安全边界:
    * 只改"像路径"的字面量（内容只含 [A-Za-z0-9_./\\\\:{}@-] 与中文字符，且不含空格/括号/等号/引号）
      → 文档字符串、print 文案、SQL 片段一律不动。
    * 已含 stock-classroom 的字面量跳过（幂等）。
    * --apply 前会写 .bak_YYYYMMDD 备份；默认 dry-run。

用法:
    python scripts/db_maintenance/migrate_unify_db.py --dry-run
    python scripts/db_maintenance/migrate_unify_db.py --apply
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

# ---------------------------------------------------------------- 映射表
TARGET_ROOT = r"D:/小光工作区/projects/stock-classroom/data"
MAP = {
    # 文件名 -> 主库绝对路径
    "kline.db": f"{TARGET_ROOT}/kline.db",
    "notices.db": f"{TARGET_ROOT}/notices.db",
    "fundamental.db": f"{TARGET_ROOT}/fundamental.db",
    "minute.db": f"{TARGET_ROOT}/minute.db",
}
# 归属 stock-ml、**不迁移**的库（模型侧状态）
KEEP_LOCAL = {"live.db", "sim_trade.db", "ai_trader.db", "macro.db", "stock_cache.db",
              "fund_arb.db", "agent.db", "alpha.db"}

STOCK_ML_ROOT = r"D:\小光工作区\projects\stock-ml"
SKIP_DIRS = {"backups", "node_modules", ".git", "third_party", "__pycache__", ".venv", "output_npz"}

PATHLIKE = r"[0-9A-Za-z_./\\:{}@\-\u4e00-\u9fff]*"

QUERY = r"(?:\?[0-9A-Za-z_=&.\-]*)?"

# 关键：正则要求"引号内**整体**是路径"，否则不动。
# 这样可以避免把 f'file:{os.path.join(BASE, "output", "notices.db")}?mode=ro'
# 这种大 f-string 整段吞掉，而漏掉里面真正的 "notices.db" 字面量。
DBNAMES = "|".join(re.escape(k) for k in MAP)
LIT_RE = re.compile(
    r"""(?P<q>['"])(?P<body>(?:file:)?""" + PATHLIKE + r"""(?:""" + DBNAMES + r""")""" + QUERY + r""")(?P=q)"""
)


def is_pathlike(content: str) -> bool:
    m = re.fullmatch(r"(?:file:)?" + PATHLIKE + QUERY, content)
    return bool(m)


def rewrite_literal(content: str) -> str | None:
    """返回改写后的字面量内容；无需改写返回 None。"""
    if "stock-classroom" in content:
        return None
    for fname, abspath in MAP.items():
        # 优先匹配 "<任意路径>/<fname>?<query>"；也匹配裸 "<fname>"
        m = re.fullmatch(r"(?P<pre>file:)?(?P<path>" + PATHLIKE + r")" + re.escape(fname)
                         + r"(?P<tail>" + QUERY + r")", content)
        if not m:
            continue
        body = m.group("path")
        # path 段必须以 / 或 \ 收尾，或为空（裸文件名）
        if body and not body.endswith(("/", "\\")):
            continue
        pre = m.group("pre") or ""
        tail = m.group("tail") or ""
        new = f"{pre}{abspath}{tail}"
        return None if new == content else new
    return None


def process_file(path: str, apply: bool, stamp: str):
    try:
        raw = open(path, encoding="utf-8").read()
    except UnicodeDecodeError:
        return None
    hits = []

    def sub(m):
        q, content = m.group("q"), m.group("body")
        new = rewrite_literal(content)
        if new is None:
            return m.group(0)
        hits.append((content, new))
        return f"{q}{new}{q}"

    new_text = LIT_RE.sub(sub, raw)
    if not hits:
        return None
    if apply:
        bak = path + f".bak_{stamp}"
        if not os.path.exists(bak):          # 保留第一次（原始内容）的备份
            open(bak, "w", encoding="utf-8", newline="").write(raw)
        open(path, "w", encoding="utf-8", newline="").write(new_text)
    return {"file": os.path.relpath(path, STOCK_ML_ROOT), "count": len(hits),
            "samples": hits[:2]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--root", default=STOCK_ML_ROOT)
    ap.add_argument("--json", default=None)
    a = ap.parse_args()
    stamp = time.strftime("%Y%m%d")
    results = []
    for dp, dns, fns in os.walk(a.root):
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
        for fn in fns:
            if not fn.endswith((".py", ".ps1")):
                continue
            p = os.path.join(dp, fn)
            r = process_file(p, a.apply, stamp)
            if r:
                results.append(r)
    total = sum(r["count"] for r in results)
    print(f"{'APPLIED' if a.apply else 'DRY-RUN'}: {len(results)} files, {total} literals")
    for r in sorted(results, key=lambda x: -x["count"])[:25]:
        print(f"  {r['count']:>4}  {r['file']}")
        for old, new in r["samples"]:
            print(f"        {old[:70]}  ->  {new[:70]}")
    if len(results) > 25:
        print(f"  ... 其余 {len(results)-25} 个文件")
    if a.json:
        os.makedirs(os.path.dirname(os.path.abspath(a.json)), exist_ok=True)
        json.dump(results, open(a.json, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"[json] -> {a.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
