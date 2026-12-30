import json
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.adapters.polymarket_public import BookLevel, OrderBookDTO
from app.config import Settings
from app.models import (
    Market, MarketSnapshot, MarketToken, Order, PositionLot, Prediction, RealizedTrade,
    SmartMoneySignal, StrategySignal, Trade, Wallet,
)
from app.services.backtest import BacktestService, run_backtest, walk_forward
from app.services.cash_ledger import CashLedgerService
from app.services.market import MarketService
from app.services.orders import OrderService
from app.services.scan import ScanService, evaluate_market
from app.services.strategies import StrategyService
from tests.conftest import make_book


def _mk_market(session, mid, question="Q", end="2027-01-01T00:00:00.000Z", fee_rate="0.01000000"):
    ts = "2026-12-19T12:00:00.000Z"
    m = Market(id=mid, question=question, question_zh=question, slug=mid, category="politics",
               neg_risk=0, tick_size="0.01", min_order_size="5", end_date_utc=end,
               rules_text="rules", fees_enabled=1, fee_rate=fee_rate, status="OPEN",
               is_archived=0, updated_at=ts, created_at=ts)
    session.add(m)
    session.flush()
    session.add(MarketToken(token_id=f"{mid}-YES", market_id=mid, outcome="YES", outcome_index=0, created_at=ts))
    session.add(MarketToken(token_id=f"{mid}-NO", market_id=mid, outcome="NO", outcome_index=1, created_at=ts))
    session.flush()
    return m


def _book(asks=(("0.50", "1000"),), bids=(("0.49", "1000"),), ts=None):
    from datetime import datetime, timezone

    t = ts or datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)
    b = make_book(t, asks=list(asks), bids=list(bids), token_id="x")
    return b


# ---------------- 扫描 ----------------
def test_evaluate_market_scoring_and_hard_filters(session, clock, config, market):
    token = session.get(MarketToken, "TOK-YES")
    now_ms = int(clock.now().timestamp() * 1000)
    book = OrderBookDTO(token_id="TOK-YES", ts_ms=now_ms,
                        bids=[BookLevel(Decimal("0.49"), Decimal("1000"))],
                        asks=[BookLevel(Decimal("0.50"), Decimal("1000"))],
                        best_bid=Decimal("0.49"), best_ask=Decimal("0.50"), spread=Decimal("0.01"))
    r = evaluate_market(market=market, token=token, book=book, config=config, now=clock.now(),
                        fee_rate=Decimal("0.01"), model_probability=Decimal("0.70"))
    assert r["included"] is True, r["failed_filters"]
    assert r["status"] == "REVIEWABLE"
    assert r["inputs"]["book_source"] == "LIVE" and r["inputs"]["book_is_live"] is True
    assert set(r["factors"]) == {"net_edge", "spread", "liquidity", "time_to_resolution",
                                 "rules_clarity", "capital_efficiency", "exit_difficulty"}
    inp = r["inputs"]
    assert inp["p_exec"] == "0.50000000"
    assert inp["net_edge"] == "0.19750000"
    assert inp["fee_per_share"] == "0.00250000"
    assert Decimal(r["total_score"]) > 0
    # 确定性
    r2 = evaluate_market(market=market, token=token, book=book, config=config, now=clock.now(),
                         fee_rate=Decimal("0.01"), model_probability=Decimal("0.70"))
    assert r2["total_score"] == r["total_score"]

    def fails(**kw):
        res = evaluate_market(market=kw.get("m", market), token=token, book=kw.get("b", book),
                              config=config, now=clock.now(), fee_rate=Decimal("0.01"),
                              model_probability=kw.get("p", Decimal("0.70")),
                              rules_clarity=kw.get("c"))
        return res["failed_filters"]

    assert "NET_EDGE_TOO_LOW" in fails(p=Decimal("0.52"))
    assert "NO_MODEL_PROBABILITY" in fails(p=None)
    assert "RULES_UNCLEAR" in fails(c=Decimal("0.1"))
    config.set("scan_max_spread", "0.005", "test")
    assert "SPREAD_TOO_WIDE" in fails()
    config.set("scan_max_spread", "0.05", "test")
    config.set("scan_min_depth", "5000", "test")
    assert "BUY_DEPTH_TOO_LOW" in fails()
    config.set("scan_min_depth", "100", "test")
    config.set("scan_max_days", "3", "test")
    assert "TIME_TOO_FAR" in fails()
    config.set("scan_max_days", "30", "test")
    config.set("scan_min_hours", "100000", "test")
    assert "TIME_TOO_SOON" in fails()
    config.set("scan_min_hours", 6, "test")
    # 权重修改只改配置即可生效
    config.set("scan_weights_json", {"net_edge": "1"}, "test")
    r_new = evaluate_market(market=market, token=token, book=book, config=config, now=clock.now(),
                            fee_rate=Decimal("0.01"), model_probability=Decimal("0.70"))
    assert r_new["total_score"] != r["total_score"]


