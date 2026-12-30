from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.main import create_app
from app.models import CashLedger, Market, MarketToken, Order, Position, Trade, TradingBook
from app.money import D, money_str
from app.services.cash_ledger import CashLedgerService
from app.services.config_service import ConfigService
from app.services.fees import fee_est
from app.services.live_sync import LiveBootstrapService
from app.services.reconciliation import (
    ExchangeFill, ExchangeOpenOrder, ExchangePosition, ExchangeState,
    ReconciliationService, exchange_positions_from_public,
)

FUNDER = "0x1111111111111111111111111111111111111111"


class FakeAdapter:
    def __init__(self, *, cash: Decimal = Decimal("10.00000"), open_orders=None, trades=None):
        self.cash = cash
        self.open_orders = open_orders or []
        self.trades = trades or []

    def get_balance_allowance_collateral(self):
        return {"balance": str(int(self.cash * Decimal("1000000")))}

    def get_open_orders(self):
        return self.open_orders

    def get_trades(self):
        return self.trades


class FakePositionsPublic:
    def __init__(self, positions=None, fail=False):
        self.positions = positions or []
        self.fail = fail

    def get_positions(self, user):
        if self.fail:
            raise RuntimeError("data api down")
        assert user == FUNDER
        return self.positions


def _live_book(session, created_at="2026-12-19T11:00:00.000Z") -> TradingBook:
    book = TradingBook(mode="LIVE", name="真实", initial_capital=None, base_currency="USDC",
                       created_at=created_at, is_active=1)
    session.add(book)
    session.flush()
    return book


def test_bootstrap_cash_and_positions_idempotent(session, clock, settings, runtime, config, market):
    book = _live_book(session)
    st = settings.model_copy(update={"poly_funder_address": FUNDER})
    public = FakePositionsPublic([{
        "token_id": "TOK-YES", "condition_id": market.id, "current_size": "11.3333",
        "avg_price": "0.40", "current_price": "0.50", "outcome": "Yes",
    }])
    svc = LiveBootstrapService(session, st, runtime, config, public, clock)
    adapter = FakeAdapter(cash=Decimal("10.00000"))
    r1 = svc.bootstrap(book.id, adapter=adapter)
    assert r1["cash_synced"] is True and r1["positions_synced"] == 1
    ledger = CashLedgerService(session, clock)
    assert ledger.cash_balance(book.id) == Decimal("10.00000000")
    pos = session.get(Position, (book.id, "TOK-YES"))
    assert D(pos.qty) == Decimal("11.3333")
    assert D(pos.avg_cost) == Decimal("0.40")
    assert D(pos.market_price) == Decimal("0.50")
    boot_trades = list(session.scalars(select(Trade).where(
        Trade.book_id == book.id, Trade.source == "SYSTEM")).all())
    assert len(boot_trades) == 1 and boot_trades[0].exchange_trade_id.startswith("bootstrap:")
    # 再次 bootstrap 不重复记账/加仓
    r2 = svc.bootstrap(book.id, adapter=adapter)
    assert r2["cash_synced"] is False and r2["positions_synced"] == 0
    rows = list(session.scalars(select(CashLedger).where(CashLedger.book_id == book.id)).all())
    assert len(rows) == 1
    assert D(session.get(Position, (book.id, "TOK-YES")).qty) == Decimal("11.3333")


