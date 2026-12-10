#!/usr/bin/env python
"""把"公司宪章 v1"写进正在运行的 quant-company 运行时（幂等）——**薄封装**。

真正的常量与合并逻辑在 :mod:`backend.company.first_run`（单一事实源）；
本脚本只负责 CLI 参数、打印与退出码。首启时 Flask 会通过
``SC_COMPANY_FIRST_RUN=1`` 自动调用同一套 API，本脚本用于手动补写/排障。

写入内容（见 ``first_run.py``）：

  1. ``company``：3 个资金簿 / 7 个部门 / 9 条规则映射 / 4 条默认 cadence；
  2. ``policy``：Q2–Q4 共 9 条主动规则 + 7 个 inbox Source 的 admission
     + human-chat 允许名单（已有非空 allowed 不覆盖）；
  3. ``executor``：7 个部门角色 preset；
  4. ``eval``：``auto``（``--observe`` 时写 ``observe``）；
  5. 7 个 inbox Source 的 ``inboxDir/pollSeconds/failuresBeforeError``。

用法::

    C:\\Python314\\python.exe scripts/quant_company_bootstrap.py --port 3082 \\
        [--inbox-dir D:\\data\\company_inbox] [--observe] [--dry-run]

``--inbox-dir`` 默认 ``<repo>/data/company_inbox``；传空串表示本次不配置
source（会在输出里列为 SKIP）。

退出码：0 = 已写入且校验通过；1 = 有步骤失败/配置不齐；2 = 运行时不可达。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from backend.company.first_run import (  # noqa: E402 - 需要先补 sys.path
    DEFAULT_INBOX_DIR,
    apply_charter,
    charter_status,
)


def _config(args: argparse.Namespace) -> dict[str, object]:
    return {"host": args.host, "port": args.port}


def _print_plan(steps: list[dict]) -> None:
    for step in steps:
        path = step.get("path")
        body = step.get("body")
        if body is None:
            print(f"SKIP {path}（{step.get('skip') or 'skipped'}）")
            continue
        revision = body.get("revision", 0)
        preview = json.dumps(body.get("value"), ensure_ascii=False)
        if len(preview) > 160:
            preview = preview[:160] + "…"
        print(f"DRY  {path} revision={revision} value={preview}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把公司宪章（DSH company/policy/executor/source 设置）幂等写入运行时",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3082)
    parser.add_argument(
        "--inbox-dir",
        default=str(DEFAULT_INBOX_DIR),
        help="7 个 inbox Source 的 JSONL 目录（绝对路径；空串=本次不配置）",
    )
    parser.add_argument("--observe", action="store_true", help="eval.mode=observe（只记录候选，不自动接受）")
    parser.add_argument("--dry-run", action="store_true", help="只读运行时设置并打印将写入的内容")
    args = parser.parse_args(argv)

    config = _config(args)
    inbox_dir = args.inbox_dir

    if args.dry_run:
        result = apply_charter(
            config, inbox_dir=inbox_dir, observe=args.observe, dry_run=True
        )
        if result.get("reason") == "runtime_unreachable":
            print(
                f"运行时不可达：{result.get('runtime_base') or config}（{result.get('error') or ''}）",
                file=sys.stderr,
            )
            return 2
        print(f"== 公司宪章计划（inbox={inbox_dir or '（不配置）'}）==")
        _print_plan(list(result.get("steps") or []))
        return 0

    result = apply_charter(config, inbox_dir=inbox_dir, observe=args.observe)
    if result.get("reason") == "runtime_unreachable":
        print(
            f"运行时不可达：{result.get('runtime_base') or config}（{result.get('error') or ''}）",
            file=sys.stderr,
        )
        return 2

    for step in result.get("steps") or []:
        status = step.get("status")
        if status == "ok":
            print(f"OK   {step.get('path')}")
        elif status == "skipped":
            print(f"SKIP {step.get('path')}（{step.get('reason') or 'skipped'}）")
        else:
            print(f"FAIL {step.get('path')}: {step.get('error')}", file=sys.stderr)
    summary = result.get("summary") or {}
    print(
        "== 写入摘要："
        f"rules={summary.get('rules', 0)} books={summary.get('books', 0)} "
        f"departments={summary.get('departments', 0)} "
        f"sources={summary.get('sources', 0)} skipped={summary.get('sources_skipped', 0)} =="
    )

    status = charter_status(config)
    missing = list(status.get("missing") or [])
    checks = [
        ("runtime", bool(status.get("runtime_ready")), status.get("runtime_base")),
        ("9 条规则", not any(item.startswith("rules:") for item in missing), missing[:3]),
        ("3 个资金簿", not any(item.startswith("books:") for item in missing), missing[:3]),
        ("7 个 inbox source", not any(item.startswith("sources:") for item in missing), missing[:3]),
        ("cadence", "cadence" not in missing, missing[:3]),
    ]
    for name, passed, detail in checks:
        print(f"[{'PASS' if passed else 'FAIL'}] {name} — {detail}")
    print(
        f"\n== 公司宪章 v1（{sum(1 for _, ok, _ in checks if ok)}/{len(checks)} 校验通过）=="
    )
    if not result.get("applied") or missing:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