def test_scan_no_bid_not_reviewable_and_no_full_exit_score(session, clock, config, market):
    token = session.get(MarketToken, "TOK-YES")
    now_ms = int(clock.now().timestamp() * 1000)
    # 有卖盘无买盘：不能卖出，不能进可复核，也不能拿退出因子满分
    book = OrderBookDTO(token_id="TOK-YES", ts_ms=now_ms,
                        bids=[], asks=[BookLevel(Decimal("0.50"), Decimal("1000"))],
                        best_bid=None, best_ask=Decimal("0.50"), spread=None)
    r = evaluate_market(market=market, token=token, book=book, config=config, now=clock.now(),
                        fee_rate=Decimal("0.01"), model_probability=Decimal("0.70"))
    assert r["included"] is False and r["status"] == "WATCH"
    assert "SELL_DEPTH_TOO_LOW" in r["failed_filters"]
    assert r["factors"] == {} and Decimal(r["total_score"]) == 0
    assert r["inputs"]["exit_slippage"] is None
    # 买盘存在但深度不足（< scan_min_depth / size）
    book_thin = OrderBookDTO(token_id="TOK-YES", ts_ms=now_ms,
                             bids=[BookLevel(Decimal("0.49"), Decimal("10"))],
                             asks=[BookLevel(Decimal("0.50"), Decimal("1000"))],
                             best_bid=Decimal("0.49"), best_ask=Decimal("0.50"),
                             spread=Decimal("0.01"))
    r2 = evaluate_market(market=market, token=token, book=book_thin, config=config, now=clock.now(),
                         fee_rate=Decimal("0.01"), model_probability=Decimal("0.70"))
    assert r2["status"] == "WATCH" and "SELL_DEPTH_TOO_LOW" in r2["failed_filters"]
    assert r2["factors"] == {}


def test_scan_stale_and_snapshot_books_are_watch(session, clock, config, market):
    token = session.get(MarketToken, "TOK-YES")
    now_ms = int(clock.now().timestamp() * 1000)

    def fresh(ts_ms, source):
        return OrderBookDTO(token_id="TOK-YES", ts_ms=ts_ms, source=source,
                            bids=[BookLevel(Decimal("0.49"), Decimal("1000"))],
                            asks=[BookLevel(Decimal("0.50"), Decimal("1000"))],
                            best_bid=Decimal("0.49"), best_ask=Decimal("0.50"), spread=Decimal("0.01"))

    stale = evaluate_market(market=market, token=token, book=fresh(now_ms - 60000, "LIVE"),
                             config=config, now=clock.now(), fee_rate=Decimal("0.01"),
                             model_probability=Decimal("0.70"))
    assert stale["status"] == "WATCH" and "BOOK_STALE" in stale["failed_filters"]
    assert stale["included"] is False
    snap = evaluate_market(market=market, token=token, book=fresh(now_ms, "SNAPSHOT"),
                           config=config, now=clock.now(), fee_rate=Decimal("0.01"),
                           model_probability=Decimal("0.70"))
    assert snap["status"] == "WATCH" and "BOOK_SOURCE_HISTORICAL" in snap["failed_filters"]
    assert snap["included"] is False and snap["inputs"]["book_is_live"] is False


def test_scan_filters_before_limit_and_orders_by_end_date(session, clock, config, market):
    # scan_max_markets=1；类别排除的体育市场更早到期，但必须先过滤类别再取样
    ts = "2026-12-19T12:00:00.000Z"
    sport = Market(id="sport1", question="Sports?", slug="sport1", category="sports",
                   neg_risk=0, tick_size="0.01", min_order_size="5",
                   end_date_utc="2026-12-20T00:00:00.000Z", rules_text="r", status="OPEN",
                   is_archived=0, updated_at=ts, created_at=ts)
    early = Market(id="early1", question="Earlier eligible?", slug="early1", category="politics",
                   neg_risk=0, tick_size="0.01", min_order_size="5",
                   end_date_utc="2026-12-21T00:00:00.000Z", rules_text="r", status="OPEN",
                   is_archived=0, updated_at=ts, created_at=ts)
    session.add_all([sport, early])
    session.flush()
    for mid in ("sport1", "early1"):
        session.add(MarketToken(token_id=f"{mid}-YES", market_id=mid, outcome="YES", outcome_index=0, created_at=ts))
        session.add(MarketToken(token_id=f"{mid}-NO", market_id=mid, outcome="NO", outcome_index=1, created_at=ts))
    session.flush()
    config.set("scan_max_markets", 1, "test")
    now_ms = int(clock.now().timestamp() * 1000)

    def provider(m, t):
        return OrderBookDTO(token_id=t.token_id, ts_ms=now_ms,
                            bids=[BookLevel(Decimal("0.49"), Decimal("1000"))],
                            asks=[BookLevel(Decimal("0.50"), Decimal("1000"))],
                            best_bid=Decimal("0.49"), best_ask=Decimal("0.50"), spread=Decimal("0.01"))
    svc = ScanService(session, Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:"), config,
                      None, clock, book_provider=provider)
    res = svc.run_scan()
    assert res["scope"]["excluded_by_category"] >= 1
    assert res["scope"]["selected_markets"] == 1
    evaluated_ids = {it["inputs"]["market_id"] for it in res["all_items"]}
    assert evaluated_ids == {"early1"}
    # 市场自身（2027 到期）没有选入，因为 limit=1 且 early1 更早到期
    assert market.id not in evaluated_ids


