import json
from decimal import Decimal

import pytest

from app.errors import Conflict

from sqlalchemy import select

from app.adapters.polymarket_public import BookLevel, OrderBookDTO
from app.config import Settings
from app.models import AiTradeDecision, AiTradePlan, MarketToken, Position, Trade
from app.services.ai_trading import AiTradingService
from app.services.market import MarketService


class FakeLLM:
    def __init__(self, plan=None, fail=False):
        self.plan = plan if plan is not None else {"action": "NONE", "reason": "no edge"}
        self.fail = fail
        self.calls = 0

    def chat_json(self, system, user, **kwargs):
        from app.adapters.llm import LLMError
        self.calls += 1
        if self.fail:
            raise LLMError("boom")
        return dict(self.plan), {"provider": "deepseek", "model": "test-model",
                                 "input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 50}

    def close(self):
        pass


def _book(clock, token_id, bid, ask, source="LIVE", size="1000"):
    return OrderBookDTO(
        token_id=token_id, ts_ms=int(clock.now().timestamp() * 1000), source=source,
        bids=[BookLevel(Decimal(bid), Decimal(size))],
        asks=[BookLevel(Decimal(ask), Decimal(size))],
        best_bid=Decimal(bid), best_ask=Decimal(ask), spread=Decimal(ask) - Decimal(bid),
    )


def _prep_market(session, market):
    market.raw_json = json.dumps({"outcomes": ["Yes", "No"], "outcomePrices": ["0.55", "0.45"],
                                  "volume24hr": "50000", "liquidityNum": "50000"})
    market.rules_text = "Resolves Yes if X happens."
    session.flush()
    return market


def _plan_yes(**over):
    p = {"action": "BUY_YES", "limit_price": "0.55", "target_price": "0.70", "stop_loss": "0.40",
         "deadline_hours": 24, "fair_low": "0.58", "fair_high": "0.72", "confidence": "MEDIUM",
         "invalidation": "news reverses", "reason": "mispriced vs fair value",
         "favored_outcome": "YES", "favored_probability": "0.72", "counter_evidence": "polls disagree"}
    p.update(over)
    return p


class FakeSearch:
    def __init__(self, results=None, fail=False):
        self.results = list(results or [])
        self.fail = fail
        self.calls = []

    def search(self, query, **kwargs):
        from app.adapters.deepseek_search import DeepSeekSearchError
        self.calls.append((query, kwargs))
        if self.fail:
            raise DeepSeekSearchError("Search API down")
        return [dict(x) for x in self.results]


def _svc(session, clock, config, market, books, llm, search_client=None):
    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", DEEPSEEK_API_KEY="k",
                        HTTP_PROXY="", HTTPS_PROXY="")
    def get_book(tid):
        if tid == "TOK-NO" and tid not in books and "TOK-YES" in books:
            return _book(clock, tid, "0.45", "0.46")
        return books.get(tid)

    return AiTradingService(
        session, settings, config, MarketService(session, None, clock), clock,
        client=llm, book_provider=get_book,
        search_client=search_client if search_client is not None else FakeSearch(),
    )


def test_ai_trading_authorize_pause_resume_and_budget(session, clock, config, market):
    svc = _svc(session, clock, config, market, {}, FakeLLM())
    acc = svc.authorize(budget_cap="10", max_loss_cap="3", days=7)
    assert acc.mode == "PAPER" and acc.status == "ACTIVE"
    assert Decimal(acc.budget_cap) == Decimal("10")
    ov = svc.overview()
    assert ov["account"]["status"] == "ACTIVE" and ov["account"]["mode"] == "PAPER"
    assert Decimal(ov["scorecard"]["cash"]) == Decimal("10")
    # 已有进行中授权时不能重叠再授权
    import pytest
    from app.errors import Conflict
    with pytest.raises(Conflict):
        svc.authorize(budget_cap="5", max_loss_cap="1", days=3)
    svc.pause()
    assert svc.overview()["account"]["status"] == "PAUSED"
    svc.resume()
    assert svc.overview()["account"]["status"] == "ACTIVE"
    types = [d.decision_type for d in session.scalars(select(AiTradeDecision)).all()]
    assert "AI_AUTHORIZED" in types and "PAUSED" in types and "RESUMED" in types


