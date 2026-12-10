# -*- coding: utf-8 -*-
"""DSL 算子因果性回归测试 —— 每个算子都必须通过"截断不变性"。

背景（2026-11-06）：
    `JUMP` 算子原来用 `x.mean(axis=1)` / `x.std(axis=1)`，而 axis=1 是**时间轴**，
    等于用整段窗口（含未来）标准化当前值 → 前视。
    Alpha Lab 的 A6 因果检查抓到了它（同一公式在截断面板上算出的信号不一致）。

本测试的判据（确定性、无统计噪声）：
    把输入面板从第 t 列截断后重算，**历史列 [0, t] 必须与全量面板逐元素完全相同**。
    任何"用未来数据"的实现都会在至少一个截断点上露馅。

新增算子后请把它加进 OPS 表，本测试会自动覆盖（遍历 OPS）。
"""
from __future__ import annotations

import os
import sys

import numpy as np
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "backend")):
    if p not in sys.path:
        sys.path.insert(0, p)

from backend.alpha.dsl import (  # noqa: E402
    OP_ARITY, OPS, interpret, random_tree,
)

N, T = 40, 320
CUTS = (37, 150, 260, T - 1)


def _synthetic_panel(seed: int = 7) -> dict:
    """有跳变、有零、有缺失的合成特征面板（尽量贴近真实数据形态）。"""
    rng = np.random.default_rng(seed)
    out = {}
    names = ["A", "B", "C", "D"]
    for i, name in enumerate(names):
        x = np.cumsum(rng.normal(0, 1.0, size=(N, T)), axis=1).astype(np.float32)
        if i == 1:                      # 制造极端跳变（JUMP 的用武之地）
            x[:, 120] += 40.0
            x[:, 200] -= 40.0
        if i == 2:                      # 制造零值与缺失
            x[:, ::7] = 0.0
            x[rng.random((N, T)) < 0.05] = np.nan
        out[name] = x
    return out


def _truncate(feats: dict, t: int) -> dict:
    return {k: v[:, : t + 1].copy() for k, v in feats.items()}


def _inputs_for(op: str, feats: dict, seed: int) -> list:
    rng = np.random.default_rng(seed)
    arity = OP_ARITY[op]
    return [feats[list(feats)[rng.integers(0, len(feats))]] * np.float32(rng.uniform(0.5, 1.5))
            for _ in range(arity)]


def _apply(op: str, args: list) -> np.ndarray:
    fn = OPS[op][1]
    return np.asarray(fn(*args), dtype=np.float64)


@pytest.mark.parametrize("op", sorted(OPS.keys()))
def test_operator_is_causal(op: str):
    """每个算子：截断后重算的历史列必须与全量一致。"""
    feats = _synthetic_panel()
    args = _inputs_for(op, feats, seed=hash(op) % 10_000)
    full = _apply(op, args)
    assert full.shape == (N, T), f"{op} 输出形状异常 {full.shape}"
    for t in CUTS:
        cut_args = [a[:, : t + 1] for a in args]
        part = _apply(op, cut_args)
        a = part[:, : t + 1]
        b = full[:, : t + 1]
        assert np.allclose(a, b, rtol=0, atol=0, equal_nan=True), (
            f"{op} 在截断点 t={t} 处历史值发生变化 → 用了未来数据（前视）")


@pytest.mark.parametrize("op", sorted(OPS.keys()))
def test_operator_finite_and_shape(op: str):
    feats = _synthetic_panel(seed=11)
    args = _inputs_for(op, feats, seed=99)
    out = _apply(op, args)
    assert out.shape == (N, T)
    assert not np.isinf(out).any(), f"{op} 出现 inf"


@pytest.mark.parametrize("seed", [7, 2026, 3407])
def test_random_formulas_are_causal(seed: int):
    """随机组合公式（比单算子更接近搜索空间）：同样必须截断不变。"""
    feats = _synthetic_panel(seed=seed % 100)
    rng = np.random.default_rng(seed)
    for _ in range(6):
        tokens = random_tree(rng, tuple(feats.keys()), max_nodes=10)
        sig_full = interpret(tokens, feats)
        if sig_full is None:
            continue
        for t in CUTS:
            sig_cut = interpret(tokens, _truncate(feats, t))
            assert sig_cut is not None, "截断后无法求值（形状相关逻辑异常）"
            assert np.allclose(
                np.asarray(sig_cut[:, : t + 1], dtype=np.float64),
                np.asarray(sig_full[:, : t + 1], dtype=np.float64),
                rtol=0, atol=0, equal_nan=True,
            ), f"公式 {tokens} 在截断点 {t} 处用了未来数据"


def test_jump_regression_min_periods():
    """JUMP 修复后的具体行为：min_periods 内为 0，之后才可能出现正值。"""
    x = np.zeros((3, 100), dtype=np.float32)
    x[:, 80] = 50.0                      # 极端跳变
    from backend.alpha.dsl import _op_jump
    out = _op_jump(x)
    assert np.all(out[:, :60] == 0), "min_periods 之前必须为 0"
    assert out[:, 80].max() > 0, "极端跳变应被识别"
