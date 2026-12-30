from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.config import Settings
from app.models import (
    Market, MarketToken, SmartMoneySignal, Wallet, WalletProfile, WalletTrade,
)
from app.services.config_service import ConfigService
from app.services.smart_money import (
    SmartMoneyService, compute_profile, reconstruct_closed_trades, run_follow_backtest,
)


def _t(side, token, price, size, ts, market="m1", event=None):
    return {"token_id": token, "market_id": market, "side": side, "price": price, "size": size,
            "traded_at": ts, "event_id": event}


def test_fifo_partial_close_open_excluded_and_metrics_hand_computed(session, clock, config):
    config.set("min_closed_trades", 3, "test")
    config.set("min_observation_days", 0, "test")
    config.set("min_ev_roi_per_trade", "0.01", "test")
    config.set("max_drawdown_pct", "0.6", "test")
    config.set("max_single_trade_concentration", "0.8", "test")
    config.set("min_profit_factor", "1.0", "test")
    trades = [
        _t("BUY", "A", "0.5", "10", "2026-12-01T00:00:00.000Z", "mA"),
        _t("SELL", "A", "0.9", "10", "2026-12-02T00:00:00.000Z", "mA"),     # +4
        _t("BUY", "B", "0.5", "10", "2026-12-03T00:00:00.000Z", "mB"),
        _t("SELL", "B", "0.3", "10", "2026-12-04T00:00:00.000Z", "mB"),     # -2
        _t("BUY", "C", "0.5", "10", "2026-12-05T00:00:00.000Z", "mC"),
        _t("SELL", "C", "0.8", "5", "2026-12-06T00:00:00.000Z", "mC"),      # +1.5, 剩 5 股未平仓
    ]
    resolutions = {"A": None, "B": None, "C": None}
    cats = {"mA": "politics", "mB": "sports", "mC": "culture"}
    rebuilt = reconstruct_closed_trades(trades, resolutions, cats)
    assert len(rebuilt["closed_trades"]) == 3
    assert rebuilt["open_positions"][0]["token_id"] == "C"
    assert rebuilt["open_positions"][0]["qty"] == Decimal("5")
    prof = compute_profile(trades, [], resolutions, cats, config, now=clock.now())
    m = prof["metrics"]
    assert m["closed_trade_count"] == 3
    assert m["open_position_count"] == 1
    assert Decimal(m["ev_usd_per_trade"]) == Decimal("1.16666667")
    assert Decimal(m["ev_roi_per_trade"]) == Decimal("0.33333333")
    assert Decimal(m["win_rate"]) == Decimal("0.66666667")
    assert Decimal(m["profit_factor"]) == Decimal("2.75000000")
    assert Decimal(m["max_drawdown_abs"]) == Decimal("2.00000000")
    assert Decimal(m["max_drawdown_pct"]) == Decimal("0.50000000")
    assert m["max_drawdown_basis"] == "realized_curve"
    assert Decimal(m["single_trade_concentration"]) == Decimal("0.72727273")
    assert m["sample_status"] == "OK" and m["is_candidate"] is True
    assert "category_breakdown" in m and "politics" in m["category_breakdown"]
    assert m["data_window_start"].startswith("2026-12-01")


def test_max_drawdown_peak_non_positive_pct_null(session, clock, config):
    # 全部亏损：峰值 0 → 回撤百分比未定义（null）
    trades = [
        _t("BUY", "A", "0.5", "10", "2026-12-01T00:00:00.000Z", "mA"),
        _t("SELL", "A", "0.3", "10", "2026-12-02T00:00:00.000Z", "mA"),
    ]
    prof = compute_profile(trades, [], {"A": None}, {}, config, now=clock.now())
    m = prof["metrics"]
    assert m["max_drawdown_pct"] is None
    assert Decimal(m["max_drawdown_abs"]) == Decimal("2.00000000")
    assert m["max_drawdown_basis"] == "realized_curve"


