from datetime import datetime, timezone
from decimal import Decimal

from app.config import Settings
from app.models import Market, Position, RealizedTrade, TradingBook
from app.money import money_str
from app.services.risk import RiskService
from tests.conftest import make_book


def _eval(session, clock, runtime, config, market, token_id="TOK-YES", **over):
    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", SCHEDULER_ENABLED=False)
    svc = RiskService(session, config, runtime, settings, clock)
    from app.models import MarketToken

    token = session.get(MarketToken, token_id)
    d = dict(mode="PAPER", book_id="b1", side="BUY", order_type="GTC",
             price=Decimal("0.50"), size=Decimal("5"), market=market, token=token,
             book=make_book(clock.now(), bids=[("0.49", "100")], asks=[("0.50", "100")]),
             available_cash=Decimal("50"), sellable_qty=Decimal("0"), equity=Decimal("50"),
             confirm=True, reconfirm_deviation=True)
    d.update(over)
    return svc.evaluate(**d)


def _rules(res):
    return {v.rule for v in res.violations}


def test_rk03_market_closed(session, clock, runtime, config, market):
    market.status = "CLOSED"
    res = _eval(session, clock, runtime, config, market)
    assert "RK-03" in _rules(res)


def test_rk04_tick_min_size_and_price(session, clock, runtime, config, market):
    assert "RK-04" in _rules(_eval(session, clock, runtime, config, market, price=Decimal("0.555")))
    assert "RK-04" in _rules(_eval(session, clock, runtime, config, market, size=Decimal("4")))
    assert "RK-04" in _rules(_eval(session, clock, runtime, config, market, price=Decimal("1.2")))
    assert "RK-04" in _rules(_eval(session, clock, runtime, config, market, order_type="BAD"))


def test_rk05_insufficient_cash_and_shares(session, clock, runtime, config, market):
    assert "RK-05" in _rules(_eval(session, clock, runtime, config, market, available_cash=Decimal("1")))
    assert "RK-05" in _rules(_eval(session, clock, runtime, config, market, side="SELL", sellable_qty=Decimal("1")))


def test_rk06_single_order_cap(session, clock, runtime, config, market):
    res = _eval(session, clock, runtime, config, market, price=Decimal("0.50"), size=Decimal("20"))
    assert "RK-06" in _rules(res)


def test_rk07_rk08_rk09_with_seeded_position(session, clock, runtime, config, market):
    ts = "2026-12-19T11:00:00.000Z"
    session.add(TradingBook(id="b1", mode="PAPER", name="b1", initial_capital="50", created_at=ts, is_active=1))
    session.flush()
    session.add(Position(
        book_id="b1", token_id="TOK-NO", market_id=market.id, outcome="NO", qty="20",
        avg_cost="0.50", cost_basis_total="10", market_price="0.50", updated_at=ts, created_at=ts,
    ))
    session.flush()
    res = _eval(session, clock, runtime, config, market, available_cash=Decimal("50"), equity=Decimal("50"))
    # 12.5 <= 50*0.8=40，不触发总敞口；单市场 12.5 > 10 触发 RK-08
    assert "RK-07" not in _rules(res)
    assert "RK-08" in _rules(res)
    # 总敞口：权益压到 10 → 上限 8 < 12.5
    res_eq = _eval(session, clock, runtime, config, market, available_cash=Decimal("50"), equity=Decimal("10"))
    assert "RK-07" in _rules(res_eq)
    # 单市场上限 10：已有 10 + 新 2.5 > 10
    res2 = _eval(session, clock, runtime, config, market, available_cash=Decimal("50"), equity=Decimal("100"))
    assert "RK-08" in _rules(res2)
    # 簇上限 15：调高单市场上限后，事件簇 10+2.5 不触发；再加仓到 6 就触发
    config.set("max_market_exposure_usd", "100", "test")
    res3 = _eval(session, clock, runtime, config, market, price=Decimal("0.50"), size=Decimal("12"),
                 available_cash=Decimal("50"), equity=Decimal("100"))
    assert "RK-09" in _rules(res3)  # 10 + 6 = 16 > 15


