import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.clock import FixedClock
from app.config import Settings
from app.services.market import MarketService
from app.main import create_app
from tests.conftest import make_book

FIX = Path(__file__).parent / "fixtures" / "polymarket"
TOKEN = "test-token"


@pytest.fixture
def client(tmp_path, clock, fake_public):
    raw = json.loads((FIX / "gamma_market_sample.json").read_text(encoding="utf-8"))
    # 原始样例是 0.25% 的极端概率市场；API 用例改用 60% 的正常概率，避免被极端概率过滤隐藏
    raw = {**raw, "outcomePrices": '["0.60", "0.40"]'}
    fake_public.gamma_markets = [raw]
    tokens = json.loads(raw["clobTokenIds"])
    for tid in tokens:
        fake_public.books[tid] = make_book(clock.now(), token_id=tid,
                                           asks=[("0.50", "100")], bids=[("0.49", "100")],
                                           best_bid="0.49", best_ask="0.50")
    settings = Settings(
        UI_ACCESS_TOKEN=TOKEN, DB_PATH=str(tmp_path / "api.db"), SCHEDULER_ENABLED=False,
        ALLOW_LIVE_TRADING=False, A09_ORDER_IDENTITY_VERIFIED=False, LIVE_MANUAL_APPROVAL=False,
    )
    app = create_app(settings=settings, clock=clock, public=fake_public,
                     run_migrations=False, enable_scheduler=False)
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c, raw, tokens
    fake_public.books.clear()


def _h():
    return {"X-Access-Token": TOKEN}


def test_health_and_security_defaults(client):
    c, raw, tokens = client
    r = c.get("/api/health")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["trading_mode"] == "READ_ONLY"
    assert d["allow_live_trading"] is False
    assert d["kill_switch_engaged"] is False
    assert d["a09_verified"] is False


def test_markets_refresh_and_book(client):
    c, raw, tokens = client
    r = c.get("/api/markets", params={"refresh": "true", "limit": 20})
    assert r.status_code == 200
    rows = r.json()["data"]
    assert len(rows) == 1
    mid = rows[0]["id"]
    r2 = c.get(f"/api/markets/{mid}")
    assert r2.json()["data"]["tokens"][0]["token_id"] == tokens[0]
    r3 = c.get(f"/api/markets/{mid}/book")
    assert r3.status_code == 200
    assert r3.json()["data"]["best_ask"] == "0.50000000"
    assert r3.json()["data"]["source"] == "LIVE"


def test_book_labels_fallback_as_snapshot(client, fake_public, clock):
    c, raw, tokens = client
    assert c.get('/api/markets', params={'refresh': 'true'}).status_code == 200
    token = tokens[0]
    with c.app.state.ctx.new_session() as session:
        MarketService(session, clock=clock).save_book_snapshot(fake_public.books[token], '2026-12-19T00:00:00Z')
        session.commit()
    fake_public.books.pop(token)
    res = c.get(f'/api/markets/{raw["conditionId"]}/book', params={'token_id': token})
    assert res.status_code == 200
    assert res.json()['data']['source'] == 'SNAPSHOT'
    assert res.json()['data']['ts_ms'] == 1797638400000


def test_preview_distinguishes_limit_depth_and_sell_proceeds(client, fake_public, clock):
    c, raw, tokens = client
    c.get('/api/markets', params={'refresh': 'true'})
    tid = tokens[0]
    fake_public.books[tid] = make_book(clock.now(), token_id=tid,
                                       asks=[('0.50', '2'), ('0.53', '10')],
                                       bids=[('0.49', '3'), ('0.45', '10')])
    base = {'market_id': raw['conditionId'], 'token_id': tid, 'size': '5', 'order_type': 'GTC'}
    buy = c.post('/api/orders/preview', json={**base, 'side': 'BUY', 'price': '0.51'}).json()['data']
    assert buy['immediate_estimate']['fillable_qty'] == '2.00000000'
    assert buy['immediate_estimate']['amount'] == '1.00500000'
    assert buy['size_reference']['options'] == []  # 余额 5% 不足最小 5 股，不向上凑单
    assert c.post('/api/orders/preview', json={**base, 'side': 'BUY', 'price': '0.51',
                                              'live_sizing': True}).status_code == 409
    sell = c.post('/api/orders/preview', json={**base, 'side': 'SELL', 'price': '0.48'}).json()['data']
    assert sell['immediate_estimate']['fillable_qty'] == '3.00000000'
    assert sell['immediate_estimate']['amount'] == '1.46250300'
    fok = c.post('/api/orders/preview', json={**base, 'side': 'BUY', 'price': '0.51', 'order_type': 'FOK'}).json()['data']
    assert fok['immediate_estimate']['fillable_qty'] == '0.00000000'
    fake_public.books[tid].source = 'SNAPSHOT'
    stale = c.post('/api/orders/preview', json={**base, 'side': 'BUY', 'price': '0.51'}).json()['data']
    assert stale['immediate_estimate'] is None
    assert stale['size_reference'] is None


