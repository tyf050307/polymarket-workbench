import json
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.errors import (
    Conflict, InsufficientFundsForMinSize, InvalidOrder, ReadOnlyModeError, RiskRejected,
)
from app.models import Order, OrderEvent, OrderbookSnapshot, Position, Trade
from app.money import D
from app.services.cash_ledger import CashLedgerService
from app.services.market import MarketService
from app.services.orders import OrderService
from tests.conftest import make_book


def make_svc(session, clock, settings, runtime, config, fake_public, market, paper_book):
    runtime.mode = "PAPER"
    runtime.paper_book_id = paper_book.id
    config.set("max_single_order_usd", "100", "test")
    ms = MarketService(session, fake_public, clock)
    return OrderService(session, settings, runtime, config, ms, clock)


def preview_kw(market, paper_book, **over):
    d = dict(book_id=paper_book.id, market_id=market.id, token_id="TOK-YES", side="BUY",
             price="0.55", size="10", order_type="GTC")
    d.update(over)
    return d


def test_preview_fee_and_vwap(session, clock, settings, runtime, config, fake_public, market, paper_book):
    fake_public.books["TOK-YES"] = make_book(clock.now(), asks=[("0.55", "100")], bids=[("0.54", "100")])
    svc = make_svc(session, clock, settings, runtime, config, fake_public, market, paper_book)
    p = svc.preview(**preview_kw(market, paper_book))
    assert p["p_exec"] == "0.55000000"
    assert p["fee_per_share"] == "0.00247500"
    assert p["fee_estimated"] == "0.02475000"
    assert p["max_buy_shares"] == "90.50000000"  # floor(50 / (0.55+0.002475)) 向下对齐 2 位
    assert p["risk_passed"] is True


def test_preview_checklists_and_min_size_funds(session, clock, settings, runtime, config, fake_public, market, paper_book):
    fake_public.books["TOK-YES"] = make_book(clock.now(), asks=[("0.92", "100")], bids=[("0.91", "100")])
    svc = make_svc(session, clock, settings, runtime, config, fake_public, market, paper_book)
    p = svc.preview(**preview_kw(market, paper_book, price="0.92", size="5"))
    codes = {h["code"] for h in p["checklist_hints"]}
    assert "PRICE_ABOVE_PREFERRED_RANGE" in codes
    assert "AVOID_NEW_POSITION_ABOVE" in codes
    assert p["blocked_by_checklist"] is False  # 默认只提示

    # 资金不足最小下单量：1 USDC 账本买 5 股 @0.5
    small = CashLedgerService(session, clock).create_paper_book("small", Decimal("1.00"))
    session.flush()
    p2 = svc.preview(**preview_kw(market, small, price="0.50", size="5"))
    assert p2["insufficient_funds_for_min_size"] is True
    assert "INSUFFICIENT_FUNDS_FOR_MIN_SIZE" in {v["code"] for v in p2["risk_violations"]}
    with pytest.raises(InsufficientFundsForMinSize):
        svc.submit(**preview_kw(market, small, price="0.50", size="5"), confirm=True, client_order_id="minfail")


def test_submit_immediate_taker_fill_and_idempotency(session, clock, settings, runtime, config, fake_public, market, paper_book):
    fake_public.books["TOK-YES"] = make_book(clock.now(), asks=[("0.55", "100")], bids=[("0.54", "100")])
    svc = make_svc(session, clock, settings, runtime, config, fake_public, market, paper_book)
    o = svc.submit(**preview_kw(market, paper_book), confirm=True, client_order_id="idem-1")
    assert o.status == "FILLED"
    assert D(o.filled_size) == Decimal("10")
    assert D(o.avg_fill_price) == Decimal("0.55")
    assert D(o.fee_paid) == Decimal("0.02475000")
    trades = list(session.scalars(select(Trade).where(Trade.order_id == o.id)).all())
    assert len(trades) == 1 and trades[0].liquidity_role == "TAKER"
    pos = session.get(Position, (paper_book.id, "TOK-YES"))
    assert D(pos.qty) == Decimal("10")
    assert D(pos.avg_cost) == Decimal("0.55247500")
    ledger = CashLedgerService(session, clock)
    assert ledger.cash_balance(paper_book.id) == Decimal("44.47525000")
    events = list(session.scalars(select(OrderEvent).where(OrderEvent.order_id == o.id).order_by(OrderEvent.created_at)).all())
    assert [e.to_status for e in events] == ["SUBMITTING", "FILLED"]

    # 幂等：相同 client_order_id 不产生第二笔
    o2 = svc.submit(**preview_kw(market, paper_book), confirm=True, client_order_id="idem-1")
    assert o2.id == o.id
    assert session.scalar(select(Order).where(Order.client_order_id == "idem-1")) is not None
    assert len(session.scalars(select(Order).where(Order.client_order_id == "idem-1")).all()) == 1


