from decimal import Decimal

import pytest
from sqlalchemy import select

from app.config import Settings
from app.errors import Conflict
from app.models import Alert, Order, Position, RiskEvent, Trade, TradingBook
from app.money import D, money_str
from app.services.cash_ledger import CashLedgerService
from app.services.config_service import ConfigService
from app.services.orders import OrderService
from app.services.positions import PositionService
from app.services.reconciliation import (
    ExchangeFill, ExchangeOpenOrder, ExchangePosition, ExchangeState, ReconciliationService,
)
from app.services.risk import RiskService
from tests.conftest import make_book


@pytest.fixture
def live_setup(session, clock, settings, runtime, market):
    # 账本创建早于测试成交时间（账本初始化前的历史成交会被对账跳过）
    book = TradingBook(
        mode="LIVE", name="真实", initial_capital=None, base_currency="USDC",
        created_at="2026-12-19T11:00:00.000Z", is_active=1,
    )
    session.add(book)
    session.flush()
    runtime.mode = "LIVE"
    runtime.live_book_id = book.id
    runtime.live_scope = "MANUAL"
    cfg = ConfigService(session, clock)
    cfg.ensure_defaults()
    return book, cfg


def _local_order(session, book_id, market, coid="c1", ex="ex-1", status="OPEN", size="5", price="0.50"):
    o = Order(
        client_order_id=coid, exchange_order_id=ex, book_id=book_id, market_id=market.id,
        token_id="TOK-YES", outcome="YES", side="BUY", order_type="GTC", price=price, size=size,
        filled_size="0.00000000", fee_paid="0.00000000", status=status, source="APP",
        simulated=0, created_at="2026-12-19T11:59:00.000Z", updated_at="2026-12-19T11:59:00.000Z",
    )
    session.add(o)
    session.flush()
    return o


def test_external_order_imported_and_sellable_reduced(session, clock, settings, runtime, market, live_setup):
    book, cfg = live_setup
    # 先构造持仓 10 股（通过一笔外部成交或直接 Position + FIFO）
    from app.services.positions import PositionService
    from app.models import Trade

    ts = "2026-12-19T11:00:00.000Z"
    t = Trade(id="seed-buy", book_id=book.id, market_id=market.id, token_id="TOK-YES", outcome="YES",
              side="BUY", price="0.40", size="10", fee="0", fee_asset="USDC", liquidity_role="MAKER",
              source="WEB_EXTERNAL", simulated=0, traded_at=ts, created_at=ts)
    session.add(t)
    session.flush()
    PositionService(session, clock).apply_fill(t)
    # 初始现金对账：账本未扣钱 → 设置 cash_balance=None 跳过现金对账
    state = ExchangeState(
        open_orders=[ExchangeOpenOrder(exchange_order_id="ex-2", token_id="TOK-YES", side="SELL",
                                       price=Decimal("0.60"), size=Decimal("3"), filled_size=Decimal("0"))],
        fills=[], cash_balance=None, positions=[ExchangePosition(token_id="TOK-YES", qty=Decimal("10"))],
    )
    rec = ReconciliationService(session, settings, runtime, cfg, clock)
    report = rec.reconcile_exchange(state, book_id=book.id)
    assert report["status"] == "OK"
    assert report["imported_external_orders"] == 1
    ext = session.scalar(select(Order).where(Order.exchange_order_id == "ex-2"))
    assert ext.source == "WEB_EXTERNAL" and ext.status == "OPEN"
    # 可卖量 = 持仓 10 − 外部未成交卖单 3 = 7
    svc = PositionService(session, clock)
    assert svc.sellable_qty(book.id, "TOK-YES") == Decimal("7")


def test_partial_fill_reconciliation_and_cash_mismatch_freeze(session, clock, settings, runtime, market, live_setup):
    book, cfg = live_setup
    o = _local_order(session, book.id, market)
    state = ExchangeState(
        open_orders=[ExchangeOpenOrder(exchange_order_id="ex-1", token_id="TOK-YES", side="BUY",
                                       price=Decimal("0.50"), size=Decimal("5"), filled_size=Decimal("2"),
                                       status="LIVE")],
        fills=[], cash_balance=Decimal("999"), positions=[],
    )
    rec = ReconciliationService(session, settings, runtime, cfg, clock)
    report = rec.reconcile_exchange(state, book_id=book.id)
    session.refresh(o)
    assert o.status == "PARTIALLY_FILLED"
    assert D(o.filled_size) == Decimal("2")
    assert report["status"] == "MISMATCH"
    assert any(m["type"] == "CASH_MISMATCH" for m in report["mismatches"])
    assert runtime.recon_status == "MISMATCH"
    ev = session.scalar(select(RiskEvent).where(RiskEvent.event_type == "RECON_MISMATCH"))
    assert ev is not None and ev.severity == "CRITICAL"
    alert = session.scalar(select(Alert).where(Alert.alert_type == "RECON_MISMATCH"))
    assert alert is not None and alert.level == "CRITICAL"
    # MISMATCH 冻结新 LIVE 订单（RK-02）
    from app.models import MarketToken

    risk = RiskService(session, cfg, runtime, settings, clock)
    res = risk.evaluate(
        mode="LIVE", book_id=book.id, side="BUY", order_type="GTC", price=Decimal("0.50"),
        size=Decimal("5"), market=market, token=session.get(MarketToken, "TOK-YES"),
        book=make_book(clock.now()), available_cash=Decimal("100"), sellable_qty=Decimal("0"),
        equity=Decimal("100"), confirm=True, reconfirm_deviation=True, live_unlocked=True,
    )
    codes = {v.code for v in res.violations}
    assert "RECON_MISMATCH" in codes