def test_buy_reference_uses_cash_budget_without_modifying_order(client, fake_public, clock):
    c, raw, tokens = client
    c.get('/api/markets', params={'refresh': 'true'})
    tid = tokens[0]
    fake_public.books[tid] = make_book(clock.now(), token_id=tid,
                                       asks=[('0.20', '100')], bids=[('0.19', '100')])
    body = {'market_id': raw['conditionId'], 'token_id': tid, 'size': '5', 'order_type': 'GTC',
            'side': 'BUY', 'price': '0.20'}
    res = c.post('/api/orders/preview', json=body).json()['data']
    option, = res['size_reference']['options']
    assert option['qty'] == '12.40000000'
    assert option['target_pct'] == '0.05000000'
    assert option['limit_cost'] == '2.49984000'
    assert res['size'] == '5.00000000'
    assert c.get('/api/orders').json()['data'] == []

    assert c.post('/api/mode/switch', json={'mode': 'PAPER'}, headers=_h()).status_code == 200
    buy = c.post('/api/orders', json={**body, 'size': '20', 'confirm': True}, headers=_h())
    assert buy.json()['data']['status'] == 'FILLED'
    sell = c.post('/api/orders/preview', json={**body, 'side': 'SELL', 'price': '0.19'}).json()['data']
    assert [o['qty'] for o in sell['size_reference']['options']] == [
        '5.00000000', '10.00000000', '20.00000000',
    ]


def test_position_check_requires_token_and_filters_without_order_writes(client, fake_public, monkeypatch):
    c, raw, tokens = client
    c.get('/api/markets', params={'refresh': 'true'})
    monkeypatch.setattr(c.app.state.ctx.settings, 'poly_funder_address', 'test-wallet')
    monkeypatch.setattr(fake_public, 'get_positions', lambda _: [
        {'token_id': tokens[0], 'condition_id': raw['conditionId'], 'current_size': '5', 'avg_price': '0.80'},
        {'token_id': tokens[1], 'condition_id': raw['conditionId'], 'redeemable': True},
    ], raising=False)
    url = '/api/account/live/position-check'
    assert c.get(url).status_code == 401
    out = c.get(url, params={'token_id': tokens[0]}, headers=_h()).json()['data']['positions']
    assert len(out) == 1 and out[0]['status'] == 'STOP_LOSS'
    assert out[0]['token_id'] == tokens[0]
    assert c.get('/api/orders').json()['data'] == []


