"""Decimal 资金运算工具。禁止 float 参与资金计算。"""
from __future__ import annotations

from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation

Q8 = Decimal("0.00000001")
ZERO = Decimal("0")


def D(value: Decimal | str | int) -> Decimal:
    """只接受 Decimal/str/int；float 直接报错（避免隐式浮点误差进入资金计算）。"""
    if isinstance(value, bool):
        raise TypeError("bool is not a numeric value")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, (str, int)):
        try:
            d = Decimal(str(value).strip())
        except InvalidOperation as exc:
            raise ValueError(f"invalid decimal: {value!r}") from exc
    else:
        raise TypeError(f"float/other not allowed for money values: {type(value).__name__}")
    if not d.is_finite():
        raise ValueError(f"non-finite decimal: {value!r}")
    return d


def q8(value: Decimal | str | int) -> Decimal:
    return D(value).quantize(Q8, rounding=ROUND_HALF_UP)


def q8_down(value: Decimal | str | int) -> Decimal:
    return D(value).quantize(Q8, rounding=ROUND_DOWN)


def money_str(value: Decimal | str | int) -> str:
    """规范化存储字符串：8 位小数、无科学计数法、不用 -0。"""
    d = q8(value)
    if d == 0:
        d = Decimal("0.00000000")
    return f"{d:f}"


def money_down_str(value: Decimal | str | int) -> str:
    d = q8_down(value)
    if d == 0:
        d = Decimal("0.00000000")
    return f"{d:f}"


def to_dec_str(value: float) -> str:
    """仅用于把外部 JSON 的数值安全转成字符串（不用于内部计算）。"""
    if isinstance(value, float):
        return repr(value)
    return str(value)
