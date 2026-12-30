"""手续费与盘口 VWAP（唯一口径 05 §2 / 06 §3）。"""
from __future__ import annotations

from decimal import Decimal
from typing import Iterable, Sequence

from app.money import D, ZERO, q8

# 分类费率仅作参考默认；运行时以市场元数据 fee_rate / CLOB /fee-rate 为准。
# 键均为小写类别名。未知类别按高值兜底，避免低估成本。
REFERENCE_CATEGORY_TAKER_RATES: dict[str, str] = {
    "geopolitics": "0",
    "politics": "0.01",
    "economics": "0.01",
    "economy": "0.01",
    "culture": "0.01",
    "weather": "0.01",
    "crypto": "0.01",
    "finance": "0.05",
    "tech": "0.05",
    "technology": "0.05",
    "sports": "0.05",
    "elections": "0.05",
    "other": "0.05",
    "combos": "0.05",
}
UNKNOWN_CATEGORY_RATE = Decimal("0.05")


def category_rate(category: str | None) -> Decimal:
    if not category:
        return UNKNOWN_CATEGORY_RATE
    key = category.strip().lower()
    if key == "geopolitics":
        return ZERO
    if key in REFERENCE_CATEGORY_TAKER_RATES:
        return D(REFERENCE_CATEGORY_TAKER_RATES[key])
    return UNKNOWN_CATEGORY_RATE


def fee_per_share(fee_rate: Decimal | str, price: Decimal | str) -> Decimal:
    """每股价费估计：fee_rate × p × (1 − p)。"""
    r = D(fee_rate)
    p = D(price)
    if r < 0 or p < 0 or p > 1:
        raise ValueError("invalid fee_rate/price")
    return q8(r * p * (Decimal("1") - p))


def fee_est(shares: Decimal | str, fee_rate: Decimal | str, price: Decimal | str) -> Decimal:
    """估计手续费 = shares × fee_rate × p × (1 − p)；仅 taker，maker 为 0。"""
    s = D(shares)
    if s < 0:
        raise ValueError("negative shares")
    return q8(s * fee_per_share(fee_rate, price))


def vwap_for_buy(asks: Sequence[tuple[Decimal, Decimal]], shares: Decimal | str) -> tuple[Decimal | None, Decimal]:
    """按卖盘深度吃单的 VWAP。asks 为 [(price, size)] 任意顺序。

    返回 (p_exec, filled_shares)。深度不足时 p_exec=None（06 §3 不可交易）。
    """
    need = D(shares)
    if need <= 0:
        raise ValueError("shares must be > 0")
    levels = sorted(((D(p), D(s)) for p, s in asks if D(s) > 0), key=lambda x: x[0])
    remaining = need
    cost = ZERO
    filled = ZERO
    for p, s in levels:
        take = min(remaining, s)
        cost += p * take
        filled += take
        remaining -= take
        if remaining <= 0:
            break
    if remaining > 0:
        return None, filled
    return q8(cost / filled), filled


def vwap_for_sell(bids: Sequence[tuple[Decimal, Decimal]], shares: Decimal | str) -> tuple[Decimal | None, Decimal]:
    """按买盘深度卖出的 VWAP。bids 为 [(price, size)]。"""
    need = D(shares)
    if need <= 0:
        raise ValueError("shares must be > 0")
    levels = sorted(((D(p), D(s)) for p, s in bids if D(s) > 0), key=lambda x: x[0], reverse=True)
    remaining = need
    proceeds = ZERO
    filled = ZERO
    for p, s in levels:
        take = min(remaining, s)
        proceeds += p * take
        filled += take
        remaining -= take
        if remaining <= 0:
            break
    if remaining > 0:
        return None, filled
    return q8(proceeds / filled), filled


def best_bid_ask(
    bids: Iterable[tuple[Decimal, Decimal]], asks: Iterable[tuple[Decimal, Decimal]]
) -> tuple[Decimal | None, Decimal | None]:
    bl = [D(p) for p, s in bids if D(s) > 0]
    al = [D(p) for p, s in asks if D(s) > 0]
    return (max(bl) if bl else None, min(al) if al else None)