def test_scan_evaluates_no_side_with_its_own_book(session, clock, config, market):
    m = _mk_market(session, "mno", question="NO side opportunity?")
    ts = "2026-12-19T11:00:00.000Z"
    session.add(Prediction(
        market_id=m.id, outcome_side="YES", prediction_type="EVENT_PROBABILITY",
        provider="deepseek", model_name="deepseek-flash", prompt_version="v2",
        probability_yes="0.30000000", confidence="MEDIUM", rationale="r",
        sources_json="[]", rule_ambiguity_json="[]",
        payload_json=json.dumps({"rules_clarity": "0.80000000"}), status="PENDING", created_at=ts,
    ))
    session.flush()
    now_ms = int(clock.now().timestamp() * 1000)

    def provider(mk, tok):
        if tok.outcome == "NO":
            bid, ask = Decimal("0.39"), Decimal("0.40")  # NO 自己的盘口，不是 1 - YES
        else:
            bid, ask = Decimal("0.49"), Decimal("0.50")
        return OrderBookDTO(token_id=tok.token_id, ts_ms=now_ms,
                            bids=[BookLevel(bid, Decimal("1000"))],
                            asks=[BookLevel(ask, Decimal("1000"))],
                            best_bid=bid, best_ask=ask, spread=ask - bid)
    svc = ScanService(session, Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:"), config,
                      None, clock, book_provider=provider)
    res = svc.run_scan()
    no_item = next(it for it in res["all_items"] if it["inputs"]["market_id"] == m.id and it["inputs"]["outcome"] == "NO")
    yes_item = next(it for it in res["all_items"] if it["inputs"]["market_id"] == m.id and it["inputs"]["outcome"] == "YES")
    assert no_item["status"] == "REVIEWABLE" and no_item["included"] is True
    assert no_item["inputs"]["p_exec"] == "0.40000000"
    assert Decimal(no_item["inputs"]["model_probability"]) == Decimal("0.70")
    assert Decimal(no_item["inputs"]["net_edge"]) > Decimal("0.25")
    assert yes_item["status"] == "EXCLUDED" and "NET_EDGE_TOO_LOW" in yes_item["failed_filters"]
    assert any(it["inputs"]["outcome"] == "NO" for it in res["items"])


def test_scan_service_python_only_and_llm_enrichment(session, clock, config, market, fake_public):
    m2 = _mk_market(session, "m2", question="Second market?")
    ts = "2026-12-19T11:00:00.000Z"
    session.add(Prediction(
        market_id=market.id, outcome_side="YES", prediction_type="EVENT_PROBABILITY",
        provider="deepseek", model_name="deepseek-flash", prompt_version="v1",
        probability_yes="0.70000000", confidence="MEDIUM", rationale="r",
        sources_json="[]", rule_ambiguity_json="[]",
        payload_json=json.dumps({"rules_clarity": "0.80000000"}), status="PENDING", created_at=ts,
    ))
    session.flush()
    now_ms = int(clock.now().timestamp() * 1000)
    calls = {"n": 0}

    class FakePredSvc:
        def predict_one(self, market_id, *, role="primary", manual=True):
            calls["n"] += 1
            return {"id": "pred-m2", "probability_yes": "0.90", "payload": {"rules_clarity": "0.9"}}

    def provider(m, t):
        return OrderBookDTO(token_id=t.token_id, ts_ms=now_ms,
                            bids=[BookLevel(Decimal("0.49"), Decimal("1000"))],
                            asks=[BookLevel(Decimal("0.50"), Decimal("1000"))],
                            best_bid=Decimal("0.49"), best_ask=Decimal("0.50"), spread=Decimal("0.01"))

    svc = ScanService(session, Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:"), config,
                      None, clock, prediction_service=FakePredSvc(), book_provider=provider)
    res = svc.run_scan(enrich_llm=False)
    assert res["llm_calls"] == 0 and calls["n"] == 0  # 初筛不产生任何 LLM 调用
    assert res["included_count"] == 1
    assert res["watch_count"] == 2  # m2 的 YES/NO 都没有预测
    assert res["items"][0]["inputs"]["market_id"] == market.id
    assert res["scope"]["label"].startswith("本地市场扫描") and res["scope"]["is_full_market"] is False
    m2_items = [it for it in res["all_items"] if it["inputs"]["market_id"] == m2.id]
    assert len(m2_items) == 2 and all("NO_MODEL_PROBABILITY" in it["failed_filters"] for it in m2_items)
    assert all(it["status"] == "WATCH" and it["next_action"] == "PREDICT" for it in m2_items)

    # 仅重点候选（只差模型概率）才触发 primary LLM，且同一市场 YES/NO 只调用一次
    res2 = svc.run_scan(enrich_llm=True)
    assert res2["llm_calls"] == 1 and calls["n"] == 1
    ids = {it["inputs"]["market_id"] for it in res2["items"]}
    assert ids == {market.id, m2.id}
    m2_yes = next(it for it in res2["items"] if it["inputs"]["market_id"] == m2.id)
    assert m2_yes["inputs"]["outcome"] == "YES"


