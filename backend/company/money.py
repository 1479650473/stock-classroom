# -*- coding: utf-8 -*-
"""金额口径：对外 Decimal（元），落库整数分（fen）。

**唯一约定**（全包强制，测试覆盖）：

- 数据库里的金额列一律是 ``INTEGER`` **分**（人民币 fen），永不用 REAL；
- 服务层 dataclass 暴露 ``Decimal`` 元，由 :func:`fen_to_money` 精确还原；
- 入参接受 ``Decimal / int / str / float``，float 一律先转 ``str`` 再 ``Decimal``，
  禁止 ``Decimal(0.1)`` 这种二进制误差路径；
- 费用/滑点与 :mod:`backend.workbench.protocol` 的常量对齐，见 ``paper.py``。

这样 ``0.1 + 0.2`` 类问题不会进入账本：分是整数，Decimal 只做展示与比例。
"""
from __future__ import annotations

import math
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from .errors import ValidationError

CENT = Decimal("0.01")
ZERO = Decimal("0")
HUNDRED = Decimal("100")

_PLACES = {
    "0.01": Decimal("0.01"),
    "0.0001": Decimal("0.0001"),
    "0.000001": Decimal("0.000001"),
    "0.00000001": Decimal("0.00000001"),
    "1": Decimal("1"),
}


def to_decimal(value: object, field: str = "amount") -> Decimal:
    """把入参转成有限 Decimal；bool / NaN / Inf / 空串一律拒绝。"""
    if isinstance(value, bool):
        raise ValidationError(f"{field} 不能是 bool", detail={"field": field})
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValidationError(f"{field} 不能是 NaN/Inf", detail={"field": field})
        # float → str → Decimal：避免 0.1 的二进制尾巴进入账本
        result = Decimal(str(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValidationError(f"{field} 不能为空", detail={"field": field})
        try:
            result = Decimal(text)
        except InvalidOperation:
            raise ValidationError(
                f"{field} 不是合法数字: {value!r}", detail={"field": field}
            ) from None
    else:
        raise ValidationError(
            f"{field} 类型不支持: {type(value).__name__}", detail={"field": field}
        )
    if not result.is_finite():
        raise ValidationError(f"{field} 不能是 NaN/Inf", detail={"field": field})
    return result


def to_fen(value: object, field: str = "amount") -> int:
    """元 → 分（四舍五入到 0.01 元，ROUND_HALF_UP）。

    注意：价格也走这里（A 股最小报价单位 0.01 元），超过 2 位小数的价格会被
    明确量化并在 README 中记录，不做静默截断。
    """
    amount = to_decimal(value, field) * HUNDRED
    try:
        return int(amount.quantize(_PLACES["1"], rounding=ROUND_HALF_UP))
    except InvalidOperation:
        raise ValidationError(f"{field} 数值超出可表示范围", detail={"field": field}) from None


def fen_to_money(fen: int) -> Decimal:
    """分 → 元（Decimal，精确；余额/市值均可用）。"""
    if isinstance(fen, bool) or not isinstance(fen, int):
        raise ValidationError(f"fen 必须是 int，收到 {type(fen).__name__}", detail={"field": "fen"})
    return (Decimal(fen) / HUNDRED).quantize(CENT, rounding=ROUND_HALF_UP)


def q(value: object, places: str = "0.01") -> Decimal:
    """按指定精度量化（默认分）。"""
    step = _PLACES.get(places)
    if step is None:
        raise ValidationError(f"不支持的精度: {places}", detail={"field": "places"})
    return to_decimal(value, "value").quantize(step, rounding=ROUND_HALF_UP)


def ratio(value: object, field: str = "ratio") -> Decimal:
    """比例（回撤/暴露/换手），必须 >= 0。"""
    result = to_decimal(value, field)
    if result < 0:
        raise ValidationError(f"{field} 不能为负", detail={"field": field})
    return result


def ratio_str(value: Decimal, places: str = "0.000001") -> str:
    """比例落库的稳定字符串（定点、无指数记法）。"""
    return format(q(value, places), "f")


def money_str(value: object) -> str:
    """金额展示：两位小数、无千分位。"""
    return format(q(value, "0.01"), "f")


__all__ = [
    "CENT",
    "HUNDRED",
    "ZERO",
    "fen_to_money",
    "money_str",
    "q",
    "ratio",
    "ratio_str",
    "to_decimal",
    "to_fen",
]
