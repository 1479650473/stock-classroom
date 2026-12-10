# -*- coding: utf-8 -*-
"""Alpha Lab · 引擎注册表 —— 让"研究引擎"可插拔，并把不可用的原因说清楚。

两个引擎：
  1. `ga_numpy`（内置，默认）：CPU 遗传搜索（backend/alpha），10 秒~4 分钟，随软件即用；
  2. `factor_gpt`（外部）：stock-ml 的 Transformer 表达式搜索（project/linglai/factor_gpt），
     **需要 NVIDIA GPU**（torch CUDA）。本机是 CPU-only torch + GTX1650 4GB → 不可训练。

为什么要一个"能力探测"：
  agent 很容易被要求"去训练 Factor-GPT"，然后在没有 GPU 的机器上空跑 40 分钟再失败。
  这里在**创建/冻结/运行**三个入口都先做 preflight，把"缺什么、怎么补"直接返回给 UI/agent。
"""
from __future__ import annotations

import os
import shutil
import time
from typing import Any, Dict, List, Optional

STOCK_ML_HOME = os.environ.get("STOCK_ML_HOME") or r"D:\小光工作区\projects\stock-ml"

FACTOR_GPT_DIR = os.path.join(STOCK_ML_HOME, "project", "linglai", "factor_gpt")
# train.py 要求带 cache_manifest.json 的重启上下文数据目录（不是老的 data/factor_gpt）
FACTOR_GPT_DATA = os.path.join(STOCK_ML_HOME, "data", "factor_gpt_restart_r1_context")
FACTOR_GPT_LEGACY_DATA = os.path.join(STOCK_ML_HOME, "data", "factor_gpt")


def _exists(path: str) -> bool:
    return os.path.exists(path)


def _torch_status() -> Dict[str, Any]:
    try:
        import torch  # noqa: F401
        has_torch = True
        cuda = bool(torch.cuda.is_available())
        gpu_name = torch.cuda.get_device_name(0) if cuda else None
        vram_gb = (round(torch.cuda.get_device_properties(0).total_memory / 1e9, 1)
                   if cuda else None)
        version = getattr(torch, "__version__", "?")
    except Exception as e:  # torch 缺失
        return {"installed": False, "cuda": False, "error": f"{type(e).__name__}: {e}"}
    return {"installed": has_torch, "version": version, "cuda": cuda,
            "gpu_name": gpu_name, "vram_gb": vram_gb}


def ga_status() -> Dict[str, Any]:
    """内置引擎永远可用（纯 numpy）。"""
    return {
        "id": "ga_numpy",
        "name": "内置 CPU 遗传搜索",
        "kind": "builtin",
        "available": True,
        "requirements": ["numpy（已随软件安装）"],
        "missing": [],
        "notes": "39 个特征 × 18 个算子；单课题约 10 秒 ~ 4 分钟",
    }