def test_build_state_parses_real_trade_shape_and_fees(session, clock, settings, runtime, config, market):
    book = _live_book(session)
    st = settings.model_copy(update={"poly_funder_address": FUNDER})
    ts_sec = int(datetime(2026, 12, 19, 12, 5, 0, tzinfo=timezone.utc).timestamp())
    raw_taker = {
        "id": "0xtrade1", "taker_order_id": "0xorder1", "asset_id": "TOK-YES", "side": "BUY",
        "size": "10", "price": "0.50", "fee_rate_bps": "100", "status": "CONFIRMED",
        "trader_side": "TAKER", "match_time": str(ts_sec), "maker_orders": [],
    }
    raw_maker = {
        "id": "0xtrade2", "taker_order_id": "0xother", "asset_id": "TOK-NO", "side": "SELL",
        "size": "5", "price": "0.60", "fee_rate_bps": "100", "status": "CONFIRMED",
        "trader_side": "MAKER", "match_time": str(ts_sec),
        "maker_orders": [{
            "order_id": "0xmyorder", "maker_address": FUNDER, "matched_amount": "3",
            "price": "0.60", "side": "SELL",
        }],
    }
    adapter = FakeAdapter(open_orders=[{
        "id": "0xopen1", "asset_id": "TOK-YES", "side": "BUY", "price": "0.49",
        "original_size": "5", "size_matched": "0", "status": "LIVE",
    }], trades=[raw_taker, raw_maker])
    rec = ReconciliationService(session, st, runtime, config, clock)
    state = rec.build_state_from_adapter(adapter, book.id, positions=[])
    assert state.cash_balance == Decimal("10.00000")
    assert len(state.open_orders) == 1 and state.open_orders[0].exchange_order_id == "0xopen1"
    assert len(state.fills) == 2
    f1 = next(f for f in state.fills if f.trade_id == "0xtrade1")
    assert f1.side == "BUY" and f1.role == "TAKER" and f1.exchange_order_id == "0xorder1"
    assert f1.fee == fee_est(Decimal("10"), Decimal("0.01"), Decimal("0.50"))
    assert f1.traded_at == "2026-12-19T12:05:00.000Z"
    f2 = next(f for f in state.fills if f.trade_id == "0xtrade2")
    assert f2.side == "SELL" and f2.role == "MAKER" and f2.exchange_order_id == "0xmyorder"
    assert f2.size == Decimal("3") and f2.fee == Decimal("0")
    ps = exchange_positions_from_public([
        {"token_id": "TOK-YES", "current_size": "11.3333"},
        {"token_id": "TOK-NO", "current_size": "0"},
    ])
    assert len(ps) == 1 and ps[0].qty == Decimal("11.3333")


def test_reconcile_imports_new_fill_without_double_counting_and_skips_history(
        session, clock, settings, runtime, config, market):
    book = _live_book(session)
    st = settings.model_copy(update={"poly_funder_address": FUNDER})
    ledger = CashLedgerService(session, clock)
    ledger.append(book.id, "ADJUSTMENT", Decimal("10"), ref_type="reconcile", ref_id="initial_live_cash")
    # 本地未成交买单 5 股
    o = Order(
        client_order_id="live-ord-1", exchange_order_id="0xorder1", book_id=book.id,
        market_id=market.id, token_id="TOK-YES", outcome="YES", side="BUY", order_type="GTC",
        price="0.50000000", size="5.00000000", filled_size="0.00000000", fee_paid="0.00000000",
        status="OPEN", source="APP", simulated=0, created_at="2026-12-19T11:59:00.000Z",
        updated_at="2026-12-19T11:59:00.000Z",
    )
    session.add(o)
    session.flush()
    state = ExchangeState(
        open_orders=[],
        fills=[
            ExchangeFill(trade_id="hist-old", token_id="TOK-YES", side="BUY", price=Decimal("0.40"),
                         size=Decimal("9"), fee=Decimal("0"), role="TAKER",
                         traded_at="2026-12-18T10:00:00.000Z", exchange_order_id="ex-old"),
            ExchangeFill(trade_id="new-1", token_id="TOK-YES", side="BUY", price=Decimal("0.50"),
                         size=Decimal("2"), fee=Decimal("0"), role="TAKER",
                         traded_at="2026-12-19T12:00:10.000Z", exchange_order_id="0xorder1"),
        ],
        cash_balance=Decimal("9"), positions=[ExchangePosition(token_id="TOK-YES", qty=Decimal("2"))],
    )
    rec = ReconciliationService(session, st, runtime, config, clock)
    report = rec.reconcile_exchange(state, book_id=book.id)
    session.refresh(o)
    assert report["status"] == "OK", report
    assert report["imported_external_trades"] == 1
    assert session.scalar(select(Trade).where(Trade.exchange_trade_id == "hist-old")) is None
    assert session.scalar(select(Trade).where(Trade.exchange_trade_id == "new-1")) is not None
    assert o.status == "PARTIALLY_FILLED" and D(o.filled_size) == Decimal("2")
    assert D(session.get(Position, (book.id, "TOK-YES")).qty) == Decimal("2")
    assert ledger.cash_balance(book.id) == Decimal("9")
    # 带 open order size_matched 再对账一次，不得把 2 股重复算成 4 股
    state2 = ExchangeState(
        open_orders=[ExchangeOpenOrder(
            exchange_order_id="0xorder1", token_id="TOK-YES", side="BUY", price=Decimal("0.50"),
            size=Decimal("5"), filled_size=Decimal("2"), status="LIVE")],
        fills=[state.fills[1]], cash_balance=Decimal("9"),
        positions=[ExchangePosition(token_id="TOK-YES", qty=Decimal("2"))],
    )
    report2 = rec.reconcile_exchange(state2, book_id=book.id)
    session.refresh(o)
    assert report2["status"] == "OK", report2
    assert D(o.filled_size) == Decimal("2")