def test_fok_and_fak_rules(session, clock, settings, runtime, config, fake_public, market, paper_book):
    fake_public.books["TOK-YES"] = make_book(clock.now(), asks=[("0.55", "3")], bids=[("0.54", "100")])
    svc = make_svc(session, clock, settings, runtime, config, fake_public, market, paper_book)
    o_fok = svc.submit(**preview_kw(market, paper_book, order_type="FOK"), confirm=True, client_order_id="fok-1")
    assert o_fok.status == "EXPIRED"
    assert D(o_fok.filled_size) == 0
    assert list(session.scalars(select(Trade).where(Trade.order_id == o_fok.id)).all()) == []

    o_fak = svc.submit(**preview_kw(market, paper_book, order_type="FAK"), confirm=True, client_order_id="fak-1")
    assert o_fak.status == "CANCELED"
    assert D(o_fak.filled_size) == Decimal("3")
    assert len(list(session.scalars(select(Trade).where(Trade.order_id == o_fak.id)).all())) == 1


def test_resting_limit_taker_partial_then_passive_maker(session, clock, settings, runtime, config, fake_public, market, paper_book):
    # 限价 0.51 不穿越 0.52 → 挂单；随后盘口跌破才按 maker 成交（0 费）
    fake_public.books["TOK-YES"] = make_book(clock.now(), asks=[("0.52", "100")], bids=[("0.51", "100")])
    svc = make_svc(session, clock, settings, runtime, config, fake_public, market, paper_book)
    o = svc.submit(**preview_kw(market, paper_book, price="0.51", size="10"), confirm=True, client_order_id="rest-1")
    assert o.status == "OPEN"
    assert D(o.filled_size) == 0

    # 仅触及（best_ask == 0.51）不成交
    clock.advance(5)
    snap_ts = "2026-12-19T12:00:05.000Z"
    session.add(OrderbookSnapshot(
        token_id="TOK-YES", ts=snap_ts, bids_json=json.dumps([{"price": "0.50", "size": "100"}]),
        asks_json=json.dumps([{"price": "0.51", "size": "100"}]), created_at=snap_ts,
    ))
    session.flush()
    svc.process_resting()
    session.refresh(o)
    assert o.status == "OPEN"

    # 严格穿价（best_ask 0.50 < 0.51）→ 成交，maker 0 费
    clock.advance(5)
    snap_ts2 = "2026-12-19T12:00:10.000Z"
    session.add(OrderbookSnapshot(
        token_id="TOK-YES", ts=snap_ts2, bids_json=json.dumps([{"price": "0.49", "size": "100"}]),
        asks_json=json.dumps([{"price": "0.50", "size": "4"}]), created_at=snap_ts2,
    ))
    session.flush()
    svc.process_resting()
    session.refresh(o)
    assert o.status == "PARTIALLY_FILLED"
    assert D(o.filled_size) == Decimal("4")
    assert D(o.fee_paid) == Decimal("0")
    t = session.scalar(select(Trade).where(Trade.order_id == o.id))
    assert t.liquidity_role == "MAKER" and D(t.fee) == 0