# ---------------- 策略 ----------------
def test_strategy_signals_generation_and_dedupe(session, clock, config, market):
    ts = "2026-12-19T11:00:00.000Z"
    session.add(Prediction(
        market_id=market.id, outcome_side="YES", prediction_type="EVENT_PROBABILITY",
        provider="deepseek", model_name="deepseek-flash", prompt_version="v1",
        probability_yes="0.80000000", confidence="HIGH", rationale="r", sources_json="[]",
        rule_ambiguity_json="[]", payload_json="{}", market_price_at_prediction="0.50000000",
        status="PENDING", created_at=ts,
    ))
    session.add(MarketSnapshot(
        market_id=market.id, token_id="TOK-YES", ts="2026-12-19T11:30:00.000Z",
        midpoint="0.50000000", created_at="2026-12-19T11:30:00.000Z",
    ))
    # 候选钱包 + 信号 + 共识信号
    session.add(Wallet(address="0xw1", first_seen_at=ts, last_seen_at=ts, source="MANUAL",
                       is_candidate=1, updated_at=ts, created_at=ts))
    session.add(SmartMoneySignal(
        signal_type="NEW_POSITION", wallet_address="0xw1", market_id=market.id,
        token_id="TOK-YES", side="BUY", details_json='{"price":"0.5"}',
        detected_at="2026-12-19T11:40:00.000Z", created_at=ts,
    ))
    session.add(SmartMoneySignal(
        signal_type="CONSENSUS", wallet_address=None, market_id=market.id, token_id="TOK-YES",
        side="BUY", details_json='{"wallet_count":3,"wallets":["a","b","c"]}',
        detected_at="2026-12-19T11:45:00.000Z", created_at=ts,
    ))
    session.flush()
    svc = StrategyService(session, config, clock)
    r1 = svc.generate("ai_probability_edge")
    assert r1["generated"] == 1
    row = session.scalar(select(StrategySignal).where(StrategySignal.strategy_id == "ai_probability_edge"))
    assert row.side == "BUY" and row.token_id == "TOK-YES"
    assert row.model_probability == "0.80000000"
    assert Decimal(row.net_edge) > Decimal("0.2")
    factors = json.loads(row.factors_json)
    assert factors["params_hash"] and factors["prediction_id"]
    # 幂等（相同信号时间不重复生成）
    r1b = svc.generate("ai_probability_edge")
    assert r1b["generated"] == 0 and r1b["skipped_existing"] == 1
    r2 = svc.generate("smart_money_follow")
    assert r2["generated"] == 1
    r3 = svc.generate("group_consensus")
    assert r3["generated"] == 1
    # 策略只写 strategy_signals，不产生订单
    assert session.scalars(select(Order)).all() == []


