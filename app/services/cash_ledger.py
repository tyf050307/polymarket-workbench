"""现金账本（append-only，PAPER 与 LIVE 共用）。口径见 03 §2.4/§3、05 §4.1。"""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock, now_iso
from app.errors import AppError, Conflict
from app.models import CashLedger, Market, Order, Position, TradingBook
from app.money import D, ZERO, money_str, q8
from app.services.fees import category_rate, fee_est

TERMINAL_ORDER_STATUSES = ("FILLED", "CANCELED", "REJECTED", "EXPIRED")
NON_TERMINAL_ORDER_STATUSES = ("SUBMITTING", "OPEN", "PARTIALLY_FILLED", "CANCEL_REQUESTED", "UNKNOWN")


class CashLedgerService:
    def __init__(self, session: Session, clock: Clock | None = None) -> None:
        self.session = session
        self.clock = clock or SystemClock()

    # ---------- append-only ----------
    def _last(self, book_id: str) -> CashLedger | None:
        return self.session.scalar(
            select(CashLedger).where(CashLedger.book_id == book_id)
            .order_by(CashLedger.seq.desc()).limit(1)
        )

    def append(self, book_id: str, entry_type: str, amount: Decimal | str,
               ref_type: str | None = None, ref_id: str | None = None,
               note: str | None = None) -> CashLedger:
        amt = D(amount)
        last = self._last(book_id)
        if entry_type == "INITIAL_CAPITAL":
            existing = self.session.scalar(
                select(CashLedger).where(
                    CashLedger.book_id == book_id, CashLedger.entry_type == "INITIAL_CAPITAL"
                )
            )
            if existing is not None:
                raise Conflict("INITIAL_CAPITAL 已存在，每个账本只允许一条")
            if last is not None:
                raise Conflict("INITIAL_CAPITAL 必须为首条账本记录")
        prev = D(last.balance_after) if last is not None else ZERO
        seq = (last.seq + 1) if last is not None else 1
        balance = q8(prev + amt)
        ts = now_iso(self.clock)
        row = CashLedger(
            seq=seq, book_id=book_id, entry_type=entry_type, amount=money_str(amt),
            balance_after=money_str(balance), ref_type=ref_type, ref_id=ref_id,
            note=note, created_at=ts,
        )
        self.session.add(row)
        self.session.flush()
        return row

    # ---------- queries ----------
    def cash_balance(self, book_id: str) -> Decimal:
        last = self._last(book_id)
        if last is None:
            return ZERO
        rows = self.session.scalars(select(CashLedger.amount).where(CashLedger.book_id == book_id)).all()
        summed = sum((D(a) for a in rows), ZERO)
        if summed != D(last.balance_after):
            raise AppError(
                f"cash_ledger 不一致: sum={summed} balance_after={last.balance_after}",
                code="LEDGER_INCONSISTENT", http_status=500,
            )
        return D(last.balance_after)

    def _fee_rate_for_order(self, order: Order) -> Decimal:
        market = self.session.get(Market, order.market_id)
        if market is None:
            return ZERO
        if market.fee_rate is not None:
            return D(market.fee_rate)
        return category_rate(market.category)

    def reserved_cash(self, book_id: str) -> Decimal:
        # 账本按 book_id 隔离：PAPER 只含 simulated=1 订单，LIVE 只含 simulated=0 订单；两者都冻结未成交买单资金
        orders = self.session.scalars(
            select(Order).where(
                Order.book_id == book_id,
                Order.side == "BUY",
                Order.status.in_(NON_TERMINAL_ORDER_STATUSES),
            )
        ).all()
        total = ZERO
        for o in orders:
            remaining = D(o.size) - D(o.filled_size)
            if remaining <= 0:
                continue
            price = D(o.price)
            rate = self._fee_rate_for_order(o)
            total += remaining * price + fee_est(remaining, rate, price)
        return q8(total)

    def available_cash(self, book_id: str) -> Decimal:
        return q8(self.cash_balance(book_id) - self.reserved_cash(book_id))

    def total_equity(self, book_id: str, marks: dict[str, Decimal] | None = None) -> Decimal:
        """`total_equity = cash_balance + Σ(持仓股数 × 标记价格)`（03 §3.9、05 §4.1、06 §2.4）。

        标记价优先级：调用方显式传入的 marks → 持仓行的 `market_price`（对账时按交易所
        current_price 刷新）→ `avg_cost`（规格：无可用价格时该持仓按成本计）。
        """
        marks = marks or {}
        cash = self.cash_balance(book_id)
        positions = self.session.scalars(select(Position).where(Position.book_id == book_id)).all()
        value = ZERO
        for p in positions:
            qty = D(p.qty)
            if qty <= 0:
                continue
            mark = marks.get(p.token_id)
            if mark is None:
                mark = D(p.market_price) if p.market_price is not None else (
                    D(p.avg_cost) if p.avg_cost is not None else ZERO)
            value += qty * mark
        return q8(cash + value)

    def ledger_rows(self, book_id: str, limit: int = 500) -> list[CashLedger]:
        return list(
            self.session.scalars(
                select(CashLedger).where(CashLedger.book_id == book_id)
                .order_by(CashLedger.seq.asc()).limit(limit)
            ).all()
        )

    def create_paper_book(self, name: str, initial_capital: Decimal | str,
                          strategy_id: str | None = None) -> TradingBook:
        cap = q8(initial_capital)
        if cap <= 0:
            raise ValueError("PAPER initial_capital must be > 0")
        ts = now_iso(self.clock)
        book = TradingBook(
            mode="PAPER", strategy_id=strategy_id, name=name,
            initial_capital=money_str(cap), base_currency="USDC",
            created_at=ts, is_active=1,
        )
        self.session.add(book)
        self.session.flush()
        self.append(book.id, "INITIAL_CAPITAL", cap, ref_type="book", ref_id=book.id,
                    note="PAPER 初始资金")
        return book
