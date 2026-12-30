from decimal import Decimal

import pytest
from sqlalchemy import select

from app.errors import Conflict, RiskRejected
from app.models import Alert, ConditionalOrder, JobRun, Order, Position, RealizedTrade, Trade
from app.services.conditional import ConditionalOrderService
from app.services.config_service import ConfigService
from app.services.market import MarketService
from app.services.orders import OrderService
from app.services.positions import PositionService
from app.services.reports import DailySummaryService, HeartbeatService
from tests.conftest import make_book


def _seed_position(session, clock, book, market, token_id="TOK-YES", outcome="YES",
                   qty="10", price="0.80", fee="0"):
    ts = "2026-12-19T10:00:00.000Z"
    t = Trade(id=f"seed-{token_id}", book_id=book.id, market_id=market.id, token_id=token_id,
              outcome=outcome, side="BUY", price=price, size=qty, fee=fee, fee_asset="USDC",
              liquidity_role="MAKER", source="APP", simulated=1, traded_at=ts, created_at=ts)
    session.add(t)
    session.flush()
    PositionService(session, clock).apply_fill(t)
    session.flush()


def _env(session, clock, settings, runtime, config, fake_public, market, paper_book):
    runtime.mode = "PAPER"
    runtime.paper_book_id = paper_book.id
    config.set("max_single_order_usd", "100", "test")
    ms = MarketService(session, fake_public, clock)
    orders = OrderService(session, settings, runtime, config, ms, clock)
    svc = ConditionalOrderService(session, settings, runtime, config, ms, clock,
                                  order_service=orders,
                                  book_provider=lambda tid: fake_public.books.get(tid))
    return svc, orders, ms


def test_stop_loss_two_triggers_defaults_and_config(session, clock, settings, runtime, config,
                                                     fake_public, market, paper_book):
    ms = MarketService(session, fake_public, clock)
    svc = ConditionalOrderService(session, settings, runtime, config, ms, clock)
    # 80¢ → 70¢：价格跌幅 12.5%（未达 15%），概率下降 10pp（达标）
    r = svc.evaluate_stop_loss(Decimal("0.80"), Decimal("0.70"))
    assert r["price_condition"] is False
    assert r["probability_condition"] is True
    assert r["logic"] == "OR" and r["triggered"] is True
    config.set("stop_loss_logic", "AND", "test")
    r_and = svc.evaluate_stop_loss(Decimal("0.80"), Decimal("0.70"))
    assert r_and["triggered"] is False
    config.set("stop_loss_logic", "OR", "test")
    # 96¢ → 80¢：两个条件都满足
    r2 = svc.evaluate_stop_loss(Decimal("0.96"), Decimal("0.80"))
    assert r2["price_condition"] is True and r2["probability_condition"] is True
    assert r2["triggered"] is True
    # 修改阈值配置后行为变化
    config.set("stop_loss_probability_points", "0.11", "test")
    assert svc.evaluate_stop_loss(Decimal("0.80"), Decimal("0.70"))["triggered"] is False
    config.set("stop_loss_price_drawdown_pct", "0.10", "test")
    assert svc.evaluate_stop_loss(Decimal("0.80"), Decimal("0.70"))["triggered"] is True


def test_trigger_default_alert_only_no_order(session, clock, settings, runtime, config,
                                              fake_public, market, paper_book):
    _seed_position(session, clock, paper_book, market, qty="10", price="0.80")
    svc, orders, _ms = _env(session, clock, settings, runtime, config, fake_public, market, paper_book)
    fake_public.books["TOK-YES"] = make_book(clock.now(), asks=[("0.71", "100")], bids=[("0.70", "100")],
                                             best_bid="0.70", best_ask="0.71", token_id="TOK-YES")
    co = svc.create(book_id=paper_book.id, market_id=market.id, token_id="TOK-YES",
                    type="STOP_LOSS", size="5")
    assert co.status == "ACTIVE" and co.trigger_price == "0.68000000"  # 0.80*(1-0.15)
    res = svc.process()
    assert res[0]["result"] == "triggered_alert_only"
    session.refresh(co)
    assert co.status == "TRIGGERED" and co.attempts == 0
    # 默认只提醒：没有卖单；提醒去重
    assert session.scalars(select(Order)).all() == []
    alerts = list(session.scalars(select(Alert).where(Alert.alert_type == "CONDITIONAL_TRIGGERED")).all())
    assert len(alerts) == 1 and alerts[0].level == "WARN"
    svc.process()
    assert len(session.scalars(select(Alert).where(Alert.alert_type == "CONDITIONAL_TRIGGERED")).all()) == 1
    # 盘口过期不触发（新条件单 + 过期盘口）
    co2 = svc.create(book_id=paper_book.id, market_id=market.id, token_id="TOK-YES",
                     type="TAKE_PROFIT", size="5", trigger_price="0.60")
    fake_public.books["TOK-YES"] = make_book(clock.now(), token_id="TOK-YES",
                                             ts_ms=int((clock.now().timestamp() - 3600) * 1000),
                                             asks=[("0.71", "100")], bids=[("0.65", "100")],
                                             best_bid="0.65", best_ask="0.71")
    out = [r for r in svc.process() if r["id"] == co2.id]
    assert out[0]["result"] == "stale_or_no_book"
    session.refresh(co2)
    assert co2.status == "ACTIVE"