def test_ai_trading_run_cycle_buys_paper_then_take_profit_exit(session, clock, config, market):
    _prep_market(session, market)
    yes_tok = session.get(MarketToken, "TOK-YES")
    no_tok = session.get(MarketToken, "TOK-NO")
    books = {yes_tok.token_id: _book(clock, yes_tok.token_id, "0.49", "0.50"),
             no_tok.token_id: _book(clock, no_tok.token_id, "0.49", "0.50")}
    llm = FakeLLM(_plan_yes())
    svc = _svc(session, clock, config, market, books, llm)
    svc.authorize(budget_cap="10", max_loss_cap="3", days=7)
    out = svc.run_cycle(market_ids=[market.id])
    assert out["entries"] == 1 and out["plans"] == 1
    pos = session.get(Position, (svc.current_account().book_id, yes_tok.token_id))
    assert pos is not None and Decimal(pos.qty) > 0
    buy_trades = list(session.scalars(select(Trade).where(Trade.side == "BUY")).all())
    assert len(buy_trades) == 1 and Decimal(buy_trades[0].price) == Decimal("0.50")
    ov = svc.overview()
    p = ov["positions"][0]
    assert p["outcome"] == "YES" and p["target_price"] == "0.70000000"
    assert p["stop_loss"] == "0.40000000" and p["deadline_utc"]
    assert any(d["type"] == "ENTRY_FILLED" for d in ov["decisions"])
    assert ov["scorecard"]["model_calls"] == 1
    assert Decimal(ov["scorecard"]["fees_usd"]) > 0

    # 价格涨到目标价上方：程序按止损/止盈规则自动卖出
    books[yes_tok.token_id] = _book(clock, yes_tok.token_id, "0.72", "0.73")
    out2 = svc.run_cycle(market_ids=[market.id])
    assert any(e["action"] == "TAKE_PROFIT_EXIT" for e in out2["exits"])
    pos2 = session.get(Position, (svc.current_account().book_id, yes_tok.token_id))
    assert pos2 is None or Decimal(pos2.qty) == 0
    sell_trades = list(session.scalars(select(Trade).where(Trade.side == "SELL")).all())
    assert len(sell_trades) == 1 and Decimal(sell_trades[0].price) == Decimal("0.72")
    ov2 = svc.overview()
    assert Decimal(ov2["scorecard"]["realized_pnl"]) > 0
    assert ov2["positions"] == []
    assert any(d["type"] == "TAKE_PROFIT_EXIT" for d in ov2["decisions"])
    plan = session.scalar(select(AiTradePlan).where(AiTradePlan.status == "CLOSED"))
    assert plan is not None and plan.closed_at


def test_ai_trading_stop_loss_and_loss_cap(session, clock, config, market):
    _prep_market(session, market)
    yes_tok = session.get(MarketToken, "TOK-YES")
    no_tok = session.get(MarketToken, "TOK-NO")
    books = {yes_tok.token_id: _book(clock, yes_tok.token_id, "0.60", "0.61"),
             no_tok.token_id: _book(clock, no_tok.token_id, "0.38", "0.39")}
    llm = FakeLLM(_plan_yes(limit_price="0.62", target_price="0.85", stop_loss="0.55"))
    svc = _svc(session, clock, config, market, books, llm)
    svc.authorize(budget_cap="10", max_loss_cap="0.5", days=7)
    out = svc.run_cycle(market_ids=[market.id])
    assert out["entries"] == 1
    books[yes_tok.token_id] = _book(clock, yes_tok.token_id, "0.50", "0.51")  # <= stop 0.55
    out2 = svc.run_cycle(market_ids=[market.id])
    assert any(e["action"] == "STOP_LOSS_EXIT" for e in out2["exits"])
    ov = svc.overview()
    assert Decimal(ov["scorecard"]["realized_pnl"]) < 0
    # 亏损达到上限后停止开新仓
    assert ov["account"]["status"] == "STOPPED_LOSS"
    llm.calls = 0
    out3 = svc.run_cycle(market_ids=[market.id])
    assert out3.get("skipped") == "ACCOUNT_STOPPED_LOSS" and llm.calls == 0


def test_ai_trading_gate_rejects_insufficient_target_edge_and_records_reason(session, clock, config, market):
    _prep_market(session, market)
    yes_tok = session.get(MarketToken, "TOK-YES")
    no_tok = session.get(MarketToken, "TOK-NO")
    books = {yes_tok.token_id: _book(clock, yes_tok.token_id, "0.49", "0.50"),
             no_tok.token_id: _book(clock, no_tok.token_id, "0.49", "0.50")}
    llm = FakeLLM(_plan_yes(limit_price="0.50", target_price="0.52"))  # 扣双边费后几乎没空间
    svc = _svc(session, clock, config, market, books, llm)
    svc.authorize(budget_cap="10", max_loss_cap="3", days=7)
    out = svc.run_cycle(market_ids=[market.id])
    assert out["entries"] == 0 and out["rejected"] == 1
    plan = session.scalar(select(AiTradePlan).where(AiTradePlan.status == "REJECTED"))
    assert plan is not None and "TARGET_NET_EDGE_TOO_LOW" in json.loads(plan.reject_reasons_json)
    assert svc.overview()["positions"] == []
    assert any(d["type"] == "GATE_REJECTED" for d in svc.overview()["decisions"])


def test_ai_trading_paused_or_expired_stops_new_opens_but_keeps_exits(session, clock, config, market):
    _prep_market(session, market)
    yes_tok = session.get(MarketToken, "TOK-YES")
    no_tok = session.get(MarketToken, "TOK-NO")
    books = {yes_tok.token_id: _book(clock, yes_tok.token_id, "0.49", "0.50"),
             no_tok.token_id: _book(clock, no_tok.token_id, "0.49", "0.50")}
    llm = FakeLLM(_plan_yes())
    svc = _svc(session, clock, config, market, books, llm)
    svc.authorize(budget_cap="10", max_loss_cap="3", days=7)
    # 暂停期间不调用 LLM、不开仓
    svc.pause()
    llm.calls = 0
    out = svc.run_cycle(market_ids=[market.id])
    assert out.get("skipped") == "ACCOUNT_PAUSED" and llm.calls == 0
    # 恢复后买入，再把授权改为已到期：不再开新仓，但已有仓位仍按规则退出
    svc.resume()
    svc.run_cycle(market_ids=[market.id])
    assert svc.overview()["positions"]
    acc = svc.current_account()
    acc.expires_at = "2026-12-19T11:00:00.000Z"  # 早于当前 FixedClock
    session.flush()
    books[yes_tok.token_id] = _book(clock, yes_tok.token_id, "0.72", "0.73")
    llm.calls = 0
    out2 = svc.run_cycle(market_ids=[market.id])
    assert svc.overview()["account"]["status"] == "EXPIRED"
    assert any(e["action"] == "TAKE_PROFIT_EXIT" for e in out2["exits"])
    assert svc.overview()["positions"] == []


