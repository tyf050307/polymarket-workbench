"""FIFO 持仓、成本与已实现盈亏（03 §2.4、06 §2.1）。"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock, now_iso
from app.errors import InsufficientShares
from app.models import (
    CostEntry, Order, Position, PositionLot, RealizedTrade, Trade,
)
from app.money import D, ZERO, money_str, q8
from app.services.cash_ledger import CashLedgerService

NON_TERMINAL_ORDER_STATUSES = ("SUBMITTING", "OPEN", "PARTIALLY_FILLED", "CANCEL_REQUESTED", "UNKNOWN")


class PositionService:
    def __init__(self, session: Session, clock: Clock | None = None) -> None:
        self.session = session
        self.clock = clock or SystemClock()
        self.ledger = CashLedgerService(session, self.clock)

    def apply_fill(self, trade: Trade, *, fee_schedule_snapshot: dict[str, Any] | None = None) -> None:
        """成交落库后在同一事务中更新账本、FIFO 批次、已实现盈亏与持仓快照。"""
        self.session.flush()
        size = D(trade.size)
        price = D(trade.price)
        fee = D(trade.fee)
        if size <= 0:
            raise ValueError("trade size must be > 0")
        ts = trade.traded_at

        # 交易成本逐笔记账（CST-03）：只作审计，不再从盈亏扣一次
        details = {
            "liquidity_role": trade.liquidity_role,
            "fee_asset": trade.fee_asset,
            "fee_schedule": fee_schedule_snapshot or {},
        }
        self.session.add(CostEntry(
            ts=ts, book_id=trade.book_id, category="TRADE_FEE", amount=money_str(fee),
            currency=trade.fee_asset or "USDC", ref_type="trade", ref_id=trade.id,
            details_json=json.dumps(details, ensure_ascii=False), source="ACTUAL", created_at=ts,
        ))

        if trade.side == "BUY":
            principal = size * price
            unit_cost = (principal + fee) / size
            self.ledger.append(trade.book_id, "BUY_PRINCIPAL", -principal,
                               ref_type="trade", ref_id=trade.id)
            if fee > 0:
                self.ledger.append(trade.book_id, "BUY_FEE", -fee, ref_type="trade", ref_id=trade.id)
            self.session.add(PositionLot(
                book_id=trade.book_id, token_id=trade.token_id, open_trade_id=trade.id,
                qty_opened=money_str(size), qty_remaining=money_str(size),
                unit_cost=money_str(unit_cost), opened_at=ts, created_at=ts,
            ))
            self.session.flush()
        elif trade.side == "SELL":
            self._close_with_sell(trade, size, price, fee, ts)
        else:
            raise ValueError(f"unknown side {trade.side!r}")

        self.rebuild_position(trade.book_id, trade.token_id)

    def _close_with_sell(self, trade: Trade, size: Decimal, price: Decimal, fee: Decimal, ts: str) -> None:
        lots = list(self.session.scalars(
            select(PositionLot).where(
                PositionLot.book_id == trade.book_id,
                PositionLot.token_id == trade.token_id,
                PositionLot.qty_remaining > "0.00000000",
            ).order_by(PositionLot.opened_at.asc(), PositionLot.created_at.asc(), PositionLot.id.asc())
        ).all())
        available = sum((D(l.qty_remaining) for l in lots), ZERO)
        if available < size:
            raise InsufficientShares(f"可平仓股数不足: need={size} have={available}")
        remaining = size
        for lot in lots:
            if remaining <= 0:
                break
            lot_qty = D(lot.qty_remaining)
            take = min(lot_qty, remaining)
            unit_cost = D(lot.unit_cost)
            cost_basis = q8(take * unit_cost)
            proceeds = q8(take * price)
            close_fee = q8(fee * take / size) if fee > 0 else ZERO
            realized = q8(proceeds - cost_basis - close_fee)
            lot.qty_remaining = money_str(lot_qty - take)
            self.session.add(RealizedTrade(
                book_id=trade.book_id, token_id=trade.token_id, open_lot_id=lot.id,
                close_trade_id=trade.id, qty=money_str(take), proceeds=money_str(proceeds),
                cost_basis=money_str(cost_basis), close_fee=money_str(close_fee),
                realized_pnl=money_str(realized), close_type="SELL", closed_at=ts, created_at=ts,
            ))
            remaining -= take
        self.session.flush()
        self.ledger.append(trade.book_id, "SELL_PROCEEDS", size * price,
                           ref_type="trade", ref_id=trade.id)
        if fee > 0:
            self.ledger.append(trade.book_id, "SELL_FEE", -fee, ref_type="trade", ref_id=trade.id)

    def settle_position(self, book_id: str, token_id: str, *, won: bool,
                        close_type: str = "RESOLUTION", fee: Decimal | str = "0",
                        payout_per_share: Decimal | str | None = None,
                        ts: str | None = None) -> list[RealizedTrade]:
        """结算/赎回平掉某 token 全部剩余批次。赢家赔付默认 1/share。"""
        when = ts or now_iso(self.clock)
        payout = D(payout_per_share) if payout_per_share is not None else (Decimal("1") if won else ZERO)
        fee_total = D(fee)
        lots = list(self.session.scalars(
            select(PositionLot).where(
                PositionLot.book_id == book_id, PositionLot.token_id == token_id,
                PositionLot.qty_remaining > "0.00000000",
            ).order_by(PositionLot.opened_at.asc(), PositionLot.created_at.asc(), PositionLot.id.asc())
        ).all())
        total_qty = sum((D(l.qty_remaining) for l in lots), ZERO)
        out: list[RealizedTrade] = []
        for lot in lots:
            q = D(lot.qty_remaining)
            cost_basis = q8(q * D(lot.unit_cost))
            proceeds = q8(q * payout)
            close_fee = q8(fee_total * q / total_qty) if fee_total > 0 and total_qty > 0 else ZERO
            realized = q8(proceeds - cost_basis - close_fee)
            lot.qty_remaining = "0.00000000"
            rt = RealizedTrade(
                book_id=book_id, token_id=token_id, open_lot_id=lot.id, close_trade_id=None,
                qty=money_str(q), proceeds=money_str(proceeds), cost_basis=money_str(cost_basis),
                close_fee=money_str(close_fee), realized_pnl=money_str(realized),
                close_type=close_type, closed_at=when, created_at=when,
            )
            self.session.add(rt)
            out.append(rt)
        if total_qty > 0:
            total_proceeds = q8(total_qty * payout)
            if close_type == "REDEEM":
                self.ledger.append(book_id, "REDEEM_PAYOUT", total_proceeds, ref_type="settlement",
                                   ref_id=token_id)
                if fee_total > 0:
                    self.ledger.append(book_id, "REDEEM_FEE", -fee_total, ref_type="settlement",
                                       ref_id=token_id)
            else:
                self.ledger.append(book_id, "SETTLEMENT_PAYOUT", total_proceeds, ref_type="settlement",
                                   ref_id=token_id)
            self.session.flush()
        self.rebuild_position(book_id, token_id)
        return out

    def rebuild_position(self, book_id: str, token_id: str) -> None:
        lots = list(self.session.scalars(
            select(PositionLot).where(PositionLot.book_id == book_id, PositionLot.token_id == token_id)
        ).all())
        qty = ZERO
        cost = ZERO
        for l in lots:
            q = D(l.qty_remaining)
            if q > 0:
                qty += q
                cost += q * D(l.unit_cost)
        ts = now_iso(self.clock)
        pos = self.session.get(Position, (book_id, token_id))
        trade = self.session.scalar(
            select(Trade).where(Trade.book_id == book_id, Trade.token_id == token_id)
            .order_by(Trade.traded_at.desc()).limit(1)
        )
        market_id = trade.market_id if trade else (pos.market_id if pos else None)
        outcome = trade.outcome if trade else (pos.outcome if pos else None)
        if pos is None:
            if market_id is None:
                return
            pos = Position(
                book_id=book_id, token_id=token_id, market_id=market_id, outcome=outcome,
                qty="0", avg_cost=None, cost_basis_total="0", updated_at=ts, created_at=ts,
            )
            self.session.add(pos)
        pos.qty = money_str(qty)
        pos.cost_basis_total = money_str(cost)
        pos.avg_cost = money_str(cost / qty) if qty > 0 else None
        # 浮盈必须跟随最新股数重算（03 §3.9）；无标记价时保持 NULL，不凭空造值。
        if pos.market_price is not None:
            mark = D(pos.market_price)
            pos.unrealized_pnl = money_str(q8(qty * mark - cost))
        else:
            pos.unrealized_pnl = None
        pos.updated_at = ts
        self.session.flush()

    def sellable_qty(self, book_id: str, token_id: str) -> Decimal:
        pos = self.session.get(Position, (book_id, token_id))
        held = D(pos.qty) if pos is not None else ZERO
        frozen = self.session.scalars(
            select(Order).where(
                Order.book_id == book_id, Order.token_id == token_id, Order.side == "SELL",
                Order.status.in_(NON_TERMINAL_ORDER_STATUSES),
            )
        ).all()
        for o in frozen:
            rem = D(o.size) - D(o.filled_size)
            if rem > 0:
                held -= rem
        return max(held, ZERO)

    def realized_total(self, book_id: str) -> Decimal:
        rows = self.session.scalars(
            select(RealizedTrade.realized_pnl).where(RealizedTrade.book_id == book_id)
        ).all()
        return q8(sum((D(r) for r in rows), ZERO))
