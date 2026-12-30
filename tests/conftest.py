from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.orm import Session

from app.adapters.polymarket_public import BookLevel, OrderBookDTO
from app.clock import FixedClock
from app.config import Settings
from app.db import init_schema, make_engine, make_session_factory
from app.models import Market, MarketToken, TradingBook
from app.runtime import RuntimeState
from app.services.config_service import ConfigService


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock(datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc))


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        UI_ACCESS_TOKEN="test-token",
        DB_PATH=str(tmp_path / "test.db"),
        SCHEDULER_ENABLED=False,
        ALLOW_LIVE_TRADING=False,
        A09_ORDER_IDENTITY_VERIFIED=False,
        LIVE_MANUAL_APPROVAL=False,
        LIVE_AUTOMATED_APPROVAL=False,
        ARCHIVE_ENABLED=False,
    )


@pytest.fixture
def engine(tmp_path):
    eng = make_engine(tmp_path / "unit.db")
    init_schema(eng)
    yield eng
    eng.dispose()


@pytest.fixture
def session(engine) -> Session:
    sf = make_session_factory(engine)
    s = sf()
    yield s
    s.close()


@pytest.fixture
def runtime(clock) -> RuntimeState:
    return RuntimeState(clock=clock)


@pytest.fixture
def config(session, clock) -> ConfigService:
    svc = ConfigService(session, clock)
    svc.ensure_defaults()
    return svc


def make_book(dto_time: datetime | None = None, **kwargs) -> OrderBookDTO:
    ts_ms = int((dto_time or datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)).timestamp() * 1000)
    return OrderBookDTO(
        token_id=kwargs.get("token_id", "TOK-YES"),
        ts_ms=kwargs.get("ts_ms", ts_ms),
        bids=[BookLevel(Decimal(p), Decimal(s)) for p, s in kwargs.get("bids", [("0.48", "100")])],
        asks=[BookLevel(Decimal(p), Decimal(s)) for p, s in kwargs.get("asks", [("0.52", "100")])],
        best_bid=Decimal(kwargs["best_bid"]) if "best_bid" in kwargs else Decimal(kwargs.get("bids", [("0.48", "100")])[0][0]),
        best_ask=Decimal(kwargs["best_ask"]) if "best_ask" in kwargs else Decimal(kwargs.get("asks", [("0.52", "100")])[0][0]),
        spread=None,
    )


class FakePublic:
    """测试用公共客户端替身。"""

    def __init__(self) -> None:
        self.books: dict[str, OrderBookDTO | None] = {}
        self.gamma_markets: list[dict[str, Any]] = []

    def get_book(self, token_id: str) -> OrderBookDTO:
        from app.errors import ExchangeError

        b = self.books.get(token_id)
        if b is None:
            raise ExchangeError(f"no book for {token_id}")
        return b

    def list_markets(self, *, closed: bool = False, limit: int = 50, offset: int = 0) -> list[dict]:
        return self.gamma_markets[:limit]

    def get_prices_history(self, token_id: str, *, interval: str = "1d", fidelity: int = 10):
        return {"data": []}


@pytest.fixture
def fake_public() -> FakePublic:
    return FakePublic()


@pytest.fixture
def paper_book(session, clock) -> TradingBook:
    from app.services.cash_ledger import CashLedgerService

    svc = CashLedgerService(session, clock)
    book = svc.create_paper_book("测试模拟盘", Decimal("50.00"))
    session.flush()
    return book


@pytest.fixture
def market(session, clock) -> Market:
    ts = "2026-12-19T12:00:00.000Z"
    m = Market(
        id="0xmarket1", event_id="evt-1", slug="test-market", question="Will X happen?",
        category="politics", neg_risk=0, tick_size="0.01", min_order_size="5",
        end_date_utc="2027-01-01T00:00:00.000Z", rules_text="test rules",
        resolution_source="test", fees_enabled=1, fee_rate="0.01000000", fee_type="politics_fees",
        fee_schedule_json=json.dumps({"rate": "0.01"}), status="OPEN", is_archived=0,
        updated_at=ts, created_at=ts,
    )
    session.add(m)
    session.add(MarketToken(token_id="TOK-YES", market_id=m.id, outcome="YES", outcome_index=0, created_at=ts))
    session.add(MarketToken(token_id="TOK-NO", market_id=m.id, outcome="NO", outcome_index=1, created_at=ts))
    session.flush()
    return m


@pytest.fixture
def future_iso(clock) -> str:
    return (clock.now() + timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