@pytest.mark.parametrize("deadline_elapsed", [False, True])
def test_ai_take_profit_requires_full_size_at_target(session, clock, config, market, deadline_elapsed):
    _prep_market(session, market)
    books = {"TOK-YES": _book(clock, "TOK-YES", "0.49", "0.50")}
    svc = _svc(session, clock, config, market, books, FakeLLM(_plan_yes()))
    acc = svc.authorize(budget_cap="10", max_loss_cap="3")
    assert svc.run_cycle(market_ids=[market.id])["entries"] == 1
    plan = session.scalar(select(AiTradePlan))
    if deadline_elapsed:
        plan.deadline_utc = acc.authorized_at
    book = _book(clock, "TOK-YES", "0.72", "0.73")
    book.bids = [BookLevel(Decimal("0.72"), Decimal("1")), BookLevel(Decimal("0.60"), Decimal("100"))]
    books["TOK-YES"] = book
    action = svc.process_exits(acc)[0]
    sells = list(session.scalars(select(Trade).where(Trade.side == "SELL")))
    if deadline_elapsed:
        assert action["action"] == "TIME_EXIT"
        assert len(sells) == 1 and Decimal(sells[0].price) < Decimal("0.70")
    else:
        assert action["reason"] == "INSUFFICIENT_TARGET_DEPTH"
        assert sells == []


@pytest.mark.parametrize("status", ["EXPIRED", "STOPPED_LOSS"])
def test_ai_old_positions_block_new_authorization_until_closed(session, clock, config, market, status):
    _prep_market(session, market)
    books = {"TOK-YES": _book(clock, "TOK-YES", "0.49", "0.50")}
    svc = _svc(session, clock, config, market, books, FakeLLM(_plan_yes()))
    acc = svc.authorize(budget_cap="10", max_loss_cap="3")
    assert svc.run_cycle(market_ids=[market.id])["entries"] == 1
    acc.status = status
    with pytest.raises(Conflict):
        svc.authorize(budget_cap="10", max_loss_cap="3")
    assert svc.overview()["can_authorize"] is False
    books["TOK-YES"] = _book(clock, "TOK-YES", "0.72", "0.73")
    assert svc.process_all_exits()[0]["action"] == "TAKE_PROFIT_EXIT"
    assert svc.overview()["can_authorize"] is True
    assert svc.authorize(budget_cap="10", max_loss_cap="3").book_id != acc.book_id


def test_ai_checks_positions_from_previous_authorizations(session, clock, config, market):
    _prep_market(session, market)
    books = {"TOK-YES": _book(clock, "TOK-YES", "0.49", "0.50")}
    llm = FakeLLM(_plan_yes())
    svc = _svc(session, clock, config, market, books, llm)
    old = svc.authorize(budget_cap="10", max_loss_cap="3")
    old.status = "EXPIRED"
    old.created_at = "2026-12-18T00:00:00.000Z"
    session.flush()
    new = svc.authorize(budget_cap="10", max_loss_cap="3")
    # 复现旧版本在有持仓时仍能换授权后留下的历史账本。
    token = session.get(MarketToken, "TOK-YES")
    svc._execute_fill(old, market, token, "BUY", Decimal("0.50"), Decimal("6"), Decimal("0"), "旧仓")
    session.add(AiTradePlan(account_id=old.id, market_id=market.id, token_id=token.token_id,
                            action="YES", status="EXECUTED", target_price="0.70", stop_loss="0.40",
                            created_at=old.created_at))
    session.flush()
    rows = svc.overview()["prior_open_positions"]
    assert rows[0]["account_id"] == old.id and rows[0]["qty"] == "6.00000000"
    books["TOK-YES"] = _book(clock, "TOK-YES", "0.72", "0.73")
    assert svc.process_all_exits()[0]["account_id"] == old.id
    assert svc.overview()["prior_open_positions"] == []
    assert svc.overview()["account"]["id"] == new.id and llm.calls == 0


def test_ai_same_token_depth_cannot_close_two_accounts_in_one_check(session, clock, config, market):
    _prep_market(session, market)
    books = {"TOK-YES": _book(clock, "TOK-YES", "0.72", "0.73", size="6")}
    svc = _svc(session, clock, config, market, books, FakeLLM())
    old = svc.authorize(budget_cap="10", max_loss_cap="3")
    old.status = "EXPIRED"
    old.created_at = "2026-12-18T00:00:00.000Z"
    session.flush()
    clock.advance(1)
    new = svc.authorize(budget_cap="10", max_loss_cap="3")
    token = session.get(MarketToken, "TOK-YES")
    for acc in (old, new):
        svc._execute_fill(acc, market, token, "BUY", Decimal("0.50"), Decimal("6"), Decimal("0"), "旧版本持仓")
        session.add(AiTradePlan(account_id=acc.id, market_id=market.id, token_id=token.token_id,
                                action="YES", status="EXECUTED", target_price="0.70", stop_loss="0.40",
                                created_at=acc.created_at))
    session.flush()
    actions = svc.process_all_exits()
    assert actions[0]["account_id"] == old.id and actions[0]["action"] == "TAKE_PROFIT_EXIT"
    assert actions[1]["account_id"] == new.id and actions[1]["action"] == "WAIT"
    assert len(list(session.scalars(select(Trade).where(Trade.side == "SELL")))) == 1


