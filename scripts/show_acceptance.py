# -*- coding: utf-8 -*-
"""打印验收报告摘要（排错用）。"""
import json
import sys

sys.stdout.reconfigure(encoding="utf-8")
p = sys.argv[1] if len(sys.argv) > 1 else \
    r"D:\小光工作区\projects\stock-classroom\data\workbench_acceptance\P2_ACCEPTANCE_REPORT.json"
rep = json.load(open(p, encoding="utf-8"))
print("all_ok:", rep.get("all_ok"))
for sec in ("hand_computed", "adapter_parity", "entry_parity"):
    s = rep.get(sec) or {}
    print(f"\n=== {sec}: all_ok={s.get('all_ok')} ===")
    for k, v in s.items():
        if k in ("all_ok", "invariants", "replay"):
            continue
        txt = json.dumps(v, ensure_ascii=False, default=str)
        print(f"  {k}: {txt[:400]}")
    if sec == "entry_parity" and s.get("replay"):
        bad = {k: v for k, v in s["replay"].items() if not v.get("all_equal")}
        print("  replay 不一致项：")
        for k, v in bad.items():
            print(f"    {k}: {json.dumps(v, ensure_ascii=False, default=str)[:600]}")
    if sec == "hand_computed" and not s.get("all_ok"):
        for k in ("fills", "rejects", "nav", "final"):
            d = (s.get(k) or {}).get("diffs") or []
            if d:
                print(f"  {k} diffs:", d[:8])
