"""按需检查真实持仓的退出条件，不创建条件单或订单。"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from app.adapters.polymarket_public import OrderBookDTO
from app.money import D, ZERO, money_str
from app.services.conditional import evaluate_stop_loss
from app.services.config_service import ConfigService
from app.services.paper import book_age_ok, match_active


def _number(raw: Any) -> Decimal | None:
    try:
        return D(str(raw)) if raw is not None else None
    except ValueError:
        return None


def check_position(position: dict[str, Any], book: OrderBookDTO | None, config: ConfigService,
                   now: datetime, *, fee_rate: Any = None, min_size: Any = None,
                   take_profit: Any = None) -> dict[str, Any]:
    row = {"token_id": str(position.get("token_id") or ""),
           "market_id": str(position.get("condition_id") or ""),
           "title": position.get("title") or position.get("event_title") or position.get("condition_id"),
           "outcome": position.get("outcome"), "status": "UNAVAILABLE", "estimated_proceeds": None}
    if position.get("redeemable") is True:
        return {**row, "status": "REDEEMABLE", "reason": "SETTLED"}
    qty = _number(position.get("current_size"))
    entry = _number(position.get("avg_price"))
    if qty is None or qty <= 0:
        return {**row, "reason": "NO_SIZE"}
    if entry is None or not 0 < entry <= 1:
        return {**row, "reason": "NO_COST"}
    # 这里拿到的 book 是刚调用交易所 CLOB /book 返回的实时结果；其 ts_ms 是「盘口最后一次更新时间」，
    # 盘口数量/价格几分钟没变时该时间会很旧（还可能有轻微服务器时钟偏差），不能当作快照过期判据。
    if book is None or book.source != "LIVE":
        return {**row, "reason": "NO_FRESH_BOOK"}
    bid = book.best_bid
    if bid is None or not 0 < bid <= 1:
        return {**row, "reason": "NO_BID"}

    stop = evaluate_stop_loss(config, entry, bid)
    target = _number(take_profit)
    result = {**row, "quantity": money_str(qty), "entry": money_str(entry), "best_bid": money_str(bid),
              "relative_change": money_str((bid - entry) / entry), "price_change": money_str(bid - entry),
              "stop_logic": stop["logic"], "ts_ms": book.ts_ms,
              "stop_drawdown": money_str(config.get_decimal("stop_loss_price_drawdown_pct")),
              "stop_points": money_str(config.get_decimal("stop_loss_probability_points")),
              "take_profit": money_str(target) if target is not None else None,
              "settle_if_wins": money_str(qty), "settle_if_loses": money_str(ZERO),
              "status": "NO_TRIGGER", "reason": "NONE"}
    if stop["triggered"]:
        reason = "BOTH" if stop["price_condition"] and stop["probability_condition"] else (
            "DRAWDOWN" if stop["price_condition"] else "POINTS")
        result.update(status="STOP_LOSS", reason=reason)
    elif target is not None and bid >= target:
        result.update(status="PROFIT_REVIEW", reason="TARGET")
    elif target is None and bid > entry and bid >= config.get_decimal("position_profit_review_bid"):
        result.update(status="PROFIT_REVIEW", reason="SMALL_UPSIDE")

    minimum = _number(min_size)
    rate = _number(fee_rate)
    # SDK 股数最多两位，不能向上取整；这是可见买盘估算，不扣挂单冻结。
    order_qty = (qty * 100).to_integral_value(rounding="ROUND_FLOOR") / 100
    result["min_qty"] = money_str(minimum) if minimum is not None else None
    result["below_minimum"] = minimum is not None and order_qty < minimum
    if order_qty <= 0 or result["below_minimum"]:
        return result
    matched = match_active(side="SELL", limit_price=ZERO, size=order_qty,
                           order_type="FAK", book=book, fee_rate=rate or ZERO)
    covered = matched.filled
    result.update(covered_qty=money_str(covered), full_exit_covered=covered >= qty)
    if covered > 0 and rate is not None and minimum is not None:
        gross = sum((leg.price * leg.size for leg in matched.fills), ZERO)
        fee = sum((leg.fee for leg in matched.fills), ZERO)
        result.update(estimated_proceeds=money_str(gross - fee), estimated_average=money_str(gross / covered),
                      estimated_fee=money_str(fee))
    return result