@pytest.mark.parametrize("fields, expected", [
    ({"action": "NONE", "favored_outcome": "NO"}, "NO_TRADE"),
    ({"favored_probability": "0.50", "confidence": "LOW"}, "REJECTED"),
    ({"action": "BUY_NO"}, "LLM_INVALID"),
    ({"favored_outcome": None}, "LLM_INVALID"),
    ({"favored_probability": "NaN"}, "LLM_INVALID"),
])
def test_ai_direction_is_required_and_kept_even_without_trade(session, clock, config, market, fields, expected):
    _prep_market(session, market)
    books = {"TOK-YES": _book(clock, "TOK-YES", "0.49", "0.50")}
    svc = _svc(session, clock, config, market, books, FakeLLM(_plan_yes(**fields)))
    svc.authorize(budget_cap="10", max_loss_cap="3")
    run = svc.run_cycle()
    assert run["entries"] == 0
    ov = svc.overview()
    if expected == "LLM_INVALID":
        assert ov["plans"] == [] and any(d["type"] == expected for d in ov["decisions"])
    else:
        plan = ov["plans"][0]
        assert plan["status"] == expected and plan["question"] == market.question
        direction = plan["judgment"]
        assert direction["favored_outcome"] == fields.get("favored_outcome", "YES")
        assert direction["counter_evidence"] == "polls disagree"
        assert Decimal(direction["entry_reference_price"]) == (Decimal("0.46") if expected == "NO_TRADE" else Decimal("0.50"))
        if expected == "REJECTED":
            assert "PRICE_NOT_BELOW_FAVORED_PROBABILITY" in plan["reject_reasons"]


def test_ai_evaluates_hottest_eligible_market_once_per_event(session, clock, config, market):
    from app.models import Market

    _prep_market(session, market)
    config.set("ai_candidates_per_cycle", 2, "test")
    books = {}
    for mid, event, volume, end, size in [
        ("soon", "e0", 900, "2026-12-19T13:00:00Z", "100"),
        ("thin", "e1", 800, market.end_date_utc, "1"),
        ("top", "e2", 700, market.end_date_utc, "100"),
        ("same", "e2", 600, market.end_date_utc, "100"),
        ("next", "e3", 500, market.end_date_utc, "100"),
    ]:
        session.add(Market(id=mid, event_id=event, question=mid, status="OPEN",
                           category="politics", min_order_size="5", end_date_utc=end,
                           raw_json=json.dumps({"volume24hr": volume}),
                           created_at=market.created_at, updated_at=market.updated_at))
        session.flush()
        for side in ("YES", "NO"):
            tid = f"{mid}-{side}"
            session.add(MarketToken(token_id=tid, market_id=mid, outcome=side,
                                    outcome_index=int(side == "NO"), created_at=market.created_at))
            books[tid] = _book(clock, tid, "0.49", "0.50", size=size)
    session.flush()
    class SelectFirst(FakeLLM):
        def chat_json(self, system, user, **kwargs):
            self.plan["selected_market_id"] = json.loads(user)["options"][0]["market_id"]
            return super().chat_json(system, user, **kwargs)

    llm = SelectFirst(_plan_yes(action="NONE"))
    svc = _svc(session, clock, config, market, books, llm)
    svc.authorize(budget_cap="10", max_loss_cap="3")
    run = svc.run_cycle()
    # 默认市场没有可用盘口，会跳过；top 与 next 是不同主事件。
    assert run["candidates"] == ["top", "next"] and llm.calls == 2
    config.set("ai_candidates_per_cycle", 1, "test")
    llm.calls = 0
    llm.plan.pop("favored_outcome")
    assert svc.run_cycle()["rejected"] == 1 and llm.calls == 1


def test_ai_sizing_by_buy_amount_usd(session, clock, config, market):
    _prep_market(session, market)
    books = {"TOK-YES": _book(clock, "TOK-YES", "0.49", "0.50")}
    # AI 明确报买入金额 $3：按盘口换算股数，含费支出不超过 $3
    svc = _svc(session, clock, config, market, books, FakeLLM(_plan_yes(buy_amount_usd="3.00")))
    svc.authorize(budget_cap="10", max_loss_cap="3")
    out = svc.run_cycle()
    assert out["entries"] == 1
    sizing = svc.overview()["plans"][0]["sizing"]
    assert Decimal(sizing["qty"]) >= Decimal("5")
    assert Decimal(sizing["cost_usd"]) <= Decimal("3.00")
    assert Decimal(sizing["buy_amount_usd"]) == Decimal(sizing["cost_usd"])
    assert Decimal(sizing["max_loss_usd"]) == Decimal(sizing["cost_usd"])


def test_ai_sizing_rejects_buy_amount_below_one_dollar(session, clock, config, market):
    _prep_market(session, market)
    books = {"TOK-YES": _book(clock, "TOK-YES", "0.49", "0.50")}
    svc = _svc(session, clock, config, market, books, FakeLLM(_plan_yes(buy_amount_usd="0.50")))
    svc.authorize(budget_cap="10", max_loss_cap="3")
    out = svc.run_cycle()
    assert out["entries"] == 0
    plan = svc.overview()["plans"][0]
    assert "BELOW_MIN_ORDER_VALUE" in plan["reject_reasons"]