def test_external_fill_import_and_unknown_order_resolved(session, clock, settings, runtime, market, live_setup):
    book, cfg = live_setup
    o = _local_order(session, book.id, market, coid="c-unknown", ex="ex-u", status="UNKNOWN", size="5")
    state = ExchangeState(
        open_orders=[],
        fills=[ExchangeFill(trade_id="tf-1", token_id="TOK-YES", side="BUY", price=Decimal("0.50"),
                            size=Decimal("5"), fee=Decimal("0.01"), role="TAKER",
                            traded_at="2026-12-19T11:59:30.000Z", exchange_order_id="ex-u")],
        cash_balance=None, positions=[ExchangePosition(token_id="TOK-YES", qty=Decimal("5"))],
    )
    rec = ReconciliationService(session, settings, runtime, cfg, clock)
    report = rec.reconcile_exchange(state, book_id=book.id)
    session.refresh(o)
    assert o.status == "FILLED"
    assert D(o.filled_size) == Decimal("5")
    assert report["imported_external_trades"] == 1
    trades = list(session.scalars(select(Trade).where(Trade.exchange_trade_id == "tf-1")).all())
    assert len(trades) == 1 and trades[0].source == "WEB_EXTERNAL"
    pos = session.get(Position, (book.id, "TOK-YES"))
    assert D(pos.qty) == Decimal("5")
    assert report["status"] == "OK"


def test_unknown_order_missing_reports_mismatch_and_confirm_clear(session, clock, settings, runtime, market, live_setup):
    book, cfg = live_setup
    o = _local_order(session, book.id, market, coid="c-unk2", ex="ex-missing", status="UNKNOWN")
    state = ExchangeState(open_orders=[], fills=[], cash_balance=None, positions=[])
    rec = ReconciliationService(session, settings, runtime, cfg, clock)
    report = rec.reconcile_exchange(state, book_id=book.id)
    assert report["status"] == "MISMATCH"
    assert any(m["type"] == "CONFIRM_MISSING_ORDER" for m in report["mismatches"])
    out = rec.confirm_clear_mismatch("ui")
    assert out["status"] == "OK" and runtime.recon_status == "OK"


def test_unknown_resolved_by_local_hash_without_resend(session, clock, settings, runtime, market, live_setup):
    book, cfg = live_setup
    o1 = _local_order(session, book.id, market, coid="unk-live", ex=None, status="UNKNOWN")
    o1.local_order_hash = "0xabc1"
    o2 = _local_order(session, book.id, market, coid="unk-cancel", ex=None, status="UNKNOWN")
    o2.local_order_hash = "0xabc2"
    o3 = _local_order(session, book.id, market, coid="unk-missing", ex=None, status="UNKNOWN")
    o3.local_order_hash = "0xabc3"
    session.flush()

    class FakeAdapter:
        calls = []

        def get_order(self, key):
            self.calls.append(key)
            if key == "0xabc1":
                return {"id": key, "status": "LIVE"}
            if key == "0xabc2":
                return {"id": key, "status": "CANCELED"}
            raise RuntimeError("not found")

    adapter = FakeAdapter()
    rec = ReconciliationService(session, settings, runtime, cfg, clock)
    res = rec.resolve_unknown_via_hash(adapter, book_id=book.id)
    assert sorted(adapter.calls) == ["0xabc1", "0xabc2", "0xabc3"]
    assert o1.status == "OPEN" and o1.exchange_order_id == "0xabc1"
    assert o2.status == "CANCELED" and o2.exchange_order_id == "0xabc2"
    assert o3.status == "UNKNOWN"  # 查询失败保持 UNKNOWN，不重发
    assert any(r["result"] == "query_failed" for r in res)