# ---------------- 回测 ----------------
def test_backtest_no_lookahead_delay_fee_slippage_and_time_exit():
    sig = {"market_id": "m1", "token_id": "T1", "side": "BUY",
           "signal_time": "2026-12-19T10:00:00.000Z", "ref_price": "0.5"}
    series = {"T1": [
        ("2026-12-19T09:00:00.000Z", Decimal("0.10")),
        ("2026-12-19T10:00:00.000Z", Decimal("0.40")),  # 与信号同一时刻，不使用
        ("2026-12-19T10:01:00.000Z", Decimal("0.50")),  # 采用
        ("2026-12-19T12:00:00.000Z", Decimal("0.90")),
    ]}
    r = run_backtest([sig], series, {"T1": 1}, fee_rate=Decimal("0"), size=Decimal("10"),
                     min_trades=1)
    t = r["trades"][0]
    assert t["entry_price"] == "0.50000000"  # 不使用信号前或同刻价格
    assert t["pnl"] == "5.00000000" and r["samples"] == 1
    # 改变信号前价格、追加未来无关价格，不改变该笔盈亏
    series2 = {"T1": [("2026-12-19T09:00:00.000Z", Decimal("0.01"))] + series["T1"][1:] + [
        ("2026-12-19T15:00:00.000Z", Decimal("0.02"))]}
    r2 = run_backtest([sig], series2, {"T1": 1}, fee_rate=Decimal("0"), size=Decimal("10"),
                      min_trades=1)
    assert r2["trades"][0]["entry_price"] == "0.50000000"
    assert r2["trades"][0]["pnl"] == "5.00000000"
    # delay_sec=60：跳过 10:00:30 的价格，采用 10:01:05
    series_delay = {"T1": [
        ("2026-12-19T10:00:30.000Z", Decimal("0.45")),
        ("2026-12-19T10:01:05.000Z", Decimal("0.60")),
    ]}
    rd = run_backtest([sig], series_delay, {"T1": 1}, fee_rate=Decimal("0"), size=Decimal("10"),
                      delay_sec=60, min_trades=1)
    assert rd["trades"][0]["entry_price"] == "0.60000000"

    # 手续费 + 保守滑点模型
    rs = run_backtest([sig], series, {"T1": 1}, fee_rate=Decimal("0.01"), size=Decimal("100"),
                      slippage_model={"spread_per_share": "0.02", "depth_impact_per_100": "0.01"},
                      min_trades=1)
    ts = rs["trades"][0]
    assert ts["entry_price"] == "0.52000000"  # 0.50 + 0.02/2 + 0.01*(100/100)
    # cost = 100*0.52 + 100*0.01*0.52*0.48 = 52 + 0.2496 = 52.2496
    assert Decimal(ts["cost"]) == Decimal("52.24960000")
    assert Decimal(ts["pnl"]) == Decimal("47.75040000")
    assert rs["assumptions"]["slippage_model"]["spread_per_share"] == "0.02"
    assert rs["assumptions"]["no_lookahead"] is True

    # 定时退出
    rt = run_backtest([sig], series, {"T1": 1}, fee_rate=Decimal("0"), size=Decimal("10"),
                      exit_after_sec=3600, min_trades=1)
    tt = rt["trades"][0]
    assert tt["close_reason"] == "time_exit"
    assert tt["pnl"] == "4.00000000"  # entry 0.50 → exit 0.90（10:01+3600=11:01 后第一条是 12:00）→ (0.9-0.5)*10


def test_backtest_unresolved_and_insufficient_sample():
    sig = {"market_id": "m1", "token_id": "T1", "side": "BUY",
           "signal_time": "2026-12-19T10:00:00.000Z"}
    series = {"T1": [("2026-12-19T10:01:00.000Z", Decimal("0.5"))]}
    r = run_backtest([sig], series, {"T1": None}, min_trades=5)
    assert r["samples"] == 0 and r["skipped"]["unresolved"] == 1
    assert r["metrics"]["sample_status"] == "INSUFFICIENT_SAMPLE"
    r2 = run_backtest([sig], series, {"T1": 1}, min_trades=5, fee_rate=Decimal("0"))
    assert r2["metrics"]["sample_status"] == "INSUFFICIENT_SAMPLE"


def test_backtest_ref_price_fallback_separated_from_strict_metrics():
    sig_strict = {"market_id": "m1", "token_id": "T1", "side": "BUY",
                  "signal_time": "2026-12-19T10:00:00.000Z", "ref_price": "0.99"}
    sig_fallback = {"market_id": "m2", "token_id": "T2", "side": "BUY",
                    "signal_time": "2026-12-19T10:00:00.000Z", "ref_price": "0.40"}
    series = {
        "T1": [("2026-12-19T10:01:00.000Z", Decimal("0.50"))],  # 严格入场
        "T2": [("2026-12-19T09:00:00.000Z", Decimal("0.20"))],  # 只有信号前价格 → 参考价回退
    }
    r = run_backtest([sig_strict, sig_fallback], series, {"T1": 1, "T2": 1},
                     fee_rate=Decimal("0"), size=Decimal("10"), min_trades=1)
    # 严格结果只含 T1；T2 用参考价 0.40 模拟入场，只进入探索结果
    assert r["samples"] == 1 and r["strict_samples"] == 1 and r["ref_price_samples"] == 1
    assert len(r["trades"]) == 1 and r["trades"][0]["token_id"] == "T1"
    assert r["metrics"]["net_pnl"] == "5.00000000"
    assert len(r["exploratory_trades"]) == 1 and r["exploratory_trades"][0]["token_id"] == "T2"
    assert r["exploratory_trades"][0]["used_ref_price"] is True
    assert r["exploratory_metrics"]["samples"] == 1
    assert r["exploratory_metrics"]["net_pnl"] == "6.00000000"
    dc = r["data_coverage"]
    assert dc["strict_entries"] == 1 and dc["ref_price_fallbacks"] == 1
    assert dc["estimated_fill_ratio"] == "0.50000000"
    assert r["assumptions"]["used_ref_price_trades"] == 1
    assert r["assumptions"]["estimated_fill_ratio"] == "0.50000000"