def test_ai_sizing_defaults_to_allowed_amount_when_model_omits_buy_amount(session, clock, config, market):
    _prep_market(session, market)
    books = {"TOK-YES": _book(clock, "TOK-YES", "0.49", "0.50")}
    svc = _svc(session, clock, config, market, books, FakeLLM(_plan_yes()))
    svc.authorize(budget_cap="10", max_loss_cap="3")
    out = svc.run_cycle()
    assert out["entries"] == 1
    sizing = svc.overview()["plans"][0]["sizing"]
    assert Decimal(sizing["qty"]) > 0 and Decimal(sizing["cost_usd"]) <= Decimal("5")


def test_ai_plan_overview_exposes_favored_direction_and_token_for_jump(session, clock, config, market):
    _prep_market(session, market)
    yes_tok = session.get(MarketToken, "TOK-YES")
    no_tok = session.get(MarketToken, "TOK-NO")
    books = {yes_tok.token_id: _book(clock, yes_tok.token_id, "0.49", "0.50"),
             no_tok.token_id: _book(clock, no_tok.token_id, "0.49", "0.50")}
    llm = FakeLLM(_plan_yes(action="NONE", favored_outcome="NO", favored_probability="0.60",
                            trade_reason="太贵"))
    svc = _svc(session, clock, config, market, books, llm)
    svc.authorize(budget_cap="10", max_loss_cap="3", days=7)
    svc.run_cycle(market_ids=[market.id])
    p = svc.overview()["plans"][0]
    assert p["status"] == "NO_TRADE"
    assert p["favored_outcome"] == "NO"
    assert p["trade_token_id"] == "TOK-NO"


def test_ai_compares_all_suboptions_under_one_event_and_selects_one(session, clock, config, market):
    from app.models import Market

    class RecordingLLM(FakeLLM):
        def __init__(self, plan):
            super().__init__(plan)
            self.payloads = []
        def chat_json(self, system, user, **kwargs):
            self.payloads.append(json.loads(user))
            return super().chat_json(system, user, **kwargs)

    ts = market.created_at
    books = {}
    for mid, label, vol, ask in [("optA", "Company A", 9000, "0.30"), ("optB", "Company B", 1000, "0.40")]:
        session.add(Market(id=mid, event_id="evt-big", question=f"Will {label} default?", question_zh=f"{label}会违约吗？",
                           slug=mid, category="tech", neg_risk=0, tick_size="0.01", min_order_size="5",
                           end_date_utc=market.end_date_utc, rules_text="r", status="OPEN", is_archived=0,
                           raw_json=json.dumps({"volume24hr": vol, "groupItemTitle": label,
                                                "events": [{"id": "evt-big", "title": "Which companies default?"}],
                                                "outcomes": ["Yes", "No"], "outcomePrices": [ask, str(1 - float(ask))]}),
                           updated_at=ts, created_at=ts))
        session.flush()
        for side in ("YES", "NO"):
            tid = f"{mid}-{side}"
            session.add(MarketToken(token_id=tid, market_id=mid, outcome=side,
                                    outcome_index=int(side == "NO"), created_at=ts))
            p = ask if side == "YES" else str(1 - float(ask))
            bid = str(float(p) - 0.01)
            books[tid] = _book(clock, tid, bid, p, size="1000")
    session.flush()
    plan = _plan_yes(selected_market_id="optB", favored_outcome="YES", favored_probability="0.80",
                     limit_price="0.45", target_price="0.65", stop_loss="0.30", buy_amount_usd="3.00")
    llm = RecordingLLM(plan)
    svc = _svc(session, clock, config, market, books, llm)
    svc.authorize(budget_cap="10", max_loss_cap="3")
    out = svc.run_cycle()
    assert llm.calls == 1
    payload = llm.payloads[0]
    assert {o["market_id"] for o in payload["options"]} == {"optA", "optB"}
    assert out["candidates"] == ["optB"] and out["entries"] == 1
    ov = svc.overview()
    p = ov["plans"][0]
    assert p["market_id"] == "optB" and p["judgment"]["compared_option_count"] == 2
    assert p["market_slug"] == "optB"
    assert p["judgment"]["selected_label"] == "Company B"
    assert p["judgment"]["live_option_count"] == 2
    assert p["judgment"]["entry_reference_source"] == "LIVE_BOOK"
    llm.plan = _plan_yes(action="NONE")
    assert svc._llm_plan(svc.current_account(), "event", payload["options"]) is None


def test_ai_event_book_probe_is_bounded_and_reads_independent_no_price(session, clock, config, market, monkeypatch):
    from app.models import Market

    svc = _svc(session, clock, config, market, {}, FakeLLM())
    rows = [Market(id=str(i), question="Q", raw_json=json.dumps({
        "outcomes": ["YES", "NO"], "outcomePrices": ["0.56", "0.47"]})) for i in range(65)]
    calls = []
    def probe(m):
        calls.append(m.id)
        return {}, "NO_BOOK"
    monkeypatch.setattr(svc, "_candidate_books", probe)
    opts, books, reason = svc._event_options(rows)
    assert len(opts) == 60 and not books and reason == "NO_BOOK"
    assert calls == [str(i) for i in range(5)]
    assert opts[0]["no_price"] == "0.47" and opts[0]["yes_price"] == "0.56"


