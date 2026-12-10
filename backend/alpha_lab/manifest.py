# -*- coding: utf-8 -*-
"""Alpha Lab · 冻结清单（Manifest）—— 结论可复现的凭证。

一个结论要"可引用"，必须能回答：**什么数据、什么代码、什么口径、什么规格**跑出来的。

关键设计：数据身份用**窗口级内容哈希**（dates/close/amount/open 的数组 sha），
而不是 kline.db 的文件 mtime ——
  · 日更管线每天往库尾追加数据，但只要窗口 end 不变，窗口内数据不应改变；
  · 如果某天历史数据被修复（例如 2026-11-01 的指数代码串行修复），这个哈希就会变，
    冻结的课题会**拒绝运行**并提示重新预注册 —— 这正是我们想要的"静默漂移"防护。
"""
from __future__ import annotations

import hashlib
import os
import platform
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional

import numpy as np

from ..api.paths import DATA_DIR, KLINE_DB
from .spec import canonical_json, spec_sha256

_ENGINE_FILES = [
    "backend/alpha/dsl.py",
    "backend/alpha/panel.py",
    "backend/alpha/reward.py",
    "backend/alpha/search.py",
    "backend/alpha/pipeline.py",
    "backend/alpha_lab/spec.py",
    "backend/alpha_lab/manifest.py",
    "backend/alpha_lab/runner.py",
    "backend/alpha_lab/audit.py",
]

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _sha256_file(path: str) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _file_stat(path: str) -> Dict[str, Any]:
    try:
        st = os.stat(path)
        return {"path": path, "size": st.st_size,
                "mtime": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))}
    except OSError:
        return {"path": path, "size": None, "mtime": None}


def _git_head() -> Optional[str]:
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                             cwd=_PROJECT_ROOT, capture_output=True, text=True, timeout=5)
        if out.returncode == 0:
            return out.stdout.strip()
    except Exception:
        pass
    return None


def _arr_sha(arr: np.ndarray) -> str:
    a = np.ascontiguousarray(arr, dtype=np.float32)
    return hashlib.sha256(a.tobytes()).hexdigest()[:16]


def window_digest(pan: Dict[str, Any]) -> Dict[str, Any]:
    """窗口级数据身份：同一窗口内数据只要有一列变化就会变。"""
    fields = pan.get("fields") or {}
    dates = list(pan.get("dates") or [])
    out = {"n_codes": len(pan.get("codes") or []), "n_dates": len(dates),
           "first_date": dates[0] if dates else None,
           "last_date": dates[-1] if dates else None}
    for key in ("open", "close", "amount", "turnover"):
        if key in fields:
            out[f"{key}_sha"] = _arr_sha(np.asarray(fields[key]))
    return out