def factor_gpt_status() -> Dict[str, Any]:
    """外部 Factor-GPT（stock-ml）可用性探测：路径 / 依赖 / GPU / 面板缓存。"""
    torch = _torch_status()
    missing: List[str] = []

    if not _exists(STOCK_ML_HOME):
        missing.append(f"stock-ml 仓库不存在：{STOCK_ML_HOME}")
    if not _exists(FACTOR_GPT_DIR):
        missing.append(f"factor_gpt 代码目录不存在：{FACTOR_GPT_DIR}")
    else:
        for f in ("train.py", "evaluate.py", "compare.py", "config.py", "engine.py"):
            if not _exists(os.path.join(FACTOR_GPT_DIR, f)):
                missing.append(f"缺少脚本 factor_gpt/{f}")
    if not _exists(FACTOR_GPT_DATA):
        missing.append(f"缺少重启上下文数据目录：{FACTOR_GPT_DATA}")
    else:
        if not _exists(os.path.join(FACTOR_GPT_DATA, "cache_manifest.json")):
            missing.append(f"数据目录缺少 cache_manifest.json：{FACTOR_GPT_DATA}")
        for f in ("train_panel.npz", "eval_panel.npz"):
            if not _exists(os.path.join(FACTOR_GPT_DATA, f)):
                missing.append(f"缺少面板 {f}")
    if not torch.get("installed"):
        missing.append("未安装 torch（CPU 版也装不了训练）")
    elif not torch.get("cuda"):
        missing.append(
            "torch 没有 CUDA（当前是 CPU 版）：Factor-GPT 训练在 CPU 上要数小时，"
            "且本机 GTX1650 只有 4GB 显存，装 CUDA 也放不下 7B/训练批次")
    else:
        vram = torch.get("vram_gb") or 0
        if vram < 8:
            missing.append(f"显存只有 {vram}GB，Factor-GPT 训练至少约 8GB（建议 12GB+）")

    # 档案复读能力：output/factor_gpt/restart_* 下有 evaluation.json + training_summary.json
    archives: List[Dict[str, Any]] = []
    out_root = os.path.join(STOCK_ML_HOME, "output", "factor_gpt")
    if os.path.isdir(out_root):
        for name in sorted(os.listdir(out_root)):
            d = os.path.join(out_root, name)
            if not (name.startswith("restart") or name.startswith("pilot")):
                continue
            if (os.path.isfile(os.path.join(d, "evaluation.json"))
                    and os.path.isfile(os.path.join(d, "training_summary.json"))):
                archives.append({
                    "path": d,
                    "name": name,
                    "mtime": time.strftime("%Y-%m-%d %H:%M",
                                           time.localtime(os.path.getmtime(
                                               os.path.join(d, "evaluation.json")))),
                })
    can_archive = bool(archives)

    available = len(missing) == 0
    return {
        "id": "factor_gpt",
        "name": "Factor-GPT（stock-ml · Transformer 表达式搜索）",
        "kind": "external",
        "available": available,
        "trainable": available,
        "can_archive": can_archive,
        "archives": archives[-6:],
        "requirements": [
            "stock-ml 仓库（project/linglai/factor_gpt）",
            "torch + CUDA GPU（≥8GB 显存，建议 12GB+）",
            f"面板缓存 {FACTOR_GPT_DATA}（train_panel.npz / eval_panel.npz）",
        ],
        "missing": missing,
        "torch": torch,
        "paths": {
            "stock_ml_home": STOCK_ML_HOME,
            "factor_gpt_dir": FACTOR_GPT_DIR,
            "factor_gpt_data": FACTOR_GPT_DATA,
        },
        "how_to_fix": (
            "在带 NVIDIA GPU 的机器上运行本软件（或把 STOCK_ML_HOME 指向已配置 CUDA 的环境）；"
            "若只是想在软件里做因子研究，用内置 ga_numpy 引擎即可。"
        ),
        "notes": ("外部引擎的训练/评估脚本会在**隔离的输出目录**里跑（FG_OUT_DIR 指向本软件 workspace），"
                  "不写 stock-ml 的 output/；其审计口径见 docs/ALPHA_LAB.md："
                  "A6 因果检查对黑盒外部引擎只能做旁证，因此外部引擎的判定上限为 weak。"),
    }


def list_engines() -> List[Dict[str, Any]]:
    return [ga_status(), factor_gpt_status()]


def engine_status(engine_id: str) -> Dict[str, Any]:
    for e in list_engines():
        if e["id"] == engine_id:
            return e
    raise KeyError(f"未知引擎 {engine_id}")


def preflight(engine_id: str) -> Dict[str, Any]:
    """返回引擎能力；不可用时抛 ValueError（带可读原因列表）。"""
    st = engine_status(engine_id)
    if not st["available"]:
        raise EngineUnavailable(engine_id, st)
    return st


class EngineUnavailable(RuntimeError):
    def __init__(self, engine_id: str, status: Dict[str, Any]):
        self.engine_id = engine_id
        self.status = status
        self.code = "engine_unavailable"
        msg = f"引擎 {engine_id} 不可用：\n- " + "\n- ".join(status.get("missing") or [])
        msg += "\n建议：" + str(status.get("how_to_fix") or "")
        super().__init__(msg)
        self.message = msg


def engine_ids() -> List[str]:
    return [e["id"] for e in list_engines()]
