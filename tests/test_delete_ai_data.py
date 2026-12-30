from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

TOKEN = "test-token"
H = {"X-Access-Token": TOKEN}


@pytest.fixture
def client(tmp_path, clock, fake_public):
    settings = Settings(
        UI_ACCESS_TOKEN=TOKEN, DB_PATH=str(tmp_path / "delete_ai.db"),
        SCHEDULER_ENABLED=False, ARCHIVE_ENABLED=False,
    )
    app = create_app(settings=settings, clock=clock, public=fake_public,
                     run_migrations=False, enable_scheduler=False)
    with TestClient(app) as c:
        ctx = app.state.ctx
        with ctx.new_session() as s:
            from app.models import Market, MarketToken

            ts = "2026-12-19T12:00:00.000Z"
            s.add(Market(id="m1", question="Q?", slug="m1", category="politics", neg_risk=0,
                         tick_size="0.01", min_order_size="5", rules_text="r", status="OPEN",
                         is_archived=0, updated_at=ts, created_at=ts))
            s.flush()
            s.add(MarketToken(token_id="T-YES", market_id="m1", outcome="YES", outcome_index=0, created_at=ts))
            s.add(MarketToken(token_id="T-NO", market_id="m1", outcome="NO", outcome_index=1, created_at=ts))
            s.commit()
        yield c


def _seed_prediction(s, pid="p1", with_score=True):
    from app.models import Prediction, PredictionScore

    ts = "2026-12-19T12:00:00.000Z"
    s.add(Prediction(
        id=pid, market_id="m1", outcome_side="YES", prediction_type="EVENT_PROBABILITY",
        provider="deepseek", model_name="deepseek-flash", role="primary",
        prompt_version="v2", probability_yes="0.70000000", confidence="MEDIUM",
        rationale="r", sources_json="[]", rule_ambiguity_json="[]", payload_json="{}",
        status="PENDING", created_at=ts,
    ))
    s.flush()
    if with_score:
        s.add(PredictionScore(prediction_id=pid, resolved_outcome=1, brier="0.09",
                              log_loss="0.36", scored_at=ts))


def test_delete_predictions_requires_token_and_removes_scores(client):
    ctx = client.app.state.ctx
    with ctx.new_session() as s:
        _seed_prediction(s, "p1")
        _seed_prediction(s, "p2")
        _seed_prediction(s, "p3")
        s.commit()
    # 无口令拒绝
    r = client.delete("/api/predictions/p1")
    assert r.status_code == 401
    ctx.scan_cache = {"generated_at": "test"}
    r = client.delete("/api/predictions/p1", headers=H)
    assert r.status_code == 200 and r.json()["data"]["deleted"] == "p1"
    assert client.get("/api/scan").json()["data"] is None
    with ctx.new_session() as s:
        from app.models import Prediction, PredictionScore

        assert s.get(Prediction, "p1") is None and s.get(PredictionScore, "p1") is None
        assert s.get(Prediction, "p2") is not None
    r = client.delete("/api/predictions", headers=H)
    assert r.status_code == 200 and r.json()["data"]["deleted"] == 2
    with ctx.new_session() as s:
        assert s.query(Prediction).count() == 0
        assert s.query(PredictionScore).count() == 0
    assert client.delete("/api/predictions/not-exist", headers=H).status_code == 404


def test_recommendation_consensus_counts_latest_per_model(client):
    from app.models import Prediction

    with client.app.state.ctx.new_session() as s:
        _seed_prediction(s, "p1", with_score=False)
        _seed_prediction(s, "p2", with_score=False)
        s.get(Prediction, "p1").probability_yes = "0.90"
        s.get(Prediction, "p2").created_at = "2026-12-19T13:00:00.000Z"
        s.commit()
    rows = client.get("/api/predictions/recommendations").json()["data"]
    assert len(rows) == 1 and rows[0]["probability_yes"] == "0.70000000"
    assert rows[0]["recommendation"]["consensus_type"] == "SINGLE"
    assert len(client.get("/api/predictions").json()["data"]) == 2