def test_ai_cached_reference_is_not_labeled_as_fillable_price(session, clock, config, market):
    svc = _svc(session, clock, config, market, {}, FakeLLM(_plan_yes(action="NONE", favored_outcome="NO")))
    acc = svc.authorize(budget_cap="10", max_loss_cap="3")
    data = svc._llm_plan(acc, None, [{"market_id": market.id, "no_price": "0.47"}])
    assert data["_entry_reference_source"] == "CACHE"
    assert data["_entry_reference_price"] == "0.47"


def test_ai_candidates_apply_market_probability_filter_to_both_sides(session, clock, config, market):
    from app.models import Market

    _prep_market(session, market)
    ts = market.created_at

    def add(mid, yes, no):
        m = Market(id=mid, event_id=f"evt-{mid}", question=f"Q {mid}", slug=mid, category="politics",
                   neg_risk=0, tick_size="0.01", min_order_size="5", end_date_utc=market.end_date_utc,
                   rules_text="r", status="OPEN", is_archived=0,
                   raw_json=json.dumps({"outcomes": ["Yes", "No"], "outcomePrices": [str(yes), str(no)],
                                        "volume24hr": "50000", "liquidityNum": "50000"}),
                   updated_at=ts, created_at=ts)
        session.add(m)
        session.flush()
        for side, idx in (("YES", 0), ("NO", 1)):
            session.add(MarketToken(token_id=f"{mid}-{side}", market_id=mid, outcome=side,
                                    outcome_index=idx, created_at=ts))
        session.flush()
        return m

    add("low", "0.05", "0.95")
    add("skew", "0.15", "0.96")
    add("ok", "0.20", "0.80")
    svc = _svc(session, clock, config, market, {}, FakeLLM())
    svc.authorize(budget_cap="10", max_loss_cap="3", days=7)
    acc = svc.current_account()
    ids = {m.id for m, _ in svc._visible_candidates(acc, ["low", "skew", "ok"])}
    assert "ok" in ids and "low" not in ids and "skew" not in ids


def test_ai_candidate_books_mark_unaffordable_side_and_keep_other(session, clock, config, market):
    """理论最大净空间 (1 − 可成交买价) − 买入费 小于最小边际的一边标为不可交易。"""
    _prep_market(session, market)
    books = {
        "TOK-YES": _book(clock, "TOK-YES", "0.945", "0.95"),
        "TOK-NO": _book(clock, "TOK-NO", "0.045", "0.05"),
    }
    svc = _svc(session, clock, config, market, books, FakeLLM())
    info, reason = svc._candidate_books(market)
    assert reason is None
    assert info["YES"]["tradeable"] is False
    assert Decimal(info["YES"]["max_net_edge_ps"]) < Decimal("0.05")
    assert info["NO"]["tradeable"] is True


def test_ai_event_is_screened_out_when_no_side_can_reach_min_edge(session, clock, config, market):
    _prep_market(session, market)
    books = {
        "TOK-YES": _book(clock, "TOK-YES", "0.985", "0.99"),
        "TOK-NO": _book(clock, "TOK-NO", "0.985", "0.99"),
    }
    svc = _svc(session, clock, config, market, books, FakeLLM())
    opts, books_ok, reason = svc._event_options([market])
    assert reason == "MAX_EDGE_BELOW_MIN" and not books_ok


def test_ai_candidates_rotate_across_cycles(session, clock, config, market):
    """候选池每轮从上次结束处继续，不再永远重复评估成交量最高的那几个主盘口。"""
    from app.models import Market

    _prep_market(session, market)
    config.set("ai_candidates_per_cycle", 2, "test")
    books = {}
    for mid, volume in [("a", 400), ("b", 300), ("c", 200), ("d", 100)]:
        session.add(Market(id=mid, event_id=f"evt-{mid}", question=f"Q {mid}", status="OPEN",
                           category="politics", min_order_size="5", end_date_utc=market.end_date_utc,
                           raw_json=json.dumps({"outcomes": ["Yes", "No"],
                                                "outcomePrices": ["0.55", "0.45"],
                                                "volume24hr": volume, "liquidityNum": 50000}),
                           created_at=market.created_at, updated_at=market.updated_at))
        session.flush()
        for side in ("YES", "NO"):
            tid = f"{mid}-{side}"
            session.add(MarketToken(token_id=tid, market_id=mid, outcome=side,
                                    outcome_index=int(side == "NO"), created_at=market.created_at))
            books[tid] = _book(clock, tid, "0.49", "0.50")
    session.flush()

    class PickFirst(FakeLLM):
        def chat_json(self, system, user, **kwargs):
            self.plan["selected_market_id"] = json.loads(user)["options"][0]["market_id"]
            return super().chat_json(system, user, **kwargs)

    llm = PickFirst(_plan_yes(action="NONE", favored_outcome="YES", favored_probability="0.60",
                              trade_reason="边际不足"))
    svc = _svc(session, clock, config, market, books, llm)
    svc.authorize(budget_cap="10", max_loss_cap="3")
    assert svc.run_cycle()["candidates"] == ["a", "b"]
    assert svc.run_cycle()["candidates"] == ["c", "d"]
    assert svc.run_cycle()["candidates"] == ["a", "b"]