def test_walk_forward_no_future_leakage():
    def sig(ts, token):
        return {"market_id": "m1", "token_id": token, "side": "BUY", "signal_time": ts}

    price_series = {
        "A": [
            ("2026-12-19T09:00:30.000Z", Decimal("0.5")),   # delay 0 → 0.5
            ("2026-12-19T09:01:05.000Z", Decimal("0.2")),   # delay 60 → 0.2（更优）
        ],
        "B": [
            ("2026-12-18T11:00:30.000Z", Decimal("0.5")),
            ("2026-12-18T11:01:05.000Z", Decimal("0.4")),
            ("2026-12-18T11:01:30.000Z", Decimal("0.3")),
        ],
    }
    signals = [
        sig("2026-12-19T09:00:00.000Z", "A"),
        sig("2026-12-19T09:00:10.000Z", "A"),
        sig("2026-12-18T11:00:00.000Z", "B"),
        sig("2026-12-18T11:00:10.000Z", "B"),
    ]
    # 按时间排序后：B,B,A,A；folds=2 → fold1 train = 前 2 条(B)，test=后 2 条(A)
    resolutions = {"A": 1, "B": 1}
    candidates = [{"delay_sec": 0, "fee_rate": Decimal("0")},
                  {"delay_sec": 60, "fee_rate": Decimal("0")}]
    wf1 = walk_forward(signals, price_series, resolutions, candidates, folds=2, min_trades=1)
    assert len(wf1["folds"]) == 1
    f1 = wf1["folds"][0]
    assert f1["train_signal_count"] == 2 and f1["test_signal_count"] == 2
    # 训练段 B：delay 60 入场 0.4 优于 delay 0 入场 0.5 → 选择 delay_sec=60
    assert f1["chosen_params"]["delay_sec"] == 60
    # 改动测试段（后续）A 的价格，不应影响 fold1 的参数选择（只用更早的 B 选参）
    price_series_changed = {**price_series, "A": [("2026-12-19T09:00:30.000Z", Decimal("0.99"))]}
    wf2 = walk_forward(signals, price_series_changed, resolutions, candidates, folds=2, min_trades=1)
    assert wf2["folds"][0]["chosen_params"] == f1["chosen_params"]


def test_backtest_service_persists_run(session, clock, config, settings, market):
    session.add(StrategySignal(
        strategy_id="ai_probability_edge", strategy_version="v1", market_id=market.id,
        token_id="TOK-YES", side="BUY", signal_time="2026-12-19T11:00:00.000Z",
        ref_price="0.50000000", net_edge="0.20000000", factors_json="{}", status="NEW",
        created_at="2026-12-19T11:00:00.000Z",
    ))
    ts = "2026-12-19T11:05:00.000Z"
    session.add(MarketSnapshot(market_id=market.id, token_id="TOK-YES", ts=ts,
                               midpoint="0.60000000", created_at=ts))
    market.status = "RESOLVED"
    market.resolved_outcome = "YES"
    session.flush()
    svc = BacktestService(session, settings, config, clock)
    out = svc.run("ai_probability_edge")
    assert out["run_id"] and out["status"] == "SUCCESS"
    assert out["samples"] == 1 and out["metrics"]["sample_status"] == "INSUFFICIENT_SAMPLE"
    assert out["assumptions"]["no_lookahead"] is True
    got = svc.get(out["run_id"])
    assert got["metrics"]["samples"] == 1 and got["assumptions"]["fee_rate"]


def test_paper_fill_writes_all_ledgers_and_never_live_orders(
    session, clock, settings, runtime, config, fake_public, market, paper_book
):
    runtime.mode = "PAPER"
    runtime.paper_book_id = paper_book.id
    config.set("max_single_order_usd", "100", "test")
    fake_public.books["TOK-YES"] = make_book(clock.now(), asks=[("0.50", "100")], bids=[("0.49", "100")],
                                             token_id="TOK-YES", best_bid="0.49", best_ask="0.50")
    svc = OrderService(session, settings, runtime, config, MarketService(session, fake_public, clock), clock)
    buy = svc.submit(book_id=paper_book.id, market_id=market.id, token_id="TOK-YES", side="BUY",
                     price="0.50", size="5", confirm=True, client_order_id="p-buy")
    assert buy.status == "FILLED" and buy.simulated == 1
    fake_public.books["TOK-YES"] = make_book(clock.now(), asks=[("0.52", "100")], bids=[("0.52", "100")],
                                             token_id="TOK-YES", best_bid="0.52", best_ask="0.52")
    sell = svc.submit(book_id=paper_book.id, market_id=market.id, token_id="TOK-YES", side="SELL",
                      price="0.52", size="5", confirm=True, client_order_id="p-sell",
                      reconfirm_deviation=True)
    assert sell.status == "FILLED" and sell.simulated == 1
    assert len(session.scalars(select(Trade)).all()) == 2
    assert all(t.simulated == 1 for t in session.scalars(select(Trade)).all())
    ledger = CashLedgerService(session, clock)
    types = [r.entry_type for r in ledger.ledger_rows(paper_book.id)]
    assert types == ["INITIAL_CAPITAL", "BUY_PRINCIPAL", "BUY_FEE", "SELL_PROCEEDS", "SELL_FEE"]
    lots = list(session.scalars(select(PositionLot)).all())
    assert len(lots) == 1 and Decimal(lots[0].qty_remaining) == 0
    rts = list(session.scalars(select(RealizedTrade)).all())
    assert len(rts) == 1 and rts[0].realized_pnl == "0.07502000"  # 2.6 - 2.5125（含买入费）- 0.01248（卖出费）
    # PAPER 运行期间不存在非模拟的真实订单
    assert session.scalars(select(Order).where(Order.simulated == 0)).all() == []