def test_scan_read_and_clear_never_generate_results(client, monkeypatch):
    from app.services.scan import ScanService

    calls = []
    monkeypatch.setattr(ScanService, "run_scan", lambda *a, **k: calls.append(True) or {"evaluated_markets": 2})
    assert client.get("/api/scan").json()["data"] is None
    assert client.post("/api/scan/run", headers=H, json={}).json()["data"]["evaluated_markets"] == 2
    assert client.delete("/api/scan").status_code == 401
    assert client.delete("/api/scan", headers=H).json()["data"]["deleted"] == 1
    assert client.get("/api/scan").json()["data"] is None and len(calls) == 1


def test_ai_clear_and_latest_judgment_preserve_execution_trace(client):
    from app.models import AiTradePlan, AiTradeDecision

    acc = client.post("/api/ai-trading/authorize", headers=H, json={}).json()["data"]["account"]
    with client.app.state.ctx.new_session() as s:
        for pid, status, stamp in [("older", "EXECUTED", "12"), ("newer", "NO_TRADE", "13")]:
            ts = f"2026-12-19T{stamp}:00:00Z"
            s.add(AiTradePlan(id=pid, account_id=acc["id"], market_id="m1", status=status, created_at=ts,
                              plan_json=json.dumps({"_prompt_version": "hot_direction_v2", "favored_outcome": "NO"})))
        for kind in ("NO_OPPORTUNITY", "ENTRY_FILLED"):
            s.add(AiTradeDecision(id=kind, account_id=acc["id"], ts=ts, created_at=ts,
                                  decision_type=kind, message=kind))
        s.commit()
    get = lambda: client.get("/api/ai-trading").json()["data"]
    assert [p["id"] for p in get()["plans"]] == ["newer"]
    assert client.delete("/api/ai-trading/judgments/m1").status_code == 401
    assert client.delete("/api/ai-trading/judgments/m1", headers=H).json()["data"]["deleted"] == 2
    assert get()["plans"] == []
    assert client.delete("/api/ai-trading/decisions", headers=H).json()["data"]["deleted"] == 1
    data = get()
    assert data["scorecard"]["no_trade_count"] == 1
    assert "ENTRY_FILLED" in {d["type"] for d in data["decisions"]}
    assert "NO_OPPORTUNITY" not in {d["type"] for d in data["decisions"]}
    with client.app.state.ctx.new_session() as s:
        assert s.get(AiTradePlan, "older").status == "EXECUTED"


def test_alert_cleanup_keeps_warnings_unread_and_dedupe(client):
    from app.services.audit import AuditService

    ctx = client.app.state.ctx
    with ctx.new_session() as s:
        audit = AuditService(s, ctx.clock)
        info = audit.alert("DAILY_SUMMARY", "INFO", "daily", "daily", "daily")
        warning = audit.alert("BUDGET_WARN", "WARN", "warning", "warning", "warning")
        unread = audit.alert("DAILY_SUMMARY", "INFO", "unread", "unread", "unread")
        ids = [a.id for a in (info, warning, unread)]
        s.commit()
    for aid in ids[:2]:
        assert client.post(f"/api/alerts/{aid}/read", headers=H).status_code == 200
    assert client.delete("/api/alerts/read", headers=H).json()["data"]["deleted"] == 1
    assert {a["id"] for a in client.get("/api/alerts").json()["data"]} == set(ids[1:])
    with ctx.new_session() as s:
        assert AuditService(s, ctx.clock).alert("DAILY_SUMMARY", "INFO", "daily", "daily", "daily").id == ids[0]


