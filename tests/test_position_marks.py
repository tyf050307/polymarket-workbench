"""持仓标记价刷新与总权益口径（03 §3.9、05 §4.1、06 §2.4）。

规格：`total_equity = cash_balance + Σ(持仓股数 × 标记价格)`；标记价优先盘口 mid，
LIVE 以对账后的交易所权益为准；无可用价格时该持仓按成本计。
"""
from __future__ import annotations

from decimal import Decimal

from app.models import Position, Trade, TradingBook
from app.money import D
from app.services.cash_ledger import CashLedgerService
from app.services.config_service import ConfigService
from app.services.positions import PositionService
from app.services.reconciliation import (
    ExchangePosition, ExchangeState, ReconciliationService, exchange_positions_from_public,
)


def _live_book(session) -> TradingBook:
    book = TradingBook(mode="LIVE", name="真实", initial_capital=None, base_currency="USDC",
                       created_at="2026-12-19T11:00:00.000Z", is_active=1)
    session.add(book)
    session.flush()
    return book


def _seed_buy(session, clock, book, market, *, token_id="TOK-YES", price="0.40", size="10"):
    ts = "2026-12-19T11:00:00.000Z"
    t = Trade(book_id=book.id, market_id=market.id, token_id=token_id, outcome="YES",
              side="BUY", price=price, size=size, fee="0", fee_asset="USDC",
              liquidity_role="MAKER", source="WEB_EXTERNAL", simulated=0,
              traded_at=ts, created_at=ts)
    session.add(t)
    session.flush()
    PositionService(session, clock).apply_fill(t)
    return t


def _reconcile(session, clock, settings, runtime, cfg, book, positions):
    rec = ReconciliationService(session, settings, runtime, cfg, clock)
    return rec.reconcile_exchange(
        ExchangeState(open_orders=[], fills=[], cash_balance=None, positions=positions),
        book_id=book.id,
    )


# ---------- ExchangePosition 解析标记价 ----------

def test_exchange_positions_carry_current_price():
    out = exchange_positions_from_public([
        {"token_id": "T1", "current_size": "10", "current_price": "0.62"},
        {"token_id": "T2", "current_size": "5"},
        {"token_id": "T3", "current_size": "5", "current_price": None},
        {"token_id": "T4", "current_size": "0", "current_price": "0.5"},
    ])
    by_token = {p.token_id: p for p in out}
    assert set(by_token) == {"T1", "T2", "T3"}  # qty<=0 不导入
    assert by_token["T1"].current_price == Decimal("0.62")
    assert by_token["T2"].current_price is None
    assert by_token["T3"].current_price is None


def test_exchange_positions_reject_out_of_range_price():
    out = exchange_positions_from_public([
        {"token_id": "T1", "current_size": "10", "current_price": "1.5"},
        {"token_id": "T2", "current_size": "10", "current_price": "-0.1"},
        {"token_id": "T3", "current_size": "10", "current_price": "0"},
    ])
    by_token = {p.token_id: p for p in out}
    assert by_token["T1"].current_price is None
    assert by_token["T2"].current_price is None
    assert by_token["T3"].current_price is None


# ---------- 对账刷新标记价 ----------

def test_reconcile_refreshes_position_mark_and_unrealized_pnl(
        session, clock, settings, runtime, market, config):
    book = _live_book(session)
    runtime.mode = "LIVE"
    runtime.live_book_id = book.id
    _seed_buy(session, clock, book, market, price="0.40", size="10")

    pos = session.get(Position, (book.id, "TOK-YES"))
    assert pos.market_price is None and pos.unrealized_pnl is None

    report = _reconcile(session, clock, settings, runtime, config, book,
                        [ExchangePosition(token_id="TOK-YES", qty=Decimal("10"),
                                          current_price=Decimal("0.62"))])
    session.refresh(pos)
    assert report["status"] == "OK"
    assert D(pos.market_price) == Decimal("0.62")
    # 10 股 × (0.62 − 0.40) = 2.20
    assert D(pos.unrealized_pnl) == Decimal("2.20000000")