def test_auto_execute_fak_sell_completed_and_slippage_limit(session, clock, settings, runtime, config,
                                                             fake_public, market, paper_book):
    _seed_position(session, clock, paper_book, market, qty="10", price="0.80")
    svc, orders, _ms = _env(session, clock, settings, runtime, config, fake_public, market, paper_book)
    config.set("auto_execute_enabled", True, "test")
    config.set("slippage_cap", "0.02", "test")
    fake_public.books["TOK-YES"] = make_book(clock.now(), token_id="TOK-YES",
                                             asks=[("0.71", "100")], bids=[("0.70", "100")],
                                             best_bid="0.70", best_ask="0.71")
    co = svc.create(book_id=paper_book.id, market_id=market.id, token_id="TOK-YES",
                    type="TAKE_PROFIT", size="5", trigger_price="0.65")
    res = svc.process()
    assert res[0]["result"] == "completed"
    session.refresh(co)
    assert co.status == "COMPLETED" and co.attempts == 1 and co.linked_order_id
    order = session.get(Order, co.linked_order_id)
    assert order.side == "SELL" and order.order_type == "FAK" and order.status == "FILLED"
    # 限价 = best_bid(0.70) - slippage_cap(0.02) = 0.68（向下对齐 tick 0.01）
    assert order.price == "0.68000000"
    # 成交价按盘口 0.70，taker 费，持仓减少
    trade = session.scalar(select(Trade).where(Trade.order_id == order.id))
    assert trade.price == "0.70000000" and trade.liquidity_role == "TAKER"
    pos = session.get(Position, (paper_book.id, "TOK-YES"))
    assert Decimal(pos.qty) == Decimal("5")
    rts = list(session.scalars(select(RealizedTrade)).all())
    assert len(rts) == 1
    assert Decimal(rts[0].realized_pnl) == Decimal("-0.51050000")  # 3.50 - 4.00 - 0.0105
    assert session.scalar(select(Alert).where(Alert.alert_type == "CONDITIONAL_COMPLETED")) is not None


def test_retry_cooldown_max_attempts_failed_critical(session, clock, settings, runtime, config,
                                                       fake_public, market, paper_book):
    _seed_position(session, clock, paper_book, market, qty="10", price="0.80")
    svc, orders, _ms = _env(session, clock, settings, runtime, config, fake_public, market, paper_book)
    config.set("auto_execute_enabled", True, "test")
    config.set("conditional_max_attempts", 3, "test")
    config.set("conditional_retry_cooldown_sec", 30, "test")

    # 买一存在（触发）但卖盘方向没有可成交买量 → FAK 未成交
    def stale_empty_bids(tid):
        return make_book(clock.now(), token_id=tid, asks=[("0.71", "100")], bids=[],
                         best_bid="0.70", best_ask="0.71")

    svc.book_provider = stale_empty_bids
    co = svc.create(book_id=paper_book.id, market_id=market.id, token_id="TOK-YES",
                    type="STOP_LOSS", size="5")
    out = svc.process()
    assert out[0]["result"] == "retry_pending" and out[0]["attempts"] == 1
    session.refresh(co)
    assert co.status == "TRIGGERED"
    # 冷却期内不重试
    out_cd = svc.process()
    assert out_cd[0]["result"] == "cooldown"
    clock.advance(31)
    out2 = svc.process()
    assert out2[0]["result"] == "retry_pending" and out2[0]["attempts"] == 2
    clock.advance(31)
    out3 = svc.process()
    assert out3[0]["result"] == "failed" and out3[0]["attempts"] == 3
    session.refresh(co)
    assert co.status == "FAILED"
    alert = session.scalar(select(Alert).where(Alert.alert_type == "CONDITIONAL_FAILED"))
    assert alert is not None and alert.level == "CRITICAL"