class FakePublicForApi:
    def __init__(self, positions=None, fail=False):
        self.positions = positions
        self.fail = fail
        self.gamma_markets = []

    def get_book(self, token_id):
        raise AssertionError("unused")

    def list_markets(self, **kwargs):
        return []

    def get_positions(self, user):
        if self.fail:
            raise RuntimeError("data api down")
        return self.positions or []


def _live_settings(tmp_path):
    return Settings(
        UI_ACCESS_TOKEN="test-token", DB_PATH=str(tmp_path / "live_api.db"),
        SCHEDULER_ENABLED=False, ARCHIVE_ENABLED=False,
        ALLOW_LIVE_TRADING=True, A09_ORDER_IDENTITY_VERIFIED=True, LIVE_MANUAL_APPROVAL=True,
        LIVE_AUTOMATED_APPROVAL=False, POLY_FUNDER_ADDRESS=FUNDER,
    )


def _seed_market(app):
    ctx = app.state.ctx
    with ctx.new_session() as s:
        ts = "2026-12-19T12:00:00.000Z"
        m = Market(id="0xm1", event_id="e1", slug="m1", question="Q?", category="politics",
                   neg_risk=0, tick_size="0.01", min_order_size="5",
                   end_date_utc="2027-01-01T00:00:00.000Z", rules_text="r", fee_rate="0.01000000",
                   status="OPEN", is_archived=0, updated_at=ts, created_at=ts)
        s.add(m)
        s.add(MarketToken(token_id="TOK-YES", market_id="0xm1", outcome="YES", outcome_index=0, created_at=ts))
        s.add(MarketToken(token_id="TOK-NO", market_id="0xm1", outcome="NO", outcome_index=1, created_at=ts))
        s.commit()


def test_unlock_live_bootstraps_and_reconciles(tmp_path, clock):
    public = FakePublicForApi([{
        "token_id": "TOK-YES", "condition_id": "0xm1", "current_size": "5",
        "avg_price": "0.40", "current_price": "0.50",
    }])
    adapter = FakeAdapter(cash=Decimal("10.00000"))
    app = create_app(settings=_live_settings(tmp_path), clock=clock, public=public,
                     clob_factory=lambda _s: adapter, run_migrations=False, enable_scheduler=False)
    _seed_market(app)
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.post("/api/mode/unlock-live", json={"scope": "MANUAL", "confirm": True},
                   headers={"X-Access-Token": "test-token"})
        assert r.status_code == 200, r.text
        d = r.json()["data"]
        assert d["trading_mode"] == "LIVE" and d["reconcile"]["status"] == "OK"
        ctx = app.state.ctx
        assert ctx.runtime.mode == "LIVE" and ctx.runtime.recon_status == "OK"
        with ctx.new_session() as s:
            book_id = ctx.runtime.live_book_id
            assert CashLedgerService(s, clock).cash_balance(book_id) == Decimal("10.00000000")
            assert D(s.get(Position, (book_id, "TOK-YES")).qty) == Decimal("5")
        # 已解锁后再跑对账接口也正常
        r2 = c.post("/api/reconcile/run", json={}, headers={"X-Access-Token": "test-token"})
        assert r2.status_code == 200 and r2.json()["data"]["status"] == "OK"


def test_unlock_live_aborts_when_position_fetch_fails(tmp_path, clock):
    public = FakePublicForApi(fail=True)
    adapter = FakeAdapter(cash=Decimal("10"))
    app = create_app(settings=_live_settings(tmp_path), clock=clock, public=public,
                     clob_factory=lambda _s: adapter, run_migrations=False, enable_scheduler=False)
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.post("/api/mode/unlock-live", json={"scope": "MANUAL", "confirm": True},
                   headers={"X-Access-Token": "test-token"})
        assert r.status_code >= 400
        ctx = app.state.ctx
        assert ctx.runtime.mode == "READ_ONLY"