@pytest.mark.parametrize("declared,text,expected", [
    ("EDGE_TOO_LOW", "任意文本", "EDGE_TOO_LOW"),
    (None, "买入价 0.91 已接近合理概率上限，扣除费用后净边际不足 0.05", "EDGE_TOO_LOW"),
    (None, "当前订单簿深度不足，无法确认可按目标价转售", "INSUFFICIENT_DEPTH"),
    (None, "盘口过期（BOOK_STALE），无法确认可成交买价", "BOOK_STALE"),
    (None, "价格太高，没有买入理由", "PRICE_TOO_HIGH"),
    ("BOGUS", "无法判断的其它原因", "OTHER"),
])
def test_ai_no_trade_reason_classification(declared, text, expected):
    from app.services.ai_trading import classify_no_trade_reason

    assert classify_no_trade_reason(text, declared=declared) == expected


def test_ai_no_trade_decision_records_structured_reason_code(session, clock, config, market):
    _prep_market(session, market)
    books = {"TOK-YES": _book(clock, "TOK-YES", "0.49", "0.50")}
    llm = FakeLLM(_plan_yes(action="NONE", favored_outcome="YES", favored_probability="0.60",
                            trade_reason="扣费后净边际不足", no_trade_reason_code="EDGE_TOO_LOW"))
    svc = _svc(session, clock, config, market, books, llm)
    svc.authorize(budget_cap="10", max_loss_cap="3")
    svc.run_cycle(market_ids=[market.id])
    dec = session.scalar(select(AiTradeDecision).where(AiTradeDecision.decision_type == "NO_OPPORTUNITY"))
    details = json.loads(dec.details_json)
    assert details["reason_code"] == "EDGE_TOO_LOW" and details.get("plan_id")


def test_ai_prompt_payload_includes_fee_rate_and_formula(session, clock, config, market):
    """提示词必须给出真实费用口径，避免模型按名义金额 1% 自行估算。"""
    class CaptureLLM(FakeLLM):
        def chat_json(self, system, user, **kwargs):
            self.user = user
            return super().chat_json(system, user, **kwargs)

    _prep_market(session, market)
    llm = CaptureLLM(_plan_yes(action="NONE", favored_outcome="YES", favored_probability="0.60",
                               trade_reason="太贵"))
    svc = _svc(session, clock, config, market, {}, llm)
    acc = svc.authorize(budget_cap="10", max_loss_cap="3")
    svc._llm_plan(acc, None, [svc._option_summary(market)])
    payload = json.loads(llm.user)
    assert "price × (1 − price)" in payload["fee"]["taker_fee_formula"]
    assert Decimal(payload["options"][0]["taker_fee_rate"]) == Decimal("0.01")


def test_ai_option_summary_sends_full_rules_with_truncation_flag(session, clock, config, market):
    """规则文本不能只给前 300 字：库里 543/544 个开放市场规则都超过 300 字。"""
    _prep_market(session, market)
    market.rules_text = "R" * 1200 + " FINAL-CLAUSE"
    session.flush()
    svc = _svc(session, clock, config, market, {}, FakeLLM())
    info = svc._option_summary(market)
    assert "FINAL-CLAUSE" in info["rules_excerpt"]
    assert info["rules_truncated"] is False and info["rules_length"] == len(market.rules_text)
    assert info["hours_to_end"] is not None and Decimal(info["hours_to_end"]) > 0

    market.rules_text = "X" * 5000 + "TAIL"
    session.flush()
    info2 = svc._option_summary(market)
    assert len(info2["rules_excerpt"]) == 4000
    assert info2["rules_truncated"] is True and "TAIL" not in info2["rules_excerpt"]


def test_ai_prompt_payload_gives_current_time_limits_and_gate_rules(session, clock, config, market):
    from app.services.ai_trading import SYSTEM_PROMPT

    class CaptureLLM(FakeLLM):
        def chat_json(self, system, user, **kwargs):
            self.user = user
            return super().chat_json(system, user, **kwargs)

    _prep_market(session, market)
    llm = CaptureLLM(_plan_yes(action="NONE", favored_outcome="YES", favored_probability="0.60",
                               trade_reason="太贵"))
    svc = _svc(session, clock, config, market, {}, llm)
    acc = svc.authorize(budget_cap="10", max_loss_cap="3")
    svc._llm_plan(acc, None, [svc._option_summary(market)])
    payload = json.loads(llm.user)
    assert payload["current_time_utc"] == "2026-12-19T12:00:00.000Z"
    limits = payload["limits"]
    assert Decimal(limits["min_order_usd"]) == Decimal("1")
    assert Decimal(limits["max_order_usd"]) == Decimal("5")
    assert Decimal(limits["max_market_usd"]) == Decimal("6")
    assert Decimal(limits["max_event_usd"]) == Decimal("8")
    assert Decimal(limits["available_cash_usd"]) == Decimal("10")
    # 闸门规则必须写进提示词，不能只靠模型猜
    assert "minimum 1.00" not in SYSTEM_PROMPT  # 最小额来自配置 min_order_usd，不能写死
    for phrase in ("min_order_usd", "limit_price", "favored_probability", "stop_loss",
                   "target_price", "min_target_net_edge_per_share", "deadline_hours",
                   "entry_reference_price", "tradeable"):
        assert phrase in SYSTEM_PROMPT
    assert "first 5" in payload["note"] or "前 5" in payload["note"]