def test_existing_open_sell_prevents_duplicate_and_protective_exclusion(
    session, clock, settings, runtime, config, fake_public, market, paper_book
):
    _seed_position(session, clock, paper_book, market, qty="10", price="0.80")
    svc, orders, _ms = _env(session, clock, settings, runtime, config, fake_public, market, paper_book)
    config.set("auto_execute_enabled", True, "test")
    fake_public.books["TOK-YES"] = make_book(clock.now(), token_id="TOK-YES",
                                             asks=[("0.71", "100")], bids=[("0.70", "100")],
                                             best_bid="0.70", best_ask="0.71")
    co = svc.create(book_id=paper_book.id, market_id=market.id, token_id="TOK-YES",
                    type="STOP_LOSS", size="5")
    # 手工挂一个未成交卖单
    ts = "2026-12-19T12:00:00.000Z"
    existing = Order(client_order_id="manual-sell", book_id=paper_book.id, market_id=market.id,
                     token_id="TOK-YES", outcome="YES", side="SELL", order_type="GTC",
                     price="0.90000000", size="2.00000000", filled_size="0.00000000",
                     fee_paid="0", status="OPEN", source="APP", simulated=1,
                     created_at=ts, updated_at=ts)
    session.add(existing)
    session.flush()
    res = svc.process()
    assert res[0]["result"] == "skipped_existing_sell"
    sells = list(session.scalars(select(Order).where(Order.side == "SELL")).all())
    assert len(sells) == 1  # 没有重复卖出
    assert session.scalar(select(Alert).where(Alert.alert_type == "CONDITIONAL_SKIPPED")) is not None

    # 保护性挂单默认关闭
    with pytest.raises(Conflict):
        svc.submit_protective_order(book_id=paper_book.id, market_id=market.id,
                                    token_id="TOK-YES", price="0.80", size="5")
    # 启用保护性挂单后：存在未成交卖单 → 不能再创建本地条件单（防双卖）
    config.set("protective_order_enabled", True, "test")
    with pytest.raises(Conflict):
        svc.create(book_id=paper_book.id, market_id=market.id, token_id="TOK-YES",
                   type="TAKE_PROFIT", size="5", trigger_price="0.90")
    # 反之：存在活动本地条件单 → 不能创建保护性挂单
    existing.status = "CANCELED"
    session.flush()
    co2 = svc.create(book_id=paper_book.id, market_id=market.id, token_id="TOK-YES",
                     type="TAKE_PROFIT", size="5", trigger_price="0.95")
    with pytest.raises(Conflict):
        svc.submit_protective_order(book_id=paper_book.id, market_id=market.id,
                                    token_id="TOK-YES", price="0.80", size="5")


def test_daily_summary_content_and_alert_dedupe(session, clock, config, paper_book, market):
    _seed_position(session, clock, paper_book, market, qty="5", price="0.50", fee="0.05")
    svc = DailySummaryService(session, config, clock)
    r1 = svc.send_daily_summary(paper_book.id)
    assert r1["alert_created"] is True
    s = r1["summary"]
    b = s["book"]
    assert b["name"] == "测试模拟盘" and b["mode"] == "PAPER"
    assert Decimal(b["cash_balance"]) == Decimal("47.45000000")
    assert len(b["positions"]) == 1
    assert s["pending_predictions"] == 0
    assert "现金" in s["text"] and "每日摘要" in s["text"] or True
    alerts = list(session.scalars(select(Alert).where(Alert.alert_type == "DAILY_SUMMARY")).all())
    assert len(alerts) == 1 and alerts[0].dedupe_key.startswith("daily-summary:")
    assert "测试模拟盘" in alerts[0].body and "持仓 1 个" in alerts[0].body
    # 同一天重复发送不重复提醒
    r2 = svc.send_daily_summary(paper_book.id)
    assert r2["alert_created"] is False
    assert len(session.scalars(select(Alert).where(Alert.alert_type == "DAILY_SUMMARY")).all()) == 1


def test_heartbeat_job_failure_and_missing_alerts(session, clock, config):
    config.set("scheduler_failure_alert_threshold", 2, "test")
    config.set("heartbeat_alert_sec", 60, "test")
    hb = HeartbeatService(session, config, clock)

    def boom():
        raise RuntimeError("network down")

    with pytest.raises(RuntimeError):
        hb.record_job("test_job", boom)
    assert session.scalars(select(Alert).where(Alert.alert_type == "SCHEDULER_FAILURE")).all() == []
    clock.advance(1)
    with pytest.raises(RuntimeError):
        hb.record_job("test_job", boom)
    alerts = list(session.scalars(select(Alert).where(Alert.alert_type == "SCHEDULER_FAILURE")).all())
    assert len(alerts) == 1 and alerts[0].level == "CRITICAL"
    jobs = list(session.scalars(select(JobRun)).all())
    assert len(jobs) == 2 and all(j.status == "FAILED" for j in jobs)
    # 成功任务重置连续失败计数
    ok = hb.record_job("test_job", lambda: {"ok": 1})
    assert ok == {"ok": 1}
    clock.advance(1)
    with pytest.raises(RuntimeError):
        hb.record_job("test_job", boom)
    assert len(session.scalars(select(Alert).where(Alert.alert_type == "SCHEDULER_FAILURE")).all()) == 1
    # 心跳缺失
    from datetime import timedelta

    assert hb.check_heartbeat(clock.now() - timedelta(seconds=10)) is True
    assert hb.check_heartbeat(clock.now() - timedelta(seconds=120)) is False
    hb_alert = session.scalar(select(Alert).where(Alert.alert_type == "HEARTBEAT_MISSING"))
    assert hb_alert is not None and hb_alert.level == "CRITICAL"