def test_external_order_cannot_be_canceled(session, clock, settings, runtime, market, paper_book, fake_public):
    runtime.mode = "PAPER"
    runtime.paper_book_id = paper_book.id
    o = Order(
        client_order_id="web-ext", book_id=paper_book.id, market_id=market.id, token_id="TOK-YES",
        outcome="YES", side="BUY", order_type="GTC", price="0.50000000", size="5.00000000",
        filled_size="0", fee_paid="0", status="OPEN", source="WEB_EXTERNAL", simulated=1,
        created_at="2026-12-19T12:00:00.000Z", updated_at="2026-12-19T12:00:00.000Z",
    )
    session.add(o)
    session.flush()
    from app.services.market import MarketService

    svc = OrderService(session, settings, runtime, config=ConfigService(session, clock),
                       markets=MarketService(session, fake_public, clock), clock=clock)
    with pytest.raises(Conflict):
        svc.cancel(o.id)


def test_position_dust_within_tolerance_is_not_mismatch(session, clock, settings, runtime, market, live_setup):
    book, cfg = live_setup
    from app.models import Trade
    from app.services.positions import PositionService

    ts = "2026-12-19T11:00:00.000Z"
    t = Trade(id="seed-dust", book_id=book.id, market_id=market.id, token_id="TOK-YES", outcome="YES",
              side="BUY", price="0.40", size="10", fee="0", fee_asset="USDC", liquidity_role="MAKER",
              source="WEB_EXTERNAL", simulated=0, traded_at=ts, created_at=ts)
    session.add(t)
    session.flush()
    PositionService(session, clock).apply_fill(t)
    rec = ReconciliationService(session, settings, runtime, cfg, clock)
    # 相差 0.003 股（卖出后的零股尾差）不算不一致
    ok = rec.reconcile_exchange(ExchangeState(
        open_orders=[], fills=[], cash_balance=None,
        positions=[ExchangePosition(token_id="TOK-YES", qty=Decimal("9.997"))]), book_id=book.id)
    assert ok["status"] == "OK", ok["mismatches"]
    # 相差 0.05 股仍然算不一致
    bad = rec.reconcile_exchange(ExchangeState(
        open_orders=[], fills=[], cash_balance=None,
        positions=[ExchangePosition(token_id="TOK-YES", qty=Decimal("9.95"))]), book_id=book.id)
    assert bad["status"] == "MISMATCH"
    assert any(m["type"] == "POSITION_MISMATCH" for m in bad["mismatches"])


def test_trade_fee_falls_back_to_market_fee_rate_when_bps_missing(session, clock, settings, runtime, market, live_setup):
    from app.adapters.polymarket_public import parse_json_list_field  # noqa: F401
    book, cfg = live_setup
    # 交易所 CLOB /trades 实际返回 fee_rate_bps: '0'，真实费用要用市场费率 0.05 估算
    from app.models import MarketToken
    market.fee_rate = "0.05000000"
    session.flush()
    tok = session.get(MarketToken, "TOK-YES")

    class FakeAdapter:
        def get_open_orders(self): return []
        def get_trades(self):
            return [{"id": "t-fee", "asset_id": tok.token_id, "side": "SELL", "price": "0.12",
                     "size": "2.7", "status": "CONFIRMED", "trader_side": "TAKER",
                     "fee_rate_bps": "0", "match_time": "1797698235"}]
        def get_balance_allowance_collateral(self): return {"balance": "10000000"}

    rec = ReconciliationService(session, settings, runtime, cfg, clock)
    state = rec.build_state_from_adapter(FakeAdapter(), book.id, positions=[])
    assert len(state.fills) == 1
    assert D(state.fills[0].fee) == Decimal("0.01425600")  # 2.7 × 5% × 0.12 × 0.88


def test_unknown_order_with_explicit_exchange_400_rejection_resolves_to_rejected(
        session, clock, settings, runtime, market, live_setup):
    from app.services.reconciliation import exchange_rejected_error

    book, cfg = live_setup
    o = _local_order(session, book.id, market, coid="c-rejected", ex=None, status="UNKNOWN")
    o.last_error = ("PolyApiException: PolyApiException[status_code=400, error_message="
                    "{'error': 'invalid POLY_1271 signature: signature does not match order hash'}]")
    session.flush()
    state = ExchangeState(open_orders=[], fills=[], cash_balance=None, positions=[])
    rec = ReconciliationService(session, settings, runtime, cfg, clock)
    report = rec.reconcile_exchange(state, book_id=book.id)
    session.refresh(o)
    assert o.status == "REJECTED" and o.exchange_order_id is None
    assert report["status"] == "OK" and report["reconciled_orders"] == 1
    assert exchange_rejected_error(o.last_error) is True
    assert exchange_rejected_error("PolyApiException: status_code=408 timeout") is False
    assert exchange_rejected_error("PolyApiException: status_code=429 rate") is False
    assert exchange_rejected_error("PolyApiException: status_code=500 server") is False
    assert exchange_rejected_error(None) is False