def test_reconcile_updates_stale_mark_to_new_price(
        session, clock, settings, runtime, market, config):
    """标记价必须是本次对账的交易所价，而不是历史遗留值。"""
    book = _live_book(session)
    runtime.mode = "LIVE"
    runtime.live_book_id = book.id
    _seed_buy(session, clock, book, market, price="0.40", size="10")
    pos = session.get(Position, (book.id, "TOK-YES"))
    pos.market_price = "0.99"
    pos.unrealized_pnl = "5.9"
    session.flush()

    _reconcile(session, clock, settings, runtime, config, book,
               [ExchangePosition(token_id="TOK-YES", qty=Decimal("10"),
                                 current_price=Decimal("0.25"))])
    session.refresh(pos)
    assert D(pos.market_price) == Decimal("0.25")
    assert D(pos.unrealized_pnl) == Decimal("-1.50000000")


def test_reconcile_recomputes_unrealized_pnl_after_partial_sell(
        session, clock, settings, runtime, market, config):
    """部分卖出后，浮盈必须按剩余股数重算，不能留着整仓旧值。"""
    book = _live_book(session)
    runtime.mode = "LIVE"
    runtime.live_book_id = book.id
    _seed_buy(session, clock, book, market, price="0.40", size="10")
    # 旧同步遗留：按 10 股算出的整仓浮盈
    pos = session.get(Position, (book.id, "TOK-YES"))
    pos.market_price = "0.24"
    pos.unrealized_pnl = "-1.60000000"
    session.flush()

    ts = "2026-12-20T08:00:00.000Z"
    sell = Trade(book_id=book.id, market_id=market.id, token_id="TOK-YES", outcome="YES",
                 side="SELL", price="0.30", size="9.99", fee="0", fee_asset="USDC",
                 liquidity_role="TAKER", source="WEB_EXTERNAL", simulated=0,
                 traded_at=ts, created_at=ts)
    session.add(sell)
    session.flush()
    PositionService(session, clock).apply_fill(sell)
    session.refresh(pos)
    assert D(pos.qty) == Decimal("0.01")

    _reconcile(session, clock, settings, runtime, config, book,
               [ExchangePosition(token_id="TOK-YES", qty=Decimal("0.01"),
                                 current_price=Decimal("0.24"))])
    session.refresh(pos)
    # 0.01 股 × (0.24 − 0.40) = −0.0016，而不是旧值 −1.6
    assert D(pos.unrealized_pnl) == Decimal("-0.00160000")


def test_reconcile_keeps_old_mark_when_exchange_price_missing(
        session, clock, settings, runtime, market, config):
    """交易所没给价格时不清空已有标记价（宁可旧值，不可丢失）。"""
    book = _live_book(session)
    runtime.mode = "LIVE"
    runtime.live_book_id = book.id
    _seed_buy(session, clock, book, market, price="0.40", size="10")
    pos = session.get(Position, (book.id, "TOK-YES"))
    pos.market_price = "0.55"
    pos.unrealized_pnl = "1.5"
    session.flush()

    _reconcile(session, clock, settings, runtime, config, book,
               [ExchangePosition(token_id="TOK-YES", qty=Decimal("10"), current_price=None)])
    session.refresh(pos)
    assert D(pos.market_price) == Decimal("0.55")
    assert D(pos.unrealized_pnl) == Decimal("1.50000000")


def test_reconcile_does_not_invent_mark_for_unknown_token(
        session, clock, settings, runtime, market, config):
    book = _live_book(session)
    runtime.mode = "LIVE"
    runtime.live_book_id = book.id
    _seed_buy(session, clock, book, market, price="0.40", size="10")

    _reconcile(session, clock, settings, runtime, config, book,
               [ExchangePosition(token_id="TOK-NO", qty=Decimal("3"),
                                 current_price=Decimal("0.77"))])
    assert session.get(Position, (book.id, "TOK-NO")) is None
    pos = session.get(Position, (book.id, "TOK-YES"))
    assert pos.market_price is None


def test_reconcile_skips_mark_refresh_when_positions_not_fetched(
        session, clock, settings, runtime, market, config):
    """state.positions 为 None 表示本次没取到持仓数据，不应改动任何标记价。"""
    book = _live_book(session)
    runtime.mode = "LIVE"
    runtime.live_book_id = book.id
    _seed_buy(session, clock, book, market, price="0.40", size="10")
    pos = session.get(Position, (book.id, "TOK-YES"))
    pos.market_price = "0.55"
    session.flush()

    _reconcile(session, clock, settings, runtime, config, book, None)
    session.refresh(pos)
    assert D(pos.market_price) == Decimal("0.55")


# ---------- 总权益口径 ----------