def test_rk10_daily_loss_blocks_buy_allows_sell(session, clock, runtime, config, market):
    ts = "2026-12-19T11:30:00.000Z"
    session.add(TradingBook(id="b1", mode="PAPER", name="b1", initial_capital="50", created_at=ts, is_active=1))
    session.flush()
    from app.models import PositionLot, Trade

    session.add(Trade(
        id="seed-tr", book_id="b1", market_id=market.id, token_id="TOK-YES", outcome="YES",
        side="BUY", price="0.55", size="10", fee="0", fee_asset="USDC", liquidity_role="MAKER",
        source="APP", simulated=1, traded_at=ts, created_at=ts,
    ))
    session.flush()
    session.add(PositionLot(
        id="lot-x", book_id="b1", token_id="TOK-YES", open_trade_id="seed-tr",
        qty_opened="10", qty_remaining="10", unit_cost="0.55", opened_at=ts, created_at=ts,
    ))
    session.flush()
    session.add(RealizedTrade(
        book_id="b1", token_id="TOK-YES", open_lot_id="lot-x", qty="1", proceeds="0",
        cost_basis="5.5", close_fee="0", realized_pnl="-5.5", close_type="SELL",
        closed_at=ts, created_at=ts,
    ))
    session.flush()
    res_buy = _eval(session, clock, runtime, config, market)
    assert "RK-10" in _rules(res_buy)
    res_sell = _eval(session, clock, runtime, config, market, side="SELL",
                     price=Decimal("0.49"), size=Decimal("5"), sellable_qty=Decimal("10"))
    assert "RK-10" not in _rules(res_sell)


def test_rk11_rk12_and_rk01_rk02(session, clock, runtime, config, market):
    runtime.consecutive_failures = 3
    assert "RK-11" in _rules(_eval(session, clock, runtime, config, market))
    runtime.consecutive_failures = 0
    # RK-12：mid=0.495，限价 0.44 偏离 11.1% > 10% 触发；0.47 偏离 5.1% 不触发
    book = make_book(clock.now(), bids=[("0.49", "100")], asks=[("0.50", "100")])
    res = _eval(session, clock, runtime, config, market, price=Decimal("0.44"),
                reconfirm_deviation=False, book=book)
    assert "RK-12" in _rules(res)
    res_ok = _eval(session, clock, runtime, config, market, price=Decimal("0.47"),
                   reconfirm_deviation=False, book=book)
    assert "RK-12" not in _rules(res_ok)
    # RK-02 总开关
    runtime.kill_switch_engaged = True
    assert "RK-02" in _rules(_eval(session, clock, runtime, config, market))
    runtime.kill_switch_engaged = False
    # RK-01 LIVE 未解锁/未开总闸
    res_live = _eval(session, clock, runtime, config, market, mode="LIVE")
    assert {"RK-01", "RK-02"} <= _rules(res_live)


def test_checklist_blocking_config_changes_behavior(session, clock, settings, runtime, config, fake_public, market, paper_book):
    from app.services.market import MarketService
    from app.services.orders import OrderService
    from app.errors import RiskRejected

    runtime.mode = "PAPER"
    runtime.paper_book_id = paper_book.id
    fake_public.books["TOK-YES"] = make_book(clock.now(), asks=[("0.92", "100")], bids=[("0.91", "100")])
    svc = OrderService(session, settings, runtime, config, MarketService(session, fake_public, clock), clock)
    # 默认只提示：0.92 > avoid 0.90 但可通过（注意单笔上限 5：4 股<5 不行，用 5 股 = 4.6）
    o = svc.submit(book_id=paper_book.id, market_id=market.id, token_id="TOK-YES", side="BUY",
                   price="0.92", size="5", confirm=True, client_order_id="hint-only")
    assert o.status in ("FILLED", "OPEN", "PARTIALLY_FILLED")
    # 切换为拦截后相同订单被拒
    config.set("checklist_blocking", True, "test")
    import pytest

    with pytest.raises(RiskRejected) as ei:
        svc.submit(book_id=paper_book.id, market_id=market.id, token_id="TOK-YES", side="BUY",
                   price="0.92", size="5", confirm=True, client_order_id="blocked-now")
    assert "CHECKLIST" in ei.value.details["rules"]
