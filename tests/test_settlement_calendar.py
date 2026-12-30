from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.errors import Conflict
from app.models import Alert, Market, Position, RealizedTrade, Redemption, TradingBook
from app.money import money_str
from app.services.calendar_service import CalendarService
from app.services.cash_ledger import CashLedgerService
from app.services.market import MarketService
from app.services.positions import PositionService
from app.services.settlement import SettlementService
from app.config import Settings


def _seed_position(session, clock, book, market, token_id, outcome, price, size, fee="0.01", ts=None):
    from app.models import Trade

    ts = ts or "2026-12-19T12:00:01.000Z"
    t = Trade(id=f"tr-{token_id}", book_id=book.id, market_id=market.id, token_id=token_id,
              outcome=outcome, side="BUY", price=price, size=size, fee=fee, fee_asset="USDC",
              liquidity_role="TAKER", source="APP", simulated=1, traded_at=ts, created_at=ts)
    session.add(t)
    session.flush()
    PositionService(session, clock).apply_fill(t)
    session.flush()


def test_paper_settlement_win_and_loss_and_idempotent(
    session, clock, paper_book, market, config, runtime, settings
):
    _seed_position(session, clock, paper_book, market, "TOK-YES", "YES", "0.40", "5", ts="2026-12-19T10:00:00.000Z")
    _seed_position(session, clock, paper_book, market, "TOK-NO", "NO", "0.60", "5", ts="2026-12-19T10:00:00.000Z")
    market.status = "RESOLVED"
    market.resolved_outcome = "YES"
    session.flush()
    svc = SettlementService(session, settings, runtime, config, MarketService(session, None, clock), clock)
    stats = svc.run_settlements()
    assert stats["settled_positions"] == 2
    assert stats["payout_total"] == "5.00000000"
    pos_yes = session.get(Position, (paper_book.id, "TOK-YES"))
    pos_no = session.get(Position, (paper_book.id, "TOK-NO"))
    assert Decimal(pos_yes.qty) == 0 and Decimal(pos_no.qty) == 0
    rts = list(session.scalars(select(RealizedTrade)).all())
    by_close_type = {r.close_type for r in rts}
    assert by_close_type == {"RESOLUTION"}
    # 赢家：5 股成本 2.01 → 收益 2.99；输家：-3.01
    total = sum(Decimal(r.realized_pnl) for r in rts)
    assert total == Decimal("-0.02")
    ledger = CashLedgerService(session, clock)
    # 初始 50 - (2.00+0.01) - (3.00+0.01) + 5.00
    assert ledger.cash_balance(paper_book.id) == Decimal("49.98000000")
    # 再次运行不重复结算（持仓已为 0）
    stats2 = svc.run_settlements()
    assert stats2["settled_positions"] == 0


def test_calendar_beijing_display_and_expiry_alerts(session, clock, paper_book, market, config):
    # 市场 6 小时后到期
    end = clock.now() + timedelta(hours=6)
    market.end_date_utc = end.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    _seed_position(session, clock, paper_book, market, "TOK-YES", "YES", "0.40", "5", ts="2026-12-19T10:00:00.000Z")
    cal = CalendarService(session, config, clock)
    out = cal.upcoming()
    assert len(out["items"]) == 1
    item = out["items"][0]
    assert item["end_date_beijing"].endswith("（北京）")
    assert item["end_date_beijing"] == "2026-12-20 02:00（北京）"  # 18:00 UTC = 次日 02:00 北京
    assert item["expiring_soon"] is True and item["expired"] is False
    assert item["hours_left"] == 6.0
    # 过期窗口外的不显示
    market.end_date_utc = (clock.now() + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    assert cal.upcoming()["items"] == []
    # 到期提醒去重
    market.end_date_utc = end.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    created1 = cal.generate_expiry_alerts()
    created2 = cal.generate_expiry_alerts()
    assert created1 == 1 and created2 == 0
    alert = session.scalar(select(Alert).where(Alert.alert_type == "EXPIRY"))
    assert alert is not None and alert.level == "WARN"
    assert "（北京）" in alert.body


def test_refresh_prediction_markets_then_score(session, clock, market, config, runtime, settings):
    from app.models import Prediction, PredictionScore
    from app.services.calibration import CalibrationService

    session.add(Prediction(
        market_id=market.id, outcome_side="YES", prediction_type="EVENT_PROBABILITY",
        provider="deepseek", model_name="deepseek-flash", prompt_version="v1",
        probability_yes="0.80000000", confidence="MEDIUM", rationale="r",
        sources_json="[]", rule_ambiguity_json="[]", payload_json="{}",
        status="PENDING", created_at="2026-12-19T11:00:00.000Z",
    ))
    session.flush()

    raw_resolved = {
        "conditionId": market.id, "id": "1", "question": market.question,
        "outcomes": '["Yes", "No"]', "outcomePrices": '["1", "0"]',
        "clobTokenIds": '["TOK-YES", "TOK-NO"]', "closed": True, "active": False,
        "acceptingOrders": False, "negRisk": False, "orderPriceMinTickSize": 0.01,
        "orderMinSize": 5, "endDate": market.end_date_utc, "description": "rules",
        "feeSchedule": {"rate": 0.01},
    }

    class FakePublic:
        def get_market_by_condition(self, condition_id, *, closed_only=False):
            assert closed_only is True
            return raw_resolved if condition_id == market.id else None

    ms = MarketService(session, FakePublic(), clock)
    svc = SettlementService(session, settings, runtime, config, ms, clock)
    stats = svc.refresh_prediction_markets()
    assert stats["checked"] == 1 and stats["resolved"] == 1 and stats["errors"] == 0
    session.refresh(market)
    assert market.status == "RESOLVED" and market.resolved_outcome == "YES"
    scored = CalibrationService(session, config, clock).score_predictions()
    assert scored["scored"] == 1
    pred = session.scalar(select(Prediction))
    assert pred.status == "SCORED"
    score = session.get(PredictionScore, pred.id)
    assert score.brier == "0.04000000"


def test_live_redemption_state_machine(session, clock, market, config, runtime, settings):
    book = TradingBook(mode="LIVE", name="live", initial_capital=None, created_at="2026-12-19T12:00:00.000Z", is_active=1)
    session.add(book)
    session.flush()
    runtime.live_book_id = book.id
    _seed_position(session, clock, book, market, "TOK-YES", "YES", "0.40", "5", fee="0", ts="2026-12-19T10:00:00.000Z")
    market.status = "RESOLVED"
    market.resolved_outcome = "YES"
    session.flush()
    svc = SettlementService(session, settings, runtime, config, MarketService(session, None, clock), clock)
    stats = svc.run_settlements()
    assert stats["redemptions_created"] == 1
    r = session.scalar(select(Redemption))
    assert r.status == "REDEEMABLE"
    # 非法转换
    with pytest.raises(Conflict):
        svc.update_redemption(r.id, "CONFIRMED")
    svc.update_redemption(r.id, "SUBMITTED", tx_hash="0xtx")
    svc.update_redemption(r.id, "CONFIRMED", amount_received="5.00", fee="0.00")
    session.flush()
    assert r.status == "CONFIRMED" and r.amount_received == "5.00000000"
    ledger = CashLedgerService(session, clock)
    assert ledger.cash_balance(book.id) == Decimal("3.00000000")  # -2 本金 +5 赎回
    pos = session.get(Position, (book.id, "TOK-YES"))
    assert Decimal(pos.qty) == 0
    rts = list(session.scalars(select(RealizedTrade)).all())
    assert rts and rts[0].close_type == "REDEEM"