def test_total_equity_uses_mark_price_when_available(session, clock, paper_book, market):
    ledger = CashLedgerService(session, clock)
    _seed_buy(session, clock, paper_book, market, price="0.40", size="10")
    cash = ledger.cash_balance(paper_book.id)
    pos = session.get(Position, (paper_book.id, "TOK-YES"))
    pos.market_price = "0.62"
    session.flush()

    # 现金 + 10 × 0.62，而不是 现金 + 10 × 0.40（成本）
    assert ledger.total_equity(paper_book.id) == cash + Decimal("6.2")


def test_total_equity_falls_back_to_cost_without_mark(session, clock, paper_book, market):
    """规格：无可用价格时该持仓按成本计。"""
    ledger = CashLedgerService(session, clock)
    _seed_buy(session, clock, paper_book, market, price="0.40", size="10")
    cash = ledger.cash_balance(paper_book.id)
    pos = session.get(Position, (paper_book.id, "TOK-YES"))
    assert pos.market_price is None

    assert ledger.total_equity(paper_book.id) == cash + Decimal("4.0")


def test_total_equity_explicit_marks_override_stored_mark(session, clock, paper_book, market):
    ledger = CashLedgerService(session, clock)
    _seed_buy(session, clock, paper_book, market, price="0.40", size="10")
    cash = ledger.cash_balance(paper_book.id)
    pos = session.get(Position, (paper_book.id, "TOK-YES"))
    pos.market_price = "0.62"
    session.flush()

    assert ledger.total_equity(paper_book.id, marks={"TOK-YES": Decimal("0.10")}) == \
        cash + Decimal("1.0")


def test_account_overview_and_equity_use_same_mark(
        session, clock, runtime, settings, config, market):
    """风控用的权益与账户概览展示的权益必须同源，不能一个用市价一个用成本。"""
    from app.services.account import AccountService

    book = _live_book(session)
    runtime.mode = "LIVE"
    runtime.live_book_id = book.id
    _seed_buy(session, clock, book, market, price="0.40", size="10")
    CashLedgerService(session, clock).append(
        book.id, "ADJUSTMENT", Decimal("100"), ref_type="reconcile", ref_id="init")
    pos = session.get(Position, (book.id, "TOK-YES"))
    pos.market_price = "0.62"
    session.flush()

    overview = AccountService(session, settings, runtime, config, None, clock).overview(book.id)
    ledger = CashLedgerService(session, clock)
    ledger_equity = ledger.total_equity(book.id)
    # 现金 = 注入 100 − 买入成本 4.0 = 96；持仓按标记价 10 × 0.62 = 6.2
    assert D(overview["total_equity"]) == ledger_equity
    assert D(overview["total_equity"]) == Decimal("96") + Decimal("6.2")
    assert D(overview["unrealized_pnl"]) == Decimal("2.20000000")


def test_risk_exposure_and_equity_share_mark_basis(
        session, clock, runtime, settings, config, market):
    """同一笔拟议买入，风控的敞口与权益上限必须用同一套标记价。"""
    from app.models import MarketToken
    from app.services.market import MarketService
    from app.services.orders import OrderService
    from app.services.risk import RiskService

    book = _live_book(session)
    runtime.mode = "LIVE"
    runtime.live_book_id = book.id
    # 10 股成本 0.40、标记价 0.62 → 持仓市值 6.2；另注入现金 100（买入已扣 4.0 → 现金 96）
    _seed_buy(session, clock, book, market, price="0.40", size="10")
    CashLedgerService(session, clock).append(
        book.id, "ADJUSTMENT", Decimal("100"), ref_type="reconcile", ref_id="init")
    pos = session.get(Position, (book.id, "TOK-YES"))
    pos.market_price = "0.62"
    session.flush()

    # 上限 = 权益的 10%。正确口径（按标记价）权益 = 102.2 → 上限 10.22；
    # 若权益仍按成本算（100.0）→ 上限 10.00。
    config.set("max_total_exposure_pct", "0.10", changed_by="test")
    config.set("max_total_exposure_usd", None, changed_by="test")

    equity = CashLedgerService(session, clock).total_equity(book.id)
    assert equity == Decimal("102.20000000")

    risk = RiskService(session, config, runtime, settings, clock)
    # 拟议买入：10 × 0.62 + 5 × 0.50 = 8.7，低于两种口径的上限，不应触发 RK-07
    ok = risk.evaluate(
        mode="LIVE", book_id=book.id, side="BUY", order_type="GTC",
        price=Decimal("0.50"), size=Decimal("5"), market=market,
        token=session.get(MarketToken, "TOK-YES"), book=None,
        available_cash=Decimal("96"), sellable_qty=Decimal("0"),
        equity=equity, confirm=True, reconfirm_deviation=True,
    )
    assert not [v for v in ok.violations if v.rule == "RK-07"], ok.violations

    # 拟议买入：10 × 0.62 + 10 × 0.50 = 11.2，高于两种口径的上限，必须触发 RK-07
    over = risk.evaluate(
        mode="LIVE", book_id=book.id, side="BUY", order_type="GTC",
        price=Decimal("0.50"), size=Decimal("10"), market=market,
        token=session.get(MarketToken, "TOK-YES"), book=None,
        available_cash=Decimal("96"), sellable_qty=Decimal("0"),
        equity=equity, confirm=True, reconfirm_deviation=True,
    )
    rk07 = [v for v in over.violations if v.rule == "RK-07"]
    assert len(rk07) == 1
    # 上限必须来自标记价口径（102.2 × 10% = 10.22），而不是成本口径（10.00）
    assert D(rk07[0].details["limit"]) == Decimal("10.22")
    assert D(rk07[0].details["after"]) == Decimal("11.2")