def data_manifest(pan: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    stat = _file_stat(KLINE_DB)
    # 库级信息只做"记录"，不参与一致性判定（日更会改它）；判定用窗口哈希
    return {
        "kline_db": {"path": stat["path"], "size": stat["size"], "mtime": stat["mtime"]},
        "data_dir": DATA_DIR,
        "window": window_digest(pan) if pan else None,
    }


def code_manifest() -> Dict[str, Any]:
    files = {rel: (_sha256_file(os.path.join(_PROJECT_ROOT, rel)) or "")[:16] or None
             for rel in _ENGINE_FILES}
    return {"git_head": _git_head(), "engine_files": files}


def env_manifest() -> Dict[str, Any]:
    return {"python": sys.version.split()[0], "numpy": np.__version__,
            "platform": platform.platform()}


def protocol_manifest(spec: Dict[str, Any], universe_codes: Optional[List[str]] = None) -> Dict[str, Any]:
    from ..alpha.panel import FEATURE_NAMES
    from ..alpha.reward import TRADING_DAYS

    u = universe_codes or []
    return {
        "protocol_version": spec.get("protocol_version", "alpha_lab/v1"),
        "trading_days": TRADING_DAYS,
        "n_features": len(FEATURE_NAMES),
        "feature_names_sha256": hashlib.sha256(
            canonical_json(list(FEATURE_NAMES)).encode()).hexdigest()[:16],
        "universe_n": len(u),
        "universe_sha256": hashlib.sha256(canonical_json(u).encode()).hexdigest()[:16] if u else None,
        "cost_one_way_bp": (spec.get("evaluation") or {}).get("cost_one_way_bp"),
        "topk": (spec.get("evaluation") or {}).get("topk"),
        "hold": (spec.get("evaluation") or {}).get("hold"),
        "split_rule": "split=int(T*train_ratio)；训练段尾部再扣 embargo_days",
        "label": "open[t+1] → open[t+1+hold] 前瞻收益（panel.build_target）",
        "benchmark": "同日可交易股票等权（reward.bench_series）",
    }


def external_manifest(spec: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """外部引擎（factor_gpt）的身份：档案文件哈希 + stock-ml 引擎源码哈希。

    不加载面板时也可计算（freeze 用）；数据面板由外部脚本自己 manifest 约束。
    """
    if spec.get("engine") != "factor_gpt":
        return None
    import hashlib as _h
    from . import engines as ENG

    ext = spec.get("external") or {}
    out: Dict[str, Any] = {"mode": ext.get("mode"), "archive": ext.get("archive")}
    arc = str(ext.get("archive") or "")
    files = {}
    if arc and os.path.isdir(arc):
        for name in ("evaluation.json", "training_summary.json", "manifest.json", "protocol.md"):
            fp = os.path.join(arc, name)
            sha = _sha256_file(fp)
            files[name] = sha[:16] if sha else None
        out["archive_files"] = files
        out["archive_exists"] = True
    else:
        out["archive_exists"] = False
    src = {}
    if os.path.isdir(ENG.FACTOR_GPT_DIR):
        for name in ("pilot_train.py", "pilot_evaluate.py", "engine.py", "expr.py", "config.py",
                     "pilot_evaluate.py"):
            fp = os.path.join(ENG.FACTOR_GPT_DIR, name)
            sha = _sha256_file(fp)
            if sha:
                src[name] = sha[:16]
    out["factor_gpt_source"] = src
    return out


def build_manifest(spec: Dict[str, Any], pan: Optional[Dict[str, Any]],
                   universe_codes: Optional[List[str]]) -> Dict[str, Any]:
    import time
    return {
        "spec_sha256": spec_sha256(spec),
        "data": data_manifest(pan),
        "code": code_manifest(),
        "env": env_manifest(),
        "protocol": protocol_manifest(spec, universe_codes),
        "external": external_manifest(spec),
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def diff_manifest(frozen: Dict[str, Any], current: Dict[str, Any]) -> List[str]:
    """返回不一致项（空 = 一致）。只比会影响结果的字段。"""
    diffs: List[str] = []
    if frozen.get("spec_sha256") != current.get("spec_sha256"):
        diffs.append("规格被改动过（spec_sha256 不一致）")

    fw = ((frozen.get("data") or {}).get("window")) or {}
    cw = ((current.get("data") or {}).get("window")) or {}
    for k in ("n_codes", "n_dates", "first_date", "last_date",
              "open_sha", "close_sha", "amount_sha", "turnover_sha"):
        if fw.get(k) != cw.get(k):
            diffs.append(f"窗口数据变化 {k}：{fw.get(k)} → {cw.get(k)}")

    fe = ((frozen.get("code") or {}).get("engine_files")) or {}
    ce = ((current.get("code") or {}).get("engine_files")) or {}
    for rel, h in fe.items():
        if h != ce.get(rel):
            diffs.append(f"引擎代码变化：{rel}")

    fx = frozen.get("external")
    cx = current.get("external")
    if fx != cx:
        diffs.append("外部引擎档案/源码发生变化（archive 或 factor_gpt 代码被改动）")

    fp = frozen.get("protocol") or {}
    cp = current.get("protocol") or {}
    for k in ("n_features", "feature_names_sha256", "universe_sha256",
              "topk", "hold", "cost_one_way_bp", "trading_days"):
        if fp.get(k) != cp.get(k):
            diffs.append(f"口径变化 {k}：{fp.get(k)} → {cp.get(k)}")
    return diffs