def test_evaluate_market_excludes_extreme_probability_below_1_5_or_above_98_5(session, clock, config, market):
    token = session.get(MarketToken, "TOK-YES")
    now_ms = int(clock.now().timestamp() * 1000)
    book = OrderBookDTO(token_id="TOK-YES", ts_ms=now_ms,
                        bids=[BookLevel(Decimal("0.49"), Decimal("1000"))],
                        asks=[BookLevel(Decimal("0.50"), Decimal("1000"))],
                        best_bid=Decimal("0.49"), best_ask=Decimal("0.50"), spread=Decimal("0.01"))

    def run(p):
        return evaluate_market(market=market, token=token, book=book, config=config,
                               now=clock.now(), fee_rate=Decimal("0.01"), model_probability=p)

    # 边界内（含 1.5% / 98.5%）不因概率被排除
    assert "PROBABILITY_TOO_EXTREME" not in run(Decimal("0.015"))["failed_filters"]
    assert "PROBABILITY_TOO_EXTREME" not in run(Decimal("0.985"))["failed_filters"]
    assert run(Decimal("0.985"))["status"] == "REVIEWABLE"
    # 小于 1.5% 或大于 98.5%：直接归入已排除，不进入候选
    for p in (Decimal("0.0149"), Decimal("0.0005"), Decimal("0.9851"), Decimal("0.999")):
        r = run(p)
        assert "PROBABILITY_TOO_EXTREME" in r["failed_filters"], p
        assert r["status"] == "EXCLUDED" and r["included"] is False, p
        assert r["factors"] == {} and Decimal(r["total_score"]) == 0
    # 缺失模型概率仍走“待观察”（不是极端概率）
    r_none = run(None)
    assert r_none["status"] == "WATCH" and "PROBABILITY_TOO_EXTREME" not in r_none["failed_filters"]
    # 阈值来自配置，可调整
    config.set("scan_min_probability", "0.05", "test")
    assert "PROBABILITY_TOO_EXTREME" in run(Decimal("0.03"))["failed_filters"]
    config.set("scan_min_probability", "0.015", "test")


def test_scan_market_decisions_give_one_actionable_buy_side(session, clock, config, market):
    m = _mk_market(session, "mdec", question="Which side to buy?")
    ts = "2026-12-19T11:00:00.000Z"
    session.add(Prediction(
        market_id=m.id, outcome_side="YES", prediction_type="EVENT_PROBABILITY",
        provider="deepseek", model_name="deepseek-flash", prompt_version="v2",
        probability_yes="0.30000000", confidence="MEDIUM", rationale="r",
        sources_json="[]", rule_ambiguity_json="[]",
        payload_json=json.dumps({"rules_clarity": "0.80000000"}), status="PENDING", created_at=ts,
    ))
    session.flush()
    now_ms = int(clock.now().timestamp() * 1000)

    def provider(mk, tok):
        if tok.outcome == "NO":
            bid, ask = Decimal("0.39"), Decimal("0.40")
        else:
            bid, ask = Decimal("0.49"), Decimal("0.50")
        return OrderBookDTO(token_id=tok.token_id, ts_ms=now_ms,
                            bids=[BookLevel(bid, Decimal("1000"))],
                            asks=[BookLevel(ask, Decimal("1000"))],
                            best_bid=bid, best_ask=ask, spread=ask - bid)
    svc = ScanService(session, Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:"), config,
                      None, clock, book_provider=provider)
    res = svc.run_scan()
    decs = [d for d in res["candidate_decisions"] if d["market_id"] == m.id]
    assert len(decs) == 1  # 一个市场只出一条可执行结论
    d = decs[0]
    assert d["status"] == "REVIEWABLE" and d["recommendation"] == "买 NO"
    assert d["outcome"] == "NO"
    assert d["item"]["inputs"]["token_id"] == "mdec-NO"
    assert d["item"]["inputs"]["p_exec"] == "0.40000000"
    assert Decimal(d["item"]["inputs"]["net_edge"]) > Decimal("0.25")
    # 另一边给出不推荐的原因，并且不会出现在候选里
    other = next(o for o in d["other_sides"] if o["outcome"] == "YES")
    assert other["status"] == "EXCLUDED" and "NET_EDGE_TOO_LOW" in other["failed_filters"]
    assert all(x["outcome"] == "NO" for x in res["candidate_decisions"] if x["market_id"] == m.id)