def test_auth_required_for_mutations(client):
    c, raw, tokens = client
    r = c.post("/api/mode/switch", json={"mode": "PAPER"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "UNAUTHORIZED"
    r = c.put("/api/settings", json={"max_single_order_usd": "1"})
    assert r.status_code == 401


def test_paper_order_flow_and_readonly_guard(client):
    c, raw, tokens = client
    c.get("/api/markets", params={"refresh": "true", "limit": 20})
    mid = raw["conditionId"]
    body = {"market_id": mid, "token_id": tokens[0], "side": "BUY", "price": "0.50", "size": "5",
            "order_type": "GTC", "confirm": True, "client_order_id": "api-1"}
    # READ_ONLY 拒绝下单
    r = c.post("/api/orders", json=body, headers=_h())
    assert r.status_code == 403 and r.json()["error"]["code"] == "READ_ONLY_MODE"
    # 切到 PAPER
    r = c.post("/api/mode/switch", json={"mode": "PAPER"}, headers=_h())
    assert r.status_code == 200 and r.json()["data"]["trading_mode"] == "PAPER"
    # 预览
    p = c.post("/api/orders/preview", json={k: v for k, v in body.items() if k not in ("confirm", "client_order_id")})
    assert p.status_code == 200
    assert p.json()["data"]["p_exec"] == "0.50000000"
    # 下单
    r = c.post("/api/orders", json=body, headers=_h())
    assert r.status_code == 200, r.text
    od = r.json()["data"]
    assert od["status"] == "FILLED" and od["simulated"] is True
    # 幂等
    r2 = c.post("/api/orders", json=body, headers=_h())
    assert r2.json()["data"]["id"] == od["id"]
    # 持仓/账本/成交
    pos = c.get("/api/positions").json()["data"]
    assert len(pos) == 1 and pos[0]["qty"] == "5.00000000"
    cash = c.get("/api/cash").json()["data"]
    assert cash["cash_balance"] == "47.48750000"  # 50 - 2.5 - 0.0125
    trades = c.get("/api/trades").json()["data"]
    assert len(trades) == 1 and trades[0]["liquidity_role"] == "TAKER"
    ledger = c.get("/api/cash/ledger").json()["data"]
    assert [r["entry_type"] for r in ledger] == ["INITIAL_CAPITAL", "BUY_PRINCIPAL", "BUY_FEE"]


def test_kill_switch_blocks_new_orders(client):
    c, raw, tokens = client
    c.get("/api/markets", params={"refresh": "true", "limit": 20})
    c.post("/api/mode/switch", json={"mode": "PAPER"}, headers=_h())
    r = c.post("/api/kill-switch", json={"engaged": True, "reason": "test"}, headers=_h())
    assert r.json()["data"]["kill_switch_engaged"] is True
    body = {"market_id": raw["conditionId"], "token_id": tokens[0], "side": "BUY", "price": "0.50",
            "size": "5", "confirm": True, "client_order_id": "after-kill"}
    r = c.post("/api/orders", json=body, headers=_h())
    assert r.status_code == 422 and r.json()["error"]["code"] == "RISK_REJECTED"
    assert any(v["rule"] == "RK-02" for v in r.json()["error"]["details"]["violations"])
    c.post("/api/kill-switch", json={"engaged": False}, headers=_h())


def test_live_unlock_requires_a09_and_settings_update(client):
    c, raw, tokens = client
    r = c.post("/api/mode/unlock-live", json={"scope": "MANUAL", "confirm": True}, headers=_h())
    assert r.status_code in (403, 422)
    assert r.json()["error"]["code"] in ("LIVE_LOCKED", "ORDER_IDENTITY_UNVERIFIED")
    # 配置可改且写入历史
    r = c.put("/api/settings", json={"checklist_blocking": True, "max_single_order_usd": "2"}, headers=_h())
    assert r.status_code == 200
    d = c.get("/api/settings").json()["data"]
    assert d["checklist_blocking"] is True and d["max_single_order_usd"] == "2"


def test_no_withdraw_or_transfer_routes(client):
    c, raw, tokens = client
    app = c.app
    paths = [getattr(r, "path", "") for r in app.routes]
    assert not any(("withdraw" in p.lower() or "transfer" in p.lower()) for p in paths)


def test_markets_include_option_label_and_event_title(client):
    c, raw, tokens = client
    raw["groupItemTitle"] = "Gavin Newsom"
    raw["events"] = [{"id": "evt-x", "title": "Democratic Presidential Nominee 2028"}]
    c.app.state.ctx.public.gamma_markets = [raw]
    rows = c.get("/api/markets", params={"refresh": "true", "limit": 20}).json()["data"]
    assert rows[0]["option_label"] == "Gavin Newsom"
    assert rows[0]["event_title"] == "Democratic Presidential Nominee 2028"


def test_index_page_served(client):
    c, raw, tokens = client
    r = c.get("/")
    assert r.status_code == 200
    assert "Polymarket" in r.text


def test_smart_money_reference_route_not_shadowed_by_wallet_detail(client):
    c, raw, tokens = client
    r = c.get("/api/smart-money/reference")
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["snapshot_date"] == "2026-12-17"
    assert len(d["wallets"]) == 8
    assert any(w["name"] == "MysticFind" and "经济/Fed" in [s["label"] for s in w["sectors"]]
               for w in d["wallets"])


def test_market_groups_endpoint_returns_event_groups_with_hot_child(client):
    c, raw, tokens = client
    c.get("/api/markets", params={"refresh": "true", "limit": 20})
    r = c.get("/api/market-groups", params={"limit": 10})
    assert r.status_code == 200
    groups = r.json()["data"]
    assert isinstance(groups, list) and len(groups) >= 1
    g = groups[0]
    assert set(g) >= {"title", "is_group", "market_count", "hot_market", "markets"}
    assert isinstance(g["hot_market"], dict) and g["market_count"] >= 1
    assert "option_label_zh" in g["hot_market"] and "event_title_zh" in g["hot_market"]


def test_ai_trading_api_authorize_overview_pause(client):
    c, raw, tokens = client
    r0 = c.get("/api/ai-trading")
    assert r0.status_code == 200 and r0.json()["data"]["account"] is None
    assert c.post("/api/ai-trading/authorize", json={"budget_cap": "10", "max_loss_cap": "3", "days": 7}).status_code == 401
    r = c.post("/api/ai-trading/authorize", headers=_h(),
               json={"budget_cap": "10", "max_loss_cap": "3", "days": 7})
    assert r.status_code == 200
    d = r.json()["data"]
    assert d["account"]["mode"] == "PAPER" and d["account"]["status"] == "ACTIVE"
    assert d["scorecard"]["model_calls"] == 0
    r2 = c.post("/api/ai-trading/pause", headers=_h(), json={})
    assert r2.json()["data"]["account"]["status"] == "PAUSED"
    r3 = c.post("/api/ai-trading/exits", headers=_h(), json={})
    assert r3.status_code == 200 and "exits" in r3.json()["data"]
    assert r3.json()["data"]["exit_watch"]["status"] == "DISABLED"
    assert c.put("/api/settings", headers=_h(), json={"ai_exit_watch_enabled": "false"}).status_code == 422
    assert c.put("/api/settings", headers=_h(), json={"ai_exit_watch_interval_sec": 0}).status_code == 422
    assert c.put("/api/settings", headers=_h(), json={"ai_exit_watch_enabled": True}).status_code == 200
    assert c.get("/api/ai-trading").json()["data"]["exit_watch"]["status"] == "UNAVAILABLE"


def test_settings_rejects_invalid_backup_and_retention_values(client):
    """新配置键必须做类型/范围校验：越界的小时/分钟会在重启时让 cron 注册失败，服务起不来。"""
    c, _raw, _tokens = client
    bad_values = [
        {"backup_enabled": "true"},
        {"backup_hour_utc": 24},
        {"backup_hour_utc": -1},
        {"backup_hour_utc": "19"},
        {"backup_hour_utc": True},
        {"backup_minute_utc": 60},
        {"backup_minute_utc": 1.5},
        {"backup_keep_count": 0},
        {"backup_keep_count": "7"},
        {"retention_days": -1},
        {"job_runs_retention_days": "30"},
        {"job_runs_failed_retention_days": -1},
    ]
    for payload in bad_values:
        r = c.put("/api/settings", headers=_h(), json=payload)
        assert r.status_code == 422, payload

    good = {"backup_enabled": False, "backup_hour_utc": 3, "backup_minute_utc": 45,
            "backup_keep_count": 1, "retention_days": 0, "job_runs_retention_days": 0,
            "job_runs_failed_retention_days": 0}
    r = c.put("/api/settings", headers=_h(), json=good)
    assert r.status_code == 200
    saved = r.json()["data"]
    for key, value in good.items():
        assert saved[key] == value


def test_scheduler_backup_and_retention_catch_up_missed_slot(tmp_path, clock, monkeypatch):
    """停机错过计划时刻后，调度任务在下次运行时补跑，且同一周期内不重复执行。"""
    from apscheduler.schedulers.background import BackgroundScheduler
    from sqlalchemy import select

    from app.models import JobRun

    start = BackgroundScheduler.start
    monkeypatch.setattr(BackgroundScheduler, "start", lambda self: start(self, paused=True))
    settings = Settings(UI_ACCESS_TOKEN=TOKEN, DB_PATH=str(tmp_path / "catchup.db"))
    app = create_app(settings=settings, clock=clock, run_migrations=False, enable_scheduler=True)
    with TestClient(app) as c:
        sched = app.state.ctx.scheduler
        backup_job = sched.get_job("backup")
        retention_job = sched.get_job("retention")
        assert backup_job is not None and retention_job is not None

        backup_job.func()
        backups = tmp_path / "backups"
        assert sorted(p.name for p in backups.glob("polymarket-*.db")) == [
            "polymarket-20261219T120000Z.db"]
        backup_job.func()
        assert sorted(p.name for p in backups.glob("polymarket-*.db")) == [
            "polymarket-20261219T120000Z.db"]

        retention_job.func()
        retention_job.func()
        with app.state.ctx.new_session() as s:
            runs = s.scalars(select(JobRun).where(JobRun.job_name == "retention")).all()
            assert [r.status for r in runs] == ["SUCCESS"]

        # 配置错误导致的备份异常必须落 CRITICAL 告警，不能只写日志
        from app.models import Alert

        clock.advance(86400 * 2)
        with app.state.ctx.new_session() as s:
            app.state.ctx.config(s).set("backup_keep_count", "not-an-int", "test")
            s.commit()
        backup_job.func()
        with app.state.ctx.new_session() as s:
            alerts = s.scalars(select(Alert).where(Alert.alert_type == "BACKUP_FAILED")).all()
            assert [(a.level, a.title) for a in alerts] == [("CRITICAL", "数据库备份失败")]


def test_ai_background_checks_paper_exits_without_model(tmp_path, clock, fake_public, monkeypatch):
    from tests.test_ai_trading import FakeLLM, _plan_yes

    llm = FakeLLM(_plan_yes())
    raw = json.loads((FIX / "gamma_market_sample.json").read_text(encoding="utf-8"))
    fake_public.gamma_markets = [{**raw, "outcomePrices": '["0.60", "0.40"]'}]
    yes, no = json.loads(raw["clobTokenIds"])
    fake_public.books[no] = make_book(clock.now(), token_id=no, asks=[("0.51", "100")],
                                      bids=[("0.50", "100")], best_bid="0.50", best_ask="0.51")

    def set_book(bid, ask):
        fake_public.books[yes] = make_book(clock.now(), token_id=yes, asks=[(ask, "100")],
                                           bids=[(bid, "100")], best_bid=bid, best_ask=ask)

    set_book("0.49", "0.50")
    settings = Settings(UI_ACCESS_TOKEN=TOKEN, DB_PATH=str(tmp_path / "scheduler.db"))
    from apscheduler.schedulers.background import BackgroundScheduler
    start = BackgroundScheduler.start
    monkeypatch.setattr(BackgroundScheduler, "start", lambda self: start(self, paused=True))
    app = create_app(settings=settings, clock=clock, public=fake_public,
                     run_migrations=False, enable_scheduler=True, llm_factory=lambda *_: llm)
    with TestClient(app) as c:
        mid = c.get("/api/markets", params={"refresh": "true"}).json()["data"][0]["id"]
        c.post("/api/ai-trading/authorize", headers=_h(), json={"budget_cap": "10", "max_loss_cap": "3"})
        with app.state.ctx.new_session() as s:
            app.state.ctx.config(s).set("ai_min_order_usd", "1", "test")
            s.commit()
        d = c.post("/api/ai-trading/run", headers=_h(), json={"market_ids": [mid]}).json()["data"]
        assert d["last_cycle"]["entries"] == 1 and llm.calls == 1
        app.state.ctx.scheduler.resume()
        job = app.state.ctx.scheduler.get_job("ai_exit_watch")
        assert job is not None
        set_book("0.72", "0.73")
        job.func()
        assert c.get("/api/ai-trading").json()["data"]["positions"]
        with app.state.ctx.new_session() as s:
            app.state.ctx.config(s).set("ai_exit_watch_enabled", True, "test")
            s.commit()
        set_book("0.00", "0.01")
        fake_public.books[yes].best_bid = None
        job.func()
        d = c.get("/api/ai-trading").json()["data"]
        assert d["positions"] and d["exit_watch"]["last_run"]["wait_reasons"] == {"NO_BID": 1}
        clock.advance(1)
        set_book("0.72", "0.73")
        from app.models import JobRun
        from sqlalchemy import select
        get_book = fake_public.get_book

        def get_book_without_sqlite_writer(token_id):
            with app.state.ctx.new_session() as s:
                s.connection().exec_driver_sql("PRAGMA busy_timeout = 0")
                s.connection().exec_driver_sql("BEGIN IMMEDIATE")
                s.execute(select(JobRun.id).limit(1))
                s.rollback()
            return get_book(token_id)

        monkeypatch.setattr(fake_public, "get_book", get_book_without_sqlite_writer)
        job.func()
        d = c.get("/api/ai-trading").json()["data"]
        assert d["positions"] == [] and d["scorecard"]["order_fill_count"] == 2
        assert d["exit_watch"]["status"] == "ENABLED" and d["exit_watch"]["last_run"]["finished_at"]
        assert llm.calls == 1


def test_kill_switch_repeat_same_state_is_idempotent(client):
    """总开关重复提交相同状态（如双击）不重复记审计/风控事件。"""
    c, _raw, _tokens = client
    assert c.post("/api/kill-switch", headers=_h(),
                  json={"engaged": True, "reason": "双击"}).status_code == 200
    r2 = c.post("/api/kill-switch", headers=_h(), json={"engaged": True, "reason": "双击"})
    assert r2.status_code == 200 and r2.json()["data"]["kill_switch_engaged"] is True
    events = c.get("/api/risk-events").json()["data"]
    assert len([e for e in events if e["event_type"] == "KILL_SWITCH"]) == 1

    assert c.post("/api/kill-switch", headers=_h(), json={"engaged": False}).status_code == 200
    assert c.post("/api/kill-switch", headers=_h(), json={"engaged": False}).status_code == 200
    events = c.get("/api/risk-events").json()["data"]
    assert len([e for e in events if e["event_type"] == "KILL_SWITCH"]) == 1
