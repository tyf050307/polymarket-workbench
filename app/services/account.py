"""账户与账本服务。"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.polymarket_public import PolymarketPublicClient
from app.clock import Clock, SystemClock, now_iso
from app.config import Settings
from app.models import Position, TradingBook
from app.money import D, ZERO, money_str
from app.runtime import RuntimeState
from app.services.cash_ledger import CashLedgerService
from app.services.config_service import ConfigService
from app.services.positions import PositionService


class AccountService:
    def __init__(self, session: Session, settings: Settings, runtime: RuntimeState,
                 config: ConfigService, public: PolymarketPublicClient | None = None,
                 clock: Clock | None = None) -> None:
        self.session = session
        self.settings = settings
        self.runtime = runtime
        self.config = config
        self.public = public
        self.clock = clock or SystemClock()
        self.ledger = CashLedgerService(session, self.clock)
        self.positions = PositionService(session, self.clock)

    def ensure_paper_book(self) -> TradingBook:
        book = self.session.scalar(
            select(TradingBook).where(TradingBook.mode == "PAPER",
                                      TradingBook.strategy_id.is_(None),
                                      TradingBook.is_active == 1).limit(1)
        )
        if book is not None:
            return book
        cap = self.config.get_str("paper_initial_capital") if "paper_initial_capital" else "50"
        book = self.ledger.create_paper_book("默认模拟盘", D(cap))
        self.runtime.paper_book_id = book.id
        return book

    def ensure_live_book(self) -> TradingBook:
        book = self.session.scalar(
            select(TradingBook).where(TradingBook.mode == "LIVE",
                                      TradingBook.is_active == 1).limit(1)
        )
        if book is not None:
            return book
        ts = now_iso(self.clock)
        book = TradingBook(mode="LIVE", strategy_id=None, name="真实账户", initial_capital=None,
                           base_currency="USDC", created_at=ts, is_active=1)
        self.session.add(book)
        self.session.flush()
        return book

    def get_book(self, book_id: str) -> TradingBook | None:
        return self.session.get(TradingBook, book_id)

    def active_book(self) -> TradingBook | None:
        if self.runtime.mode == "PAPER" and self.runtime.paper_book_id:
            return self.session.get(TradingBook, self.runtime.paper_book_id)
        if self.runtime.mode == "LIVE" and self.runtime.live_book_id:
            return self.session.get(TradingBook, self.runtime.live_book_id)
        return self.ensure_paper_book() if self.runtime.mode == "READ_ONLY" and self.session.scalar(
            select(TradingBook).where(TradingBook.mode == "PAPER", TradingBook.strategy_id.is_(None))
        ) else None

    def overview(self, book_id: str) -> dict[str, Any]:
        book = self.session.get(TradingBook, book_id)
        cash = self.ledger.cash_balance(book_id)
        reserved = self.ledger.reserved_cash(book_id)
        available = self.ledger.available_cash(book_id) if (book is None or book.mode != "LIVE") else cash - reserved
        positions = list(self.session.scalars(select(Position).where(Position.book_id == book_id)).all())
        unrealized = ZERO
        pos_rows = []
        for p in positions:
            qty = D(p.qty)
            if qty <= 0:
                continue
            mark = p.market_price
            mark_d = D(mark) if mark is not None else (D(p.avg_cost) if p.avg_cost is not None else ZERO)
            cost = D(p.cost_basis_total)
            upnl = qty * mark_d - cost
            unrealized += upnl
            pos_rows.append({
                "token_id": p.token_id, "market_id": p.market_id, "outcome": p.outcome,
                "qty": money_str(qty), "avg_cost": p.avg_cost, "cost_basis_total": p.cost_basis_total,
                "market_price": money_str(mark_d), "unrealized_pnl": money_str(upnl),
            })
        equity = self.ledger.total_equity(book_id)
        return {
            "book": {
                "id": book.id, "mode": book.mode, "name": book.name,
                "initial_capital": book.initial_capital,
            } if book else None,
            "trading_mode": self.runtime.mode,
            "live_unlocked": self.runtime.mode == "LIVE",
            "live_scope": self.runtime.live_scope,
            "allow_live_trading": self.settings.allow_live_trading,
            "a09_verified": bool(self.settings.a09_verified and self.runtime.a09_verified),
            "kill_switch_engaged": self.runtime.kill_switch_engaged,
            "recon_status": self.runtime.recon_status,
            "cash_balance": money_str(cash),
            "reserved_cash": money_str(reserved),
            "available_cash": money_str(available),
            "total_equity": money_str(equity),
            "realized_pnl_total": money_str(self.positions.realized_total(book_id)),
            "unrealized_pnl": money_str(unrealized),
            "positions": pos_rows,
        }
