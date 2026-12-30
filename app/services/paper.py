"""模拟盘撮合引擎（06 §6.4）。纯函数，不接触数据库。

主动成交：盘口 VWAP、不超过可见深度、taker 费率估算。
被动成交：保守模型 conservative_touch_no_fill —— 仅价格严格穿过（买单 best_ask < 限价，
卖单 best_bid > 限价）才成交；仅触及不成交；maker 费率 0。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from app.adapters.polymarket_public import OrderBookDTO
from app.money import D, ZERO, q8
from app.services.fees import fee_est

@dataclass
class FillLeg:
    price: Decimal
    size: Decimal
    fee: Decimal
    role: str  # TAKER / MAKER


@dataclass
class MatchResult:
    fills: list[FillLeg] = field(default_factory=list)
    remaining: Decimal = ZERO
    status_hint: str = "OPEN"  # FILLED / PARTIALLY_FILLED / OPEN / EXPIRED / REJECTED
    reason: str | None = None

    @property
    def filled(self) -> Decimal:
        return sum((f.size for f in self.fills), ZERO)


def book_age_ok(book: OrderBookDTO, now: datetime, max_age_sec: int) -> bool:
    age_ms = int(now.timestamp() * 1000) - book.ts_ms
    # CLOB /book 的 timestamp 可能比本机时钟快约 0.5–1 秒（服务器时钟/网络往返造成），
    # 之前用 age_ms >= 0 会把刚拉到的实时盘口误判为“已过期”，导致预览/参考股数永远拿不到盘口。
    # 允许同等幅度的未来偏差（对称容忍 max_age_sec）。
    return -max_age_sec * 1000 <= age_ms <= max_age_sec * 1000


def match_active(*, side: str, limit_price: Decimal, size: Decimal, order_type: str,
                 book: OrderBookDTO, fee_rate: Decimal, now: datetime | None = None,
                 max_age_sec: int | None = None) -> MatchResult:
    """主动吃单撮合。max_age_sec 给定时校验盘口新鲜度。"""
    price = D(limit_price)
    qty = D(size)
    if now is not None and max_age_sec is not None and not book_age_ok(book, now, max_age_sec):
        return MatchResult(remaining=qty, status_hint=_no_book_status(order_type), reason="STALE_BOOK")
    if side == "BUY":
        levels = sorted([(b.price, b.size) for b in book.asks if b.size > 0 and b.price <= price], key=lambda x: x[0])
    else:
        levels = sorted([(b.price, b.size) for b in book.bids if b.size > 0 and b.price >= price],
                        key=lambda x: x[0], reverse=True)
    remaining = qty
    fills: list[FillLeg] = []
    for lvl_price, lvl_size in levels:
        if remaining <= 0:
            break
        take = min(remaining, lvl_size)
        if take <= 0:
            continue
        fee = q8(fee_est(take, fee_rate, lvl_price))
        fills.append(FillLeg(price=lvl_price, size=take, fee=fee, role="TAKER"))
        remaining -= take
    if remaining == qty and qty > 0:
        # 无任何可成交深度
        return MatchResult(remaining=qty, status_hint=_no_book_status(order_type), reason="NO_CROSS")
    if order_type == "FOK" and remaining > 0:
        return MatchResult(remaining=qty, status_hint="EXPIRED", reason="FOK_NOT_FILLED")
    if remaining <= 0:
        return MatchResult(fills=fills, remaining=ZERO, status_hint="FILLED")
    if order_type in ("FAK",):
        return MatchResult(fills=fills, remaining=ZERO, status_hint="PARTIALLY_FILLED", reason="FAK_REMAINDER_CANCELED")
    return MatchResult(fills=fills, remaining=remaining, status_hint="PARTIALLY_FILLED")


def _no_book_status(order_type: str) -> str:
    return "EXPIRED" if order_type in ("FOK", "FAK") else "OPEN"


def match_passive(*, side: str, limit_price: Decimal, remaining: Decimal, book: OrderBookDTO,
                  fee_rate: Decimal, fraction: Decimal = Decimal("1"),
                  queue_model: str = "conservative_touch_no_fill",
                  now: datetime | None = None, max_age_sec: int | None = None,
                  order_ts_ms: int | None = None) -> MatchResult:
    """挂单被动成交（maker 0 费）。只允许严格穿价；仅触及不成交。"""
    price = D(limit_price)
    rem = D(remaining)
    if rem <= 0:
        return MatchResult(remaining=ZERO, status_hint="FILLED")
    if now is not None and max_age_sec is not None and not book_age_ok(book, now, max_age_sec):
        return MatchResult(remaining=rem, status_hint="OPEN", reason="STALE_BOOK")
    if order_ts_ms is not None and book.ts_ms <= order_ts_ms:
        return MatchResult(remaining=rem, status_hint="OPEN", reason="BOOK_NOT_AFTER_ORDER")
    if queue_model == "strict_through_only":
        pass_through = True
    else:
        pass_through = True  # conservative_touch_no_fill 也要求严格穿价
    if side == "BUY":
        if book.best_ask is None:
            return MatchResult(remaining=rem, status_hint="OPEN", reason="NO_ASK")
        crossed = book.best_ask < price
        opp_size = next((a.size for a in book.asks if a.price == book.best_ask), ZERO)
    else:
        if book.best_bid is None:
            return MatchResult(remaining=rem, status_hint="OPEN", reason="NO_BID")
        crossed = book.best_bid > price
        opp_size = next((b.size for b in book.bids if b.price == book.best_bid), ZERO)
    if not (pass_through and crossed):
        return MatchResult(remaining=rem, status_hint="OPEN", reason="touch_no_fill")
    capacity = q8(opp_size * D(fraction))
    take = min(rem, capacity)
    if take <= 0:
        return MatchResult(remaining=rem, status_hint="OPEN", reason="no_liquidity")
    fills = [FillLeg(price=price, size=take, fee=ZERO, role="MAKER")]
    left = rem - take
    return MatchResult(fills=fills, remaining=left, status_hint="FILLED" if left <= 0 else "PARTIALLY_FILLED")
