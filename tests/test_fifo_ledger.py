from decimal import Decimal

from sqlalchemy import select

from app.models import CashLedger, Order, Position, RealizedTrade, Trade
from app.money import D, money_str
from app.services.cash_ledger import CashLedgerService
from app.services.positions import PositionService


def _trade(session, book_id, token_id, market_id, side, price, size, fee, ts, tid=None):
    t = Trade(
        id=tid or f"tr-{ts}-{side}", book_id=book_id, market_id=market_id, token_id=token_id,
        outcome="YES", side=side, price=money_str(price), size=money_str(size), fee=money_str(fee),
        fee_asset="USDC", liquidity_role="TAKER", source="APP", simulated=1, traded_at=ts, created_at=ts,
    )
    session.add(t)
    session.flush()
    return t


def test_fifo_reference_sample(session, clock, paper_book, market):
    svc = PositionService(session, clock)
    t1 = _trade(session, paper_book.id, "TOK-YES", market.id, "BUY", "0.40", "10", "0.10", "2026-12-19T12:00:01.000Z", "t1")
    svc.apply_fill(t1)
    t2 = _trade(session, paper_book.id, "TOK-YES", market.id, "BUY", "0.60", "10", "0.10", "2026-12-19T12:00:02.000Z", "t2")
    svc.apply_fill(t2)
    t3 = _trade(session, paper_book.id, "TOK-YES", market.id, "SELL", "0.70", "15", "0.15", "2026-12-19T12:00:03.000Z", "t3")
    svc.apply_fill(t3)
    session.flush()

    rts = list(session.scalars(select(RealizedTrade).order_by(RealizedTrade.closed_at)).all())
    assert len(rts) == 2
    assert D(rts[0].cost_basis) == Decimal("4.10000000")
    assert D(rts[1].cost_basis) == Decimal("3.05000000")
    total_realized = sum(D(r.realized_pnl) for r in rts)
    assert total_realized == Decimal("3.20000000")
    assert sum(D(r.close_fee) for r in rts) == Decimal("0.15000000")

    pos = session.get(Position, (paper_book.id, "TOK-YES"))
    assert D(pos.qty) == Decimal("5")
    assert D(pos.cost_basis_total) == Decimal("3.05000000")

    # 买入手续费不得在 realized 中再扣一次（4.10 已含 0.10）
    assert D(rts[0].proceeds) == Decimal("7.00000000")


def test_cash_ledger_reference_sample(session, clock, paper_book, market):
    ledger = CashLedgerService(session, clock)
    # 初始 50 已由 paper_book fixture 写入
    assert ledger.cash_balance(paper_book.id) == Decimal("50")

    # 买 10 股 @0.50 费 0.10
    ledger.append(paper_book.id, "BUY_PRINCIPAL", "-5.00", ref_type="trade", ref_id="x1")
    ledger.append(paper_book.id, "BUY_FEE", "-0.10", ref_type="trade", ref_id="x1")
    assert ledger.cash_balance(paper_book.id) == Decimal("44.90")

    # 挂一张未成交买单 5 股 @0.40，费率使 fee_est=0.04
    market.fee_rate = "0.03333333"
    o = Order(
        client_order_id="open-buy", book_id=paper_book.id, market_id=market.id, token_id="TOK-YES",
        outcome="YES", side="BUY", order_type="GTC", price="0.40000000", size="5.00000000",
        filled_size="0.00000000", fee_paid="0", status="OPEN", source="APP", simulated=1,
        created_at="2026-12-19T12:00:00.000Z", updated_at="2026-12-19T12:00:00.000Z",
    )
    session.add(o)
    session.flush()
    assert ledger.reserved_cash(paper_book.id) == Decimal("2.04000000")
    assert ledger.available_cash(paper_book.id) == Decimal("42.86000000")

    # 卖 5 股 @0.60 费 0.05
    ledger.append(paper_book.id, "SELL_PROCEEDS", "3.00", ref_type="trade", ref_id="x2")
    ledger.append(paper_book.id, "SELL_FEE", "-0.05", ref_type="trade", ref_id="x2")
    assert ledger.cash_balance(paper_book.id) == Decimal("47.85")

    # 持仓 5 股，标记价 0.60 → 市值 3.00
    from app.models import Position

    session.add(Position(
        book_id=paper_book.id, token_id="TOK-YES", market_id=market.id, outcome="YES",
        qty="5.00000000", avg_cost="0.50000000", cost_basis_total="2.50000000",
        updated_at="2026-12-19T12:00:00.000Z", created_at="2026-12-19T12:00:00.000Z",
    ))
    session.flush()
    assert ledger.total_equity(paper_book.id, {"TOK-YES": Decimal("0.60")}) == Decimal("50.85000000")

    # 余额链条连续
    rows = list(session.scalars(select(CashLedger).where(CashLedger.book_id == paper_book.id).order_by(CashLedger.seq)).all())
    assert [r.seq for r in rows] == list(range(1, len(rows) + 1))
    assert D(rows[-1].balance_after) == Decimal("47.85")
    # 第二次 INITIAL_CAPITAL 被拒
    import pytest
    from app.errors import Conflict

    with pytest.raises(Conflict):
        ledger.append(paper_book.id, "INITIAL_CAPITAL", "10")


def test_settlement_payout(session, clock, paper_book, market):
    svc = PositionService(session, clock)
    t = _trade(session, paper_book.id, "TOK-YES", market.id, "BUY", "0.40", "10", "0.00", "2026-12-19T12:00:01.000Z", "tb")
    svc.apply_fill(t)
    rts = svc.settle_position(paper_book.id, "TOK-YES", won=True, close_type="RESOLUTION")
    assert len(rts) == 1
    assert D(rts[0].realized_pnl) == Decimal("6.00000000")  # 10*(1-0.4)
    pos = session.get(Position, (paper_book.id, "TOK-YES"))
    assert D(pos.qty) == 0
    ledger = CashLedgerService(session, clock)
    assert ledger.cash_balance(paper_book.id) == Decimal("56.00000000")