# ---------- 持仓重建时保持浮盈列一致 ----------

def test_rebuild_position_recomputes_unrealized_pnl_after_sell(
        session, clock, paper_book, market):
    """部分卖出后 rebuild_position 必须按剩余股数重算浮盈，不能留着整仓旧值等对账。"""
    _seed_buy(session, clock, paper_book, market, price="0.40", size="10")
    pos = session.get(Position, (paper_book.id, "TOK-YES"))
    pos.market_price = "0.24"
    pos.unrealized_pnl = "-1.60000000"
    session.flush()

    ts = "2026-12-20T08:00:00.000Z"
    sell = Trade(book_id=paper_book.id, market_id=market.id, token_id="TOK-YES", outcome="YES",
                 side="SELL", price="0.30", size="9.99", fee="0", fee_asset="USDC",
                 liquidity_role="TAKER", source="WEB_EXTERNAL", simulated=1,
                 traded_at=ts, created_at=ts)
    session.add(sell)
    session.flush()
    PositionService(session, clock).apply_fill(sell)

    session.refresh(pos)
    assert D(pos.qty) == Decimal("0.01")
    assert D(pos.market_price) == Decimal("0.24")          # 标记价不被重建清掉
    assert D(pos.unrealized_pnl) == Decimal("-0.00160000")  # 0.01 × (0.24 − 0.40)


def test_rebuild_position_leaves_unrealized_null_without_mark(
        session, clock, paper_book, market):
    """没有标记价时不凭空造浮盈，保持 NULL。"""
    _seed_buy(session, clock, paper_book, market, price="0.40", size="10")
    pos = session.get(Position, (paper_book.id, "TOK-YES"))
    assert pos.market_price is None and pos.unrealized_pnl is None

    ts = "2026-12-20T08:00:00.000Z"
    sell = Trade(book_id=paper_book.id, market_id=market.id, token_id="TOK-YES", outcome="YES",
                 side="SELL", price="0.30", size="4", fee="0", fee_asset="USDC",
                 liquidity_role="TAKER", source="WEB_EXTERNAL", simulated=1,
                 traded_at=ts, created_at=ts)
    session.add(sell)
    session.flush()
    PositionService(session, clock).apply_fill(sell)

    session.refresh(pos)
    assert D(pos.qty) == Decimal("6")
    assert pos.unrealized_pnl is None


def test_reconcile_unrealized_pnl_uses_cost_basis_total(
        session, clock, settings, runtime, market, config):
    """对账刷新浮盈必须与 rebuild_position/概览同口径（cost_basis_total）。

    旧实现用 qty × avg_cost（8 位四舍五入后的均价），多笔部分成交/卖出后与概览差 1e-8。
    """
    book = _live_book(session)
    runtime.mode = "LIVE"
    runtime.live_book_id = book.id
    _seed_buy(session, clock, book, market, price="0.40", size="10")
    pos = session.get(Position, (book.id, "TOK-YES"))
    pos.qty = "3"
    pos.cost_basis_total = "1.00000000"
    pos.avg_cost = "0.33333333"
    session.flush()

    _reconcile(session, clock, settings, runtime, config, book,
               [ExchangePosition(token_id="TOK-YES", qty=Decimal("3"),
                                 current_price=Decimal("0.50"))])
    session.refresh(pos)
    assert D(pos.unrealized_pnl) == Decimal("0.50000000")  # 3×0.50 − 1.00，而非 0.50000001
