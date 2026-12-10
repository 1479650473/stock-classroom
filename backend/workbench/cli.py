# -*- coding: utf-8 -*-
"""工作台命令行入口。

用法：
  python -m backend.workbench.cli run --payload req.json [--db PATH] [--runs-root DIR]
  python -m backend.workbench.cli replay --run-dir DIR
  python -m backend.workbench.cli acceptance [--workdir DIR]
  python -m backend.workbench.cli list [--limit N] [--db PATH]
  python -m backend.workbench.cli show RUN_ID [--db PATH]
  python -m backend.workbench.cli recover [--db PATH]

注意：`run` 走的是与页面/Agent **完全同一个** `submit_run`。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import acceptance, runner, storage, util


def _default_workdir() -> str:
    from backend.api.paths import DATA_DIR
    return os.path.join(DATA_DIR, "workbench_acceptance")


def _print(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True, default=str))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m backend.workbench.cli")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="提交一次运行（payload JSON 文件）")
    r.add_argument("--payload", required=True)
    r.add_argument("--db")
    r.add_argument("--runs-root")

    rp = sub.add_parser("replay", help="仅用归档重放并与产物比对")
    rp.add_argument("--run-dir", required=True)

    ac = sub.add_parser("acceptance", help="跑 P2 跨入口验收案例")
    ac.add_argument("--workdir", default=None)

    ls = sub.add_parser("list", help="列出运行")
    ls.add_argument("--limit", type=int, default=20)
    ls.add_argument("--db")

    sh = sub.add_parser("show", help="查看一次运行详情")
    sh.add_argument("run_id")
    sh.add_argument("--db")

    rc = sub.add_parser("recover", help="把僵尸 running 标记为 interrupted（不自动重跑）")
    rc.add_argument("--db")

    a = ap.parse_args(argv)

    if a.cmd == "run":
        payload = util.read_json(a.payload)
        kw = {}
        if a.db:
            kw["db_path"] = a.db
        if a.runs_root:
            kw["runs_root"] = a.runs_root
        out = runner.submit_from_cli(payload, **kw)
        _print(out)
        return 0

    if a.cmd == "replay":
        _print(runner.replay_run(a.run_dir))
        return 0

    if a.cmd == "acceptance":
        workdir = a.workdir or _default_workdir()
        os.makedirs(workdir, exist_ok=True)
        rep = acceptance.run_all(workdir)
        out = os.path.join(workdir, "P2_ACCEPTANCE_REPORT.json")
        util.write_json(out, rep)
        _print({k: rep[k] for k in ("case", "protocol_version", "engine_version",
                                    "all_ok")})
        print(f"\n完整报告 → {out}")
        for sec in ("hand_computed", "adapter_parity", "entry_parity"):
            print(f"  {sec}: {'OK' if rep[sec].get('all_ok') else 'FAIL'}")
        if not rep["all_ok"]:
            _print(rep)
            return 1
        return 0

    if a.cmd == "list":
        db = a.db or runner.DEFAULT_DB
        con = storage.connect(db)
        try:
            storage.ensure_schema(con)
            _print(storage.list_runs(con, limit=a.limit))
        finally:
            con.close()
        return 0

    if a.cmd == "show":
        db = a.db or runner.DEFAULT_DB
        con = storage.connect(db)
        try:
            storage.ensure_schema(con)
            row = storage.get_run(con, a.run_id)
            if not row:
                print(f"未找到 run {a.run_id}", file=sys.stderr)
                return 2
            _print(row)
        finally:
            con.close()
        return 0

    if a.cmd == "recover":
        db = a.db or runner.DEFAULT_DB
        con = storage.connect(db)
        try:
            storage.ensure_schema(con)
            _print({"interrupted": storage.recover_interrupted(con)})
        finally:
            con.close()
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