def test_scan_when_both_sides_pass_recommends_only_higher_edge_side(session, clock, config, market):
    m = _mk_market(session, "mboth", question="Both sides cheap?")
    ts = "2026-12-19T11:00:00.000Z"
    session.add(Prediction(
        market_id=m.id, outcome_side="YES", prediction_type="EVENT_PROBABILITY",
        provider="deepseek", model_name="deepseek-flash", prompt_version="v2",
        probability_yes="0.70000000", confidence="MEDIUM", rationale="r",
        sources_json="[]", rule_ambiguity_json="[]",
        payload_json=json.dumps({"rules_clarity": "0.80000000"}), status="PENDING", created_at=ts,
    ))
    session.flush()
    now_ms = int(clock.now().timestamp() * 1000)

    def provider(mk, tok):
        if tok.outcome == "NO":
            bid, ask = Decimal("0.14"), Decimal("0.15")
        else:
            bid, ask = Decimal("0.39"), Decimal("0.40")
        return OrderBookDTO(token_id=tok.token_id, ts_ms=now_ms,
                            bids=[BookLevel(bid, Decimal("1000"))],
                            asks=[BookLevel(ask, Decimal("1000"))],
                            best_bid=bid, best_ask=ask, spread=ask - bid)
    svc = ScanService(session, Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:"), config,
                      None, clock, book_provider=provider)
    res = svc.run_scan()
    decs = [d for d in res["candidate_decisions"] if d["market_id"] == m.id]
    assert len(decs) == 1
    d = decs[0]
    assert d["both_reviewable"] is True
    assert d["outcome"] == "YES" and d["recommendation"] == "买 YES"  # 优势更高的一边
    assert "只推荐" in (d.get("note") or "")


def test_scan_watch_decisions_are_one_row_per_market(session, clock, config, market):
    m2 = _mk_market(session, "mw", question="No prediction yet?")
    now_ms = int(clock.now().timestamp() * 1000)

    def provider(mk, tok):
        return OrderBookDTO(token_id=tok.token_id, ts_ms=now_ms,
                            bids=[BookLevel(Decimal("0.49"), Decimal("1000"))],
                            asks=[BookLevel(Decimal("0.50"), Decimal("1000"))],
                            best_bid=Decimal("0.49"), best_ask=Decimal("0.50"), spread=Decimal("0.01"))
    svc = ScanService(session, Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:"), config,
                      None, clock, book_provider=provider)
    res = svc.run_scan()
    wd = [d for d in res["watch_decisions"] if d["market_id"] == m2.id]
    assert len(wd) == 1
    assert wd[0]["status"] == "WATCH" and wd[0]["item"]["next_action"] == "PREDICT"
    assert len(wd[0]["other_sides"]) == 1


def test_scan_skips_expired_and_out_of_window_markets_before_limit(session, clock, config, market):
    ts = "2026-12-19T12:00:00.000Z"
    expired = Market(id="expired1", question="Already ended?", slug="expired1", category="politics",
                     neg_risk=0, tick_size="0.01", min_order_size="5",
                     end_date_utc="2026-12-19T12:00:00.000Z", rules_text="r", status="OPEN",
                     is_archived=0, updated_at=ts, created_at=ts)
    far = Market(id="far1", question="Too far?", slug="far1", category="politics",
                 neg_risk=0, tick_size="0.01", min_order_size="5",
                 end_date_utc="2027-03-01T00:00:00.000Z", rules_text="r", status="OPEN",
                 is_archived=0, updated_at=ts, created_at=ts)
    soon = Market(id="soon1", question="Valid soon?", slug="soon1", category="politics",
                  neg_risk=0, tick_size="0.01", min_order_size="5",
                  end_date_utc="2026-12-20T00:00:00.000Z", rules_text="r", status="OPEN",
                  is_archived=0, updated_at=ts, created_at=ts)
    session.add_all([expired, far, soon])
    session.flush()
    for mk in (expired, far, soon):
        session.add(MarketToken(token_id=f"{mk.id}-YES", market_id=mk.id, outcome="YES", outcome_index=0, created_at=ts))
        session.add(MarketToken(token_id=f"{mk.id}-NO", market_id=mk.id, outcome="NO", outcome_index=1, created_at=ts))
    session.flush()
    config.set("scan_max_markets", 1, "test")
    now_ms = int(clock.now().timestamp() * 1000)

    def provider(mk, tok):
        return OrderBookDTO(token_id=tok.token_id, ts_ms=now_ms,
                            bids=[BookLevel(Decimal("0.49"), Decimal("1000"))],
                            asks=[BookLevel(Decimal("0.50"), Decimal("1000"))],
                            best_bid=Decimal("0.49"), best_ask=Decimal("0.50"), spread=Decimal("0.01"))
    svc = ScanService(session, Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:"), config,
                      None, clock, book_provider=provider)
    res = svc.run_scan()
    evaluated = {d["market_id"] for d in res["watch_decisions"] + res["excluded_decisions"] + res["candidate_decisions"]}
    assert evaluated == {"soon1"}
    assert res["scope"]["excluded_by_time_window"] == 2
    assert res["scope"]["selected_markets"] == 1