def test_delete_smart_money_wallet_and_clear_all(client):
    ctx = client.app.state.ctx
    ts = "2026-12-19T12:00:00.000Z"
    with ctx.new_session() as s:
        from app.models import (
            SmartMoneySignal, Wallet, WalletPosition, WalletProfile, WalletTrade,
        )

        for a in ("0xaaa", "0xbbb"):
            s.add(Wallet(address=a, first_seen_at=ts, last_seen_at=ts, source="MANUAL",
                         is_candidate=1, updated_at=ts, created_at=ts))
            s.add(WalletProfile(address=a, computed_at=ts, sample_status="OK",
                                metrics_json="{}", params_hash="h", created_at=ts))
        s.flush()
        s.add(WalletTrade(wallet_address="0xaaa", source_trade_id="t1", side="BUY",
                          price="0.5", size="10", notional="5", traded_at=ts, created_at=ts))
        s.add(WalletPosition(wallet_address="0xaaa", token_id="T-YES", qty="10",
                             status="OPEN", snapshot_at=ts, created_at=ts))
        s.add(SmartMoneySignal(signal_type="NEW_POSITION", wallet_address="0xaaa",
                               market_id="m1", token_id="T-YES", side="BUY",
                               detected_at=ts, created_at=ts))
        s.add(SmartMoneySignal(signal_type="CONSENSUS", wallet_address=None,
                               market_id="m1", token_id="T-YES", side="BUY",
                               detected_at=ts, created_at=ts))
        s.commit()
    assert client.delete("/api/smart-money/0xaaa").status_code == 401
    r = client.delete("/api/smart-money/0xaaa", headers=H)
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["deleted"] == "0xaaa" and d["trades"] == 1 and d["positions"] == 1 and d["signals"] == 1
    with ctx.new_session() as s:
        from app.models import SmartMoneySignal, Wallet, WalletPosition, WalletProfile, WalletTrade

        assert s.get(Wallet, "0xaaa") is None and s.get(WalletProfile, "0xaaa") is None
        assert s.get(Wallet, "0xbbb") is not None
        assert s.query(WalletTrade).filter_by(wallet_address="0xaaa").count() == 0
        assert s.query(WalletPosition).filter_by(wallet_address="0xaaa").count() == 0
        # 共识信号没有钱包归属，单钱包删除后仍保留
        assert s.query(SmartMoneySignal).filter(SmartMoneySignal.signal_type == "CONSENSUS").count() == 1
    r = client.delete("/api/smart-money", headers=H)
    assert r.status_code == 200
    counts = r.json()["data"]
    assert counts["wallets"] == 1 and counts["profiles"] == 1 and counts["signals"] == 1
    with ctx.new_session() as s:
        for model in (Wallet, WalletProfile, WalletTrade, WalletPosition, SmartMoneySignal):
            assert s.query(model).count() == 0
    assert client.delete("/api/smart-money/0xnotexist", headers=H).status_code == 404


def test_delete_strategy_signals_and_backtest_runs(client):
    ctx = client.app.state.ctx
    ts = "2026-12-19T12:00:00.000Z"
    with ctx.new_session() as s:
        from app.models import BacktestRun, StrategySignal

        for sid in ("s1", "s2", "s3"):
            s.add(StrategySignal(
                id=sid, strategy_id="ai_probability_edge", strategy_version="v1",
                market_id="m1", token_id="T-YES", side="BUY", signal_time=ts,
                ref_price="0.50000000", factors_json="{}", status="NEW", created_at=ts,
            ))
        for rid in ("b1", "b2"):
            s.add(BacktestRun(
                id=rid, strategy_id="ai_probability_edge", strategy_version="v1",
                params_json="{}", assumptions_json=json.dumps({"data_coverage": {"strict_entries": 1}}),
                metrics_json=json.dumps({"samples": 1, "sample_status": "INSUFFICIENT_SAMPLE",
                                         "net_pnl": "1.00000000"}),
                status="SUCCESS", created_at=ts, finished_at=ts,
            ))
        s.commit()
    assert client.delete("/api/strategies/signals/s1").status_code == 401
    r = client.delete("/api/strategies/signals/s1", headers=H)
    assert r.status_code == 200 and r.json()["data"]["deleted"] == "s1"
    r = client.delete("/api/strategies/signals", headers=H)
    assert r.status_code == 200 and r.json()["data"]["deleted"] == 2
    with ctx.new_session() as s:
        from app.models import StrategySignal

        assert s.query(StrategySignal).count() == 0

    r = client.get("/api/backtests")
    assert r.status_code == 200
    rows = r.json()["data"]
    assert len(rows) == 2 and rows[0]["id"] in ("b1", "b2")
    assert rows[0]["strict_entries"] == 1
    assert client.delete("/api/backtests/b1").status_code == 401
    assert client.delete("/api/backtests/b1", headers=H).status_code == 200
    assert client.delete("/api/backtests/not-exist", headers=H).status_code == 404
    r = client.delete("/api/backtests", headers=H)
    assert r.status_code == 200 and r.json()["data"]["deleted"] == 1
    with ctx.new_session() as s:
        from app.models import BacktestRun

        assert s.query(BacktestRun).count() == 0