def test_data_incomplete_blocks_candidate_and_consensus(session, clock, config):
    config.set("min_closed_trades", 1, "test")
    config.set("min_observation_days", 0, "test")
    bad_trades = [
        _t("BUY", "A", "0.5", "5", "2026-12-01T00:00:00.000Z", "mA"),
        _t("SELL", "A", "0.6", "8", "2026-12-02T00:00:00.000Z", "mA"),  # 卖出超过买入
    ]
    prof = compute_profile(bad_trades, [], {"A": None}, {}, config, now=clock.now())
    assert prof["sample_status"] == "DATA_INCOMPLETE"
    assert prof["is_candidate"] is False
    assert any("SELL_EXCEEDS_BUYS" in i for i in prof["metrics"]["data_completeness"]["issues"])
    # truncated（成交未翻完）同样 DATA_INCOMPLETE
    good_trades = [
        _t("BUY", "A", "0.5", "10", "2026-12-01T00:00:00.000Z", "mA"),
        _t("SELL", "A", "0.9", "10", "2026-12-02T00:00:00.000Z", "mA"),
    ]
    prof_trunc = compute_profile(good_trades, [], {"A": None}, {}, config, truncated=True, now=clock.now())
    assert prof_trunc["sample_status"] == "DATA_INCOMPLETE" and prof_trunc["is_candidate"] is False

    # 非候选钱包（DATA_INCOMPLETE）不进入共识
    ts = "2026-12-19T11:49:00.000Z"
    session.add(Wallet(address="0xbad", first_seen_at=ts, last_seen_at=ts, source="MANUAL",
                       is_candidate=0, updated_at=ts, created_at=ts))
    for i in range(3):
        session.add(Wallet(address=f"0xgood{i}", first_seen_at=ts, last_seen_at=ts, source="MANUAL",
                           is_candidate=1, updated_at=ts, created_at=ts))
    session.flush()
    # 3 个合格钱包 + 1 个非候选在窗口内投同一事件同一方向
    for addr in ("0xgood0", "0xgood1", "0xgood2", "0xbad"):
        session.add(SmartMoneySignal(
            signal_type="NEW_POSITION", wallet_address=addr, market_id="m1", event_id="evt-1",
            token_id="t1", side="BUY", detected_at="2026-12-19T11:55:00.000Z", created_at=ts,
        ))
    session.flush()
    config.set("consensus_window", 3600, "test")
    config.set("min_wallets_consensus", 3, "test")
    svc = SmartMoneyService(session, Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:"), config, None, None, clock)
    res = svc.compute_consensus()
    assert len(res) == 1 and res[0]["wallets"] == 3 and res[0]["existing"] is False
    # 同一钱包多条信号只计 1 票；重复运行不重复插入
    for _ in range(2):
        session.add(SmartMoneySignal(
            signal_type="ADD", wallet_address="0xgood0", market_id="m1", event_id="evt-1",
            token_id="t1", side="BUY", detected_at="2026-12-19T11:56:00.000Z", created_at=ts,
        ))
    session.flush()
    res2 = svc.compute_consensus()
    assert res2[0]["wallets"] == 3 and res2[0]["existing"] is True
    cons = list(session.scalars(select(SmartMoneySignal).where(SmartMoneySignal.signal_type == "CONSENSUS")).all())
    assert len(cons) == 1
    assert "0xbad" not in cons[0].details_json


def test_consensus_requires_threshold_and_event_dedupe(session, clock, config):
    ts = "2026-12-19T11:49:00.000Z"
    for i in range(2):
        session.add(Wallet(address=f"0xw{i}", first_seen_at=ts, last_seen_at=ts, source="MANUAL",
                           is_candidate=1, updated_at=ts, created_at=ts))
    session.flush()
    for i, addr in enumerate(["0xw0", "0xw1"]):
        session.add(SmartMoneySignal(
            signal_type="NEW_POSITION", wallet_address=addr, market_id=f"m{i}", event_id="evt-2",
            token_id=f"t{i}", side="BUY", detected_at="2026-12-19T11:58:00.000Z", created_at=ts,
        ))
    session.flush()
    svc = SmartMoneyService(session, Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:"), config, None, None, clock)
    config.set("min_wallets_consensus", 3, "test")
    assert svc.compute_consensus() == []
    config.set("min_wallets_consensus", 2, "test")
    res = svc.compute_consensus()
    assert len(res) == 1 and res[0]["event_key"] == "evt-2"


def test_follow_backtest_uses_post_delay_price_no_lookahead(clock):
    sig_ts = "2026-12-19T10:00:00.000Z"
    trades = [_t("BUY", "T1", "0.4", "10", sig_ts, "m1")]
    series = {"T1": [
        ("2026-12-19T09:00:00.000Z", Decimal("0.20")),  # 信号前便宜价，不得使用
        ("2026-12-19T10:00:00.000Z", Decimal("0.40")),  # 信号时刻
        ("2026-12-19T10:00:30.000Z", Decimal("0.45")),  # 延迟 60 秒内，不得使用
        ("2026-12-19T10:01:05.000Z", Decimal("0.60")),  # 信号+65s → 应采用
        ("2026-12-19T10:02:00.000Z", Decimal("0.70")),
    ]}
    res = run_follow_backtest(trades, series, {"T1": 1}, delay_sec=60,
                              fee_rate=Decimal("0"), capital_per_trade=Decimal("60"))
    assert res["samples"] == 1
    # 60 美元 @0.60 → 100 股 → 结算 100 美元 → 净赚 40
    assert Decimal(res["net_pnl"]) == Decimal("40.00000000")
    assert res["assumptions"]["no_lookahead"] is True
    # 立即跟单对比使用信号时刻 0.40 → 150 股 → 结算 150 美元 → 赚 90
    assert Decimal(res["hold_net_pnl"]) == Decimal("90.00000000")
    # 延迟改为 120 秒 → 采用 0.70 → 收益不同
    res2 = run_follow_backtest(trades, series, {"T1": 1}, delay_sec=120,
                               fee_rate=Decimal("0"), capital_per_trade=Decimal("60"))
    assert Decimal(res2["net_pnl"]) < Decimal("40.00000000")
    # 没有任何 >= 目标时间价格 → 跳过，不成交
    res3 = run_follow_backtest(trades, {"T1": [("2026-12-19T09:00:00.000Z", Decimal("0.2"))]},
                               {"T1": 1}, delay_sec=60, fee_rate=Decimal("0"))
    assert res3["samples"] == 0 and res3["sample_status"] == "INSUFFICIENT_SAMPLE"


def test_params_hash_changes_with_config_and_filters(session, clock, config):
    config.set("min_closed_trades", 1, "test")
    config.set("min_observation_days", 0, "test")
    trades = [
        _t("BUY", "A", "0.5", "10", "2026-12-01T00:00:00.000Z", "mA"),
        _t("SELL", "A", "0.55", "10", "2026-12-02T00:00:00.000Z", "mA"),  # roi 0.1
    ]
    p1 = compute_profile(trades, [], {"A": None}, {}, config, now=clock.now())
    h1 = p1["metrics"]["params_hash"]
    config.set("min_ev_roi_per_trade", "0.5", "test")
    p2 = compute_profile(trades, [], {"A": None}, {}, config, now=clock.now())
    h2 = p2["metrics"]["params_hash"]
    assert h1 != h2
    assert p1["metrics"]["filter_results"]["ev_roi"] is True
    assert p2["metrics"]["filter_results"]["ev_roi"] is False
    assert p2["is_candidate"] is False


def test_discover_wallets_from_market_not_leaderboard(session, clock, config):

    class FakePublic:
        def fetch_trades_page(self, *, user=None, condition=None, limit=100, cursor=None):
            assert condition == "0xcond" and user is None
            return {"data": [
                {"proxy_wallet": "0xAAA", "side": "BUY", "token_id": "t1", "condition_id": "0xcond",
                 "price": 0.5, "size": 5, "timestamp": 1797681000, "transaction_hash": "0xtx1"},
                {"proxy_wallet": "0xbbb", "side": "SELL", "token_id": "t1", "condition_id": "0xcond",
                 "price": 0.51, "size": 3, "timestamp": 1797681010, "transaction_hash": "0xtx2"},
                {"proxy_wallet": "0xAAA", "side": "BUY", "token_id": "t1", "condition_id": "0xcond",
                 "price": 0.52, "size": 2, "timestamp": 1797681020, "transaction_hash": "0xtx3"},
            ], "pagination": {"has_more": False}}

    svc = SmartMoneyService(session, Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:"), config,
                            FakePublic(), None, clock)
    found = svc.discover_wallets_from_market("0xcond", limit=50)
    assert found == ["0xaaa", "0xbbb"]
    ws = {w.address: w for w in session.scalars(select(Wallet)).all()}
    assert ws["0xaaa"].source == "MARKET_TRADES" and ws["0xaaa"].is_candidate == 0


def test_watchlist_freshness_levels(session, clock, config):
    svc = SmartMoneyService(session, Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:"), config, None, None, clock)
    config.set("watchlist_stale_days", 7, "test")
    config.set("watchlist_low_weight_days", 30, "test")
    config.set("watchlist_remove_days", 60, "test")
    for days, expected in [(1, "ACTIVE"), (10, "STALE_WARN"), (40, "LOW_WEIGHT"), (70, "REMOVED_FROM_ACTIVE")]:
        addr = f"0x{days}"
        ts = (clock.now() - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        session.add(Wallet(address=addr, first_seen_at=ts, last_seen_at=ts, source="MANUAL",
                           is_candidate=0, updated_at=ts, created_at=ts))
        session.flush()
        session.add(WalletProfile(address=addr, computed_at=ts, sample_status="OK",
                                  params_hash="h", created_at=ts))
    session.flush()
    assert svc.watchlist_freshness("0x1")["status"] == "ACTIVE"
    assert svc.watchlist_freshness("0x10")["status"] == "STALE_WARN"
    assert svc.watchlist_freshness("0x40")["status"] == "LOW_WEIGHT"
    assert svc.watchlist_freshness("0x70")["status"] == "REMOVED_FROM_ACTIVE"
    assert svc.watchlist_freshness("0xmissing")["status"] == "UNKNOWN"


def test_reference_overview_lists_expert_sectors_recent_buys_and_positions(session, clock, config):
    from app.models import WalletPosition
    from app.services.smart_money_reference import REFERENCE_WALLETS, build_reference_overview

    assert len(REFERENCE_WALLETS) == 8
    mystic = next(w for w in REFERENCE_WALLETS if w["name"] == "MysticFind")
    addr = mystic["address"]
    ts = "2026-12-19T00:00:00.000Z"
    session.add(Market(id="mFed", question="Will the Fed cut rates?", category="economics",
                       status="OPEN", neg_risk=0, updated_at=ts, created_at=ts))
    session.add(MarketToken(token_id="tFedY", market_id="mFed", outcome="YES", outcome_index=0, created_at=ts))
    session.add(Market(id="mMovie", question="Will Avengers win box office?", category="culture",
                       status="OPEN", neg_risk=0, updated_at=ts, created_at=ts))
    session.add(MarketToken(token_id="tMovN", market_id="mMovie", outcome="NO", outcome_index=1, created_at=ts))
    session.add(Wallet(address=addr, first_seen_at=ts, last_seen_at=ts, source="REFERENCE_WATCHLIST",
                       is_candidate=0, updated_at=ts, created_at=ts))
    session.add(WalletTrade(
        wallet_address=addr, source_trade_id="tr1", market_id="mFed", token_id="tFedY",
        side="BUY", price="0.62000000", size="100.00000000", notional="62.00000000",
        traded_at="2026-12-19T01:00:00.000Z", created_at=ts))
    session.add(WalletTrade(
        wallet_address=addr, source_trade_id="tr2", market_id="mMovie", token_id="tMovN",
        side="BUY", price="0.30000000", size="50.00000000", notional="15.00000000",
        traded_at="2026-12-19T03:00:00.000Z", created_at=ts))
    session.add(WalletTrade(
        wallet_address=addr, source_trade_id="tr3", market_id="mFed", token_id="tFedY",
        side="SELL", price="0.70000000", size="10.00000000", notional="7.00000000",
        traded_at="2026-12-19T04:00:00.000Z", created_at=ts))
    session.add(WalletPosition(wallet_address=addr, token_id="tFedY", market_id="mFed",
                               qty="100.00000000", avg_cost="0.62000000", status="OPEN",
                               snapshot_at=ts, created_at=ts))
    session.flush()

    data = build_reference_overview(session, clock)
    assert data["snapshot_date"] == "2026-12-17"
    assert len(data["wallets"]) == 8 and len(data["not_follow"]) >= 3
    w = next(x for x in data["wallets"] if x["name"] == "MysticFind")
    buys = w["recent_buys"]
    assert [b["market_id"] for b in buys] == ["mMovie", "mFed"]  # 仅 BUY、最新在前，SELL 不混入
    assert buys[1]["outcome"] == "YES" and buys[1]["price"] == "0.62000000"
    assert buys[1]["sector_match"] == "经济/Fed"  # 契合其擅长板块
    assert buys[0]["sector_match"] is None  # 文化/电影不是 MysticFind 的强项
    assert w["open_positions"][0]["market_id"] == "mFed"
    assert w["open_positions"][0]["outcome"] == "YES"
    # 尚未抓取的钱包返回空数据而不是伪造
    other = next(x for x in data["wallets"] if x["name"] == "hymolu")
    assert other["recent_buys"] == [] and other["open_positions"] == []


def test_reference_overview_falls_back_to_trade_raw_title_and_outcome(session, clock, config):
    import json
    from app.services.smart_money_reference import REFERENCE_WALLETS, build_reference_overview

    addr = next(w for w in REFERENCE_WALLETS if w["name"] == "seal7")["address"]
    ts = "2026-12-19T00:00:00.000Z"
    session.add(Wallet(address=addr, first_seen_at=ts, last_seen_at=ts, source="REFERENCE_WATCHLIST",
                       is_candidate=0, updated_at=ts, created_at=ts))
    session.add(WalletTrade(
        wallet_address=addr, source_trade_id="tr-raw", market_id="0xnotinlocal", token_id="tUnknown",
        side="BUY", price="0.40000000", size="10.00000000", notional="4.00000000",
        traded_at="2026-12-19T05:00:00.000Z", created_at=ts,
        raw_json=json.dumps({"title": "Will X win the election?", "outcome": "No"})))
    session.flush()
    data = build_reference_overview(session, clock)
    w = next(x for x in data["wallets"] if x["name"] == "seal7")
    b = w["recent_buys"][0]
    assert b["question"] == "Will X win the election?"
    assert b["outcome"] == "NO" and b["market_id"] == "0xnotinlocal"