def test_ai_llm_plan_uses_single_search_api_call_and_verifies_cited_sources(session, clock, config, market):
    """程序最多搜索 1 次，结果注入 search_results；模型只能用 index 引用，非法引用被丢弃。"""
    class SearchLLM(FakeLLM):
        def __init__(self, plan):
            super().__init__(plan)
            self.kwargs = None

        def chat_json(self, system, user, **kwargs):
            self.kwargs = kwargs
            return dict(self.plan), {
                "provider": "deepseek", "model": "test-model",
                "input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 50,
            }

    _prep_market(session, market)
    books = {"TOK-YES": _book(clock, "TOK-YES", "0.49", "0.50")}
    results = [
        {"index": 1, "title": "消息A", "url": "https://example.com/a", "summary": "摘要A"},
        {"index": 2, "title": "消息B", "url": "https://example.com/b", "summary": "摘要B"},
    ]
    search = FakeSearch(results)
    llm = SearchLLM(_plan_yes(action="NONE", favored_outcome="YES", favored_probability="0.60",
                              trade_reason="已参考搜索结果", cited_sources=[2, 99, "1"]))
    svc = _svc(session, clock, config, market, books, llm, search_client=search)
    svc.authorize(budget_cap="10", max_loss_cap="3")
    svc.run_cycle(market_ids=[market.id])

    assert len(search.calls) == 1
    query, kwargs = search.calls[0]
    assert query == (market.question_zh or market.question)
    assert kwargs["count"] == 5 and kwargs["ori_question"] == query
    assert llm.kwargs and not llm.kwargs.get("web_search")
    p = svc.overview()["plans"][0]
    j = p["judgment"]
    assert j["prompt_version"] == "hot_direction_v11"
    assert j["search_status"] == "verified"
    assert [s["index"] for s in j["evidence_sources"]] == [2, 1]
    assert [s["index"] for s in j["search_sources"]] == [1, 2]
    assert "search_meta" not in j and j.get("web_sources") is None
    stored = json.loads(session.scalar(select(AiTradePlan)).plan_json)
    assert [s["index"] for s in stored["_cited_sources"]] == [2, 1]
    assert stored["cited_sources"] == [2, 1]
    assert [s["index"] for s in stored["_search_results"]] == [1, 2]


def test_ai_search_without_valid_citation_is_marked_unverified(session, clock, config, market):
    _prep_market(session, market)
    books = {"TOK-YES": _book(clock, "TOK-YES", "0.49", "0.50")}
    search = FakeSearch([{"index": 1, "title": "消息A", "url": "https://example.com/a", "summary": "A"}])
    llm = FakeLLM(_plan_yes(action="NONE", favored_outcome="YES", favored_probability="0.60",
                            trade_reason="太贵", cited_sources=[99]))
    svc = _svc(session, clock, config, market, books, llm, search_client=search)
    svc.authorize(budget_cap="10", max_loss_cap="3")
    svc.run_cycle(market_ids=[market.id])
    j = svc.overview()["plans"][0]["judgment"]
    assert len(search.calls) == 1
    assert j["search_status"] == "unverified" and j["evidence_sources"] == []
    assert len(j["search_sources"]) == 1


def test_ai_search_failure_degrades_without_blocking_plan(session, clock, config, market):
    _prep_market(session, market)
    books = {"TOK-YES": _book(clock, "TOK-YES", "0.49", "0.50")}
    search = FakeSearch(fail=True)
    llm = FakeLLM(_plan_yes(action="NONE", favored_outcome="YES", favored_probability="0.60",
                            trade_reason="太贵", cited_sources=[1]))
    svc = _svc(session, clock, config, market, books, llm, search_client=search)
    svc.authorize(budget_cap="10", max_loss_cap="3")
    out = svc.run_cycle(market_ids=[market.id])
    assert out["plans"] == 1 and llm.calls == 1
    j = svc.overview()["plans"][0]["judgment"]
    assert j["search_status"].startswith("failed:")
    assert j["search_sources"] == [] and j["evidence_sources"] == []


def test_ai_search_disabled_skips_search(session, clock, config, market):
    _prep_market(session, market)
    config.set("ai_web_search_enabled", False, "test")
    books = {"TOK-YES": _book(clock, "TOK-YES", "0.49", "0.50")}
    search = FakeSearch([{"index": 1, "title": "消息A", "url": "https://example.com/a", "summary": "A"}])
    llm = FakeLLM(_plan_yes(action="NONE", favored_outcome="YES", favored_probability="0.60",
                            trade_reason="太贵"))
    svc = _svc(session, clock, config, market, books, llm, search_client=search)
    svc.authorize(budget_cap="10", max_loss_cap="3")
    svc.run_cycle(market_ids=[market.id])
    assert search.calls == []
    j = svc.overview()["plans"][0]["judgment"]
    assert j["search_status"] == "disabled" and j["search_sources"] == []

def test_ai_prompt_requires_cited_sources_and_forbids_fabrication():
    from app.services.ai_trading import SYSTEM_PROMPT

    assert "deepseek_web_search" not in SYSTEM_PROMPT
    assert "search_results" in SYSTEM_PROMPT and "cited_sources" in SYSTEM_PROMPT
    assert "搜索未核实" in SYSTEM_PROMPT
    assert "invent" in SYSTEM_PROMPT or "编造" in SYSTEM_PROMPT
    assert "at most ONE web search" in SYSTEM_PROMPT