def test_stale_book_no_fill_and_gtd_expiry(session, clock, settings, runtime, config, fake_public, market, paper_book):
    old_ts = clock.now().timestamp() - 3600
    fake_public.books["TOK-YES"] = make_book(ts_ms=int(old_ts * 1000), asks=[("0.50", "100")], bids=[("0.49", "100")])
    svc = make_svc(session, clock, settings, runtime, config, fake_public, market, paper_book)
    o = svc.submit(**preview_kw(market, paper_book, price="0.51", size="5"), confirm=True, client_order_id="stale-1")
    # 盘口过期 → 不成交，保持挂单
    assert o.status == "OPEN"
    assert D(o.filled_size) == 0

    clock.advance(30)
    exp = (clock.now() + __import__("datetime").timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    gtd = svc.submit(**preview_kw(market, paper_book, price="0.45", size="5", order_type="GTD"),
                     confirm=True, client_order_id="gtd-1", expiration_utc=exp)
    assert gtd.status == "OPEN"
    clock.advance(15)
    svc.process_resting()
    session.refresh(gtd)
    assert gtd.status == "EXPIRED"


def test_cancel_and_invalid_inputs(session, clock, settings, runtime, config, fake_public, market, paper_book):
    fake_public.books["TOK-YES"] = make_book(clock.now(), asks=[("0.52", "100")], bids=[("0.51", "100")])
    svc = make_svc(session, clock, settings, runtime, config, fake_public, market, paper_book)
    o = svc.submit(**preview_kw(market, paper_book, price="0.50", size="5"), confirm=True, client_order_id="cancel-1")
    assert o.status == "OPEN"
    c = svc.cancel(o.id)
    assert c.status == "CANCELED"
    with pytest.raises(Conflict):
        svc.cancel(o.id)

    with pytest.raises(RiskRejected):  # 小于最小股数 5
        svc.submit(**preview_kw(market, paper_book, size="4"), confirm=True, client_order_id="toosmall")
    with pytest.raises(RiskRejected):  # tick 未对齐 0.01
        svc.submit(**preview_kw(market, paper_book, price="0.555", size="5"), confirm=True, client_order_id="badtick")
    config.set("max_single_order_usd", "5", "test")
    with pytest.raises(RiskRejected):  # 单笔上限 5 USD：10 股 @0.55 = 5.5
        svc.submit(**preview_kw(market, paper_book, price="0.55", size="10"), confirm=True, client_order_id="toobig")
    config.set("max_single_order_usd", "100", "test")

    runtime.mode = "READ_ONLY"
    with pytest.raises(ReadOnlyModeError):
        svc.submit(**preview_kw(market, paper_book, price="0.50", size="5"), confirm=True, client_order_id="ro-1")


def test_market_order_sweeps_book_by_shares_without_limit_price(session, clock, settings, runtime, config, fake_public, market, paper_book):
    fake_public.books["TOK-YES"] = make_book(
        clock.now(), asks=[("0.50", "3"), ("0.52", "5"), ("0.90", "100")], bids=[("0.48", "100")])
    svc = make_svc(session, clock, settings, runtime, config, fake_public, market, paper_book)
    # 8 股需要吃 0.50×3 + 0.52×5，保护上限=0.52；不需要用户填限价
    p = svc.preview(**preview_kw(market, paper_book, price="", size="8", order_type="GTC", market_order=True))
    assert p["market_order"] is True and p["order_type"] == "FAK"
    assert p["price"] == "0.52000000"
    assert p["immediate_estimate"]["fillable_qty"] == "8.00000000"
    assert p["immediate_estimate"]["average_price"] == "0.51250000"
    o = svc.submit(**preview_kw(market, paper_book, price="", size="8", order_type="GTC", market_order=True),
                   confirm=True, client_order_id="mkt-1")
    session.refresh(o)
    assert o.status == "FILLED" and o.order_type == "FAK"
    assert Decimal(o.filled_size) == Decimal("8")
    assert Decimal(o.avg_fill_price) == Decimal("0.5125")
    assert json.loads(o.raw_json or "{}").get("market_order") is True
    assert o.price == "0.52000000"  # 保护上限，不是成交价


def test_market_order_rejects_insufficient_depth_or_stale_book(session, clock, settings, runtime, config, fake_public, market, paper_book):
    fake_public.books["TOK-YES"] = make_book(clock.now(), asks=[("0.50", "3")], bids=[("0.48", "100")])
    svc = make_svc(session, clock, settings, runtime, config, fake_public, market, paper_book)
    with pytest.raises(InvalidOrder):
        svc.preview(**preview_kw(market, paper_book, price="", size="8", market_order=True))
    # 旧盘口：拒绝市价单
    from datetime import datetime, timezone
    fake_public.books["TOK-YES"] = make_book(datetime(2026, 12, 19, 11, 0, 0, tzinfo=timezone.utc),
                                             asks=[("0.50", "100")], bids=[("0.48", "100")])
    with pytest.raises(InvalidOrder):
        svc.preview(**preview_kw(market, paper_book, price="", size="5", market_order=True))


def test_book_ts_slightly_ahead_of_local_clock_is_still_fresh(
        session, clock, settings, runtime, config, fake_public, market, paper_book):
    """CLOB 时间戳比本机时钟快 ~1 秒时不能误判过期：预览应能给出成交预估与参考股数。"""
    from datetime import timedelta

    fake_public.books["TOK-YES"] = make_book(clock.now() + timedelta(seconds=1),
                                             asks=[("0.55", "100")], bids=[("0.54", "100")])
    svc = make_svc(session, clock, settings, runtime, config, fake_public, market, paper_book)
    p = svc.preview(**preview_kw(market, paper_book, price="0.55", size="5"))
    assert p["immediate_estimate"] is not None
    assert p["immediate_estimate"]["fillable_qty"] == "5.00000000"
    assert p["size_reference"] is not None


def test_size_reference_not_emptied_by_price_sanity_band(
        session, clock, settings, runtime, config, fake_public, market, paper_book):
    """限价偏离 mid 超过防呆带时，预览仍应给出参考股数（与主预览一致，RK-12 交给提交时 reconfirm）。"""
    config.set("preview_buy_reference_pct", "0.10", "test")
    fake_public.books["TOK-YES"] = make_book(clock.now(), asks=[("0.55", "100")], bids=[("0.10", "100")])
    svc = make_svc(session, clock, settings, runtime, config, fake_public, market, paper_book)
    p = svc.preview(**preview_kw(market, paper_book, price="0.55", size="5"))
    assert p["size_reference"] is not None
    assert p["size_reference"]["options"]
