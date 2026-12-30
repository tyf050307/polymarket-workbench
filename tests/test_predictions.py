import json
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.adapters.llm import LLMError
from app.config import Settings
from app.errors import BudgetExceeded, PredictionRejected, RoleDisabled
from app.models import LlmUsageLog, Order, Prediction
from app.services.config_service import ConfigService
from app.services.cost_budget import CostBudgetService
from app.services.market import MarketService
from app.services.predictions import PredictionService, compute_recommendation
from tests.conftest import make_book

VALID = {
    "probability_yes": 0.7, "confidence": "MEDIUM", "rationale": "基于公开信息估计",
    "cited_sources": [],
    "rule_ambiguity": [{"clause": "结算条款", "issue": "边界不清", "severity": "LOW"}],
    "rules_clarity": 0.8,
}

SEARCH_RESULTS = [
    {"index": 1, "title": "消息A", "url": "https://example.com/a", "summary": "摘要A",
     "snippet": "片段A", "published_at": "2026-12-18", "site_name": "站点A"},
    {"index": 2, "title": "消息B", "url": "https://example.com/b", "summary": "摘要B",
     "snippet": "片段B"},
]


class FakeSearch:
    """测试用 DeepSeek Search API 替身：记录调用并返回预置结果或抛错。"""

    def __init__(self, results=None, fail=False):
        self.results = list(results or [])
        self.fail = fail
        self.calls = []

    def search(self, query, **kwargs):
        self.calls.append((query, kwargs))
        if self.fail:
            raise RuntimeError("search backend down")
        return list(self.results)


class ScriptedLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.closed = False

    def chat_json(self, system, user, **kwargs):
        self.calls.append({"system": system, "user": user, "kwargs": kwargs})
        if not self.responses:
            raise LLMError("no scripted response")
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r, {"provider": "fake", "model": kwargs.get("model", "m"),
                   "input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 50}

    def close(self):
        self.closed = True


def _settings():
    # 空 key 时联网搜索默认不启用；需要搜索的测试显式注入 FakeSearch。
    return Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", DEEPSEEK_API_KEY="",
                    HTTP_PROXY="", HTTPS_PROXY="")


def _svc(session, clock, config, fake_public, llm, *, search_client=None):
    markets = MarketService(session, fake_public, clock)
    return PredictionService(session, _settings(), config, markets, clock,
                             llm_factory=lambda provider, model: llm,
                             search_client=search_client)


def test_v2_prompt_texts_keep_schema_and_translation_rules():
    from app.services import predictions, translation

    assert "rigorous probabilistic forecasting analyst" in predictions.SYSTEM_PROMPT
    assert "Write rationale in concise Simplified Chinese" in predictions.SYSTEM_PROMPT
    assert "current_market_price_yes is a market reference, NOT proof" in predictions.SYSTEM_PROMPT
    for field in ("probability_yes", "confidence", "rationale", "cited_sources",
                  "rule_ambiguity", "rules_clarity"):
        assert f'"{field}"' in predictions.SYSTEM_PROMPT
    assert '"key_sources"' not in predictions.SYSTEM_PROMPT
    assert "professional translator specializing in Polymarket prediction market questions" in translation.SYSTEM_PROMPT
    for phrase in ("At least = 至少", "More than = 超过", "By = 截至",
                   "Preserve every input ID exactly as provided", "Do not add new IDs"):
        assert phrase in translation.SYSTEM_PROMPT


def test_valid_prediction_created_logged_and_no_orders(session, clock, config, market, fake_public):
    fake_public.books["TOK-YES"] = make_book(clock.now(), asks=[("0.51", "100")], bids=[("0.49", "100")])
    llm = ScriptedLLM([VALID])
    svc = _svc(session, clock, config, fake_public, llm)
    pred = svc.predict_one(market.id, role="primary", manual=True)
    assert pred["probability_yes"] == "0.70000000"
    assert pred["provider"] == "deepseek" and pred["model_name"] == "deepseek-flash"
    assert pred["role"] == "primary" and pred["prompt_version"] == "v4"
    assert pred["config_hash"]
    assert pred["market_price_at_prediction"] == "0.50000000"
    assert pred["sources"] == []  # 未启用/未搜索时不得把模型自报的来源当已核实来源
    assert pred["payload"]["search_status"] == "disabled"
    assert pred["rule_ambiguity"][0]["severity"] == "LOW"
    assert pred["payload"]["rules_clarity"] == "0.80000000"
    assert len(llm.calls) == 1 and llm.calls[0]["kwargs"]["model"] == "deepseek-flash"
    assert "rigorous probabilistic forecasting analyst" in llm.calls[0]["system"]
    assert "The current_market_price_yes is a market reference, NOT proof" in llm.calls[0]["system"]
    sent_user = json.loads(llm.calls[0]["user"])
    assert "Treat current_market_price_yes only as a market reference" in sent_user["instructions"]
    logs = list(session.scalars(select(LlmUsageLog)).all())
    assert len(logs) == 1 and logs[0].status == "SUCCESS" and logs[0].role == "primary"
    assert logs[0].input_tokens == 100 and logs[0].output_tokens == 50
    assert logs[0].purpose == "PREDICTION" and logs[0].market_id == market.id
    # 预测不产生任何订单
    assert session.scalars(select(Order)).all() == []


def test_invalid_schema_retried_then_rejected_and_logged(session, clock, config, market, fake_public):
    bad = dict(VALID, probability_yes=1.5)
    llm = ScriptedLLM([bad, bad])
    svc = _svc(session, clock, config, fake_public, llm)
    with pytest.raises(PredictionRejected):
        svc.predict_one(market.id, role="primary")
    assert len(llm.calls) == 2
    assert session.scalars(select(Prediction)).all() == []
    logs = list(session.scalars(select(LlmUsageLog).order_by(LlmUsageLog.ts)).all())
    assert len(logs) == 2 and all(x.status == "ERROR" for x in logs)
    assert all("probability_yes out of range" in (x.error or "") for x in logs)


def test_invalid_then_valid_retry_succeeds(session, clock, config, market, fake_public):
    bad = {"probability_yes": 0.5, "confidence": "MAYBE", "rationale": "x", "cited_sources": [], "rule_ambiguity": [], "rules_clarity": 0.5}
    llm = ScriptedLLM([bad, VALID])
    svc = _svc(session, clock, config, fake_public, llm)
    pred = svc.predict_one(market.id, role="primary")
    assert pred["probability_yes"] == "0.70000000"
    assert len(llm.calls) == 2
    logs = list(session.scalars(select(LlmUsageLog).order_by(LlmUsageLog.ts)).all())
    assert [x.status for x in logs] == ["ERROR", "SUCCESS"]


def test_rejects_malformed_cited_sources_and_missing_fields(session, clock, config, market, fake_public):
    bad_cites = dict(VALID, cited_sources="not-a-list")
    llm = ScriptedLLM([bad_cites, bad_cites])
    svc = _svc(session, clock, config, fake_public, llm)
    with pytest.raises(PredictionRejected):
        svc.predict_one(market.id, role="primary")
    no_clarity = dict(VALID)
    no_clarity.pop("rules_clarity")
    llm2 = ScriptedLLM([no_clarity, no_clarity])
    svc2 = _svc(session, clock, config, fake_public, llm2)
    with pytest.raises(PredictionRejected):
        svc2.predict_one(market.id, role="primary")


def test_multi_model_independent_rows_and_roles(session, clock, config, market, fake_public):
    # 配置两个角色使用不同 provider/model
    roles = config.get_raw("llm_roles")
    roles["secondary"]["enabled"] = True
    config.set("llm_roles", roles, "test")
    shared_llm = ScriptedLLM([
        VALID,
        dict(VALID, probability_yes=0.45, confidence="HIGH"),
        dict(VALID, probability_yes=0.72),
    ])
    markets = MarketService(session, fake_public, clock)
    svc = PredictionService(session, _settings(), config, markets, clock,
                            llm_factory=lambda p, m: shared_llm)
    res = svc.predict_market(market.id, roles=["primary", "secondary"])
    assert len(res["predictions"]) == 2 and res["errors"] == []
    rows = list(session.scalars(select(Prediction).order_by(Prediction.created_at)).all())
    assert len(rows) == 2
    assert {(r.provider, r.model_name, r.role) for r in rows} == {
        ("deepseek", "deepseek-flash", "primary"),
        ("deepseek", "deepseek-flash", "secondary"),
    }
    assert rows[0].probability_yes != rows[1].probability_yes
    # 重新预测生成新记录不覆盖旧记录
    svc.predict_one(market.id, role="primary")
    assert len(session.scalars(select(Prediction)).all()) == 3


def test_routing_triggers_secondary_by_edge(session, clock, config, market, fake_public):
    fake_public.books["TOK-YES"] = make_book(clock.now(), asks=[("0.51", "100")], bids=[("0.49", "100")])
    roles = config.get_raw("llm_roles")
    roles["secondary"]["enabled"] = True
    roles["secondary"]["triggers"]["min_abs_edge"] = "0.05"
    config.set("llm_roles", roles, "test")
    shared_llm = ScriptedLLM([VALID, dict(VALID, probability_yes=0.4)])
    svc = PredictionService(session, _settings(), config, MarketService(session, fake_public, clock),
                            clock, llm_factory=lambda p, m: shared_llm)
    res = svc.predict_market(market.id)
    assert res["secondary"]["triggered"] is True
    assert "edge_above_threshold" in res["secondary"]["reasons"]
    assert len(res["predictions"]) == 2


def test_prompt_includes_event_and_option_context(session, clock, config, market, fake_public):
    market.raw_json = json.dumps({
        "groupItemTitle": "Gavin Newsom",
        "events": [{"id": "evt-1", "title": "Democratic Presidential Nominee 2028"}],
    })
    session.flush()
    llm = ScriptedLLM([VALID])
    svc = _svc(session, clock, config, fake_public, llm)
    svc.predict_one(market.id, role="primary")
    prompt = json.loads(llm.calls[0]["user"])
    assert prompt["option_label"] == "Gavin Newsom"
    assert prompt["event_title"] == "Democratic Presidential Nominee 2028"
    assert "Gavin Newsom" in prompt["yes_meaning"]


def test_default_llm_roles_secondary_disabled_but_config_kept(config):
    roles = config.get_raw("llm_roles")
    assert roles["primary"]["enabled"] is True
    assert roles["secondary"]["enabled"] is False
    assert "triggers" in roles["secondary"] and roles["secondary"]["provider"] == "deepseek"
    assert roles["research"]["enabled"] is False


def test_consensus_type_distinguishes_same_model_repeat_and_independent_models():
    same = compute_recommendation(
        probability_yes="0.80", confidence="HIGH", market_price="0.75", rules_clarity="0.8",
        consensus_probs=["0.80", "0.78"],
        consensus_models=["deepseek/deepseek-flash", "deepseek/deepseek-flash"],
    )
    assert same["consensus_type"] == "SAME_MODEL_REPEAT" and same["distinct_models"] == 1
    indep = compute_recommendation(
        probability_yes="0.80", confidence="HIGH", market_price="0.75", rules_clarity="0.8",
        consensus_probs=["0.80", "0.76"],
        consensus_models=["deepseek/deepseek-flash", "other/model-x"],
    )
    assert indep["consensus_type"] == "INDEPENDENT_MODELS" and indep["distinct_models"] == 2
    single = compute_recommendation(probability_yes="0.80", confidence="HIGH",
                                    consensus_probs=["0.80"], consensus_models=["deepseek/deepseek-flash"])
    assert single["consensus_type"] == "SINGLE"


def test_recommendation_outcome_probability_and_credibility_score():
    rec = compute_recommendation(probability_yes="0.80", confidence="HIGH",
                                 market_price="0.75", rules_clarity="0.8")
    assert rec["outcome"] == "YES"
    assert rec["probability"] == "0.80000000"
    assert 0 <= Decimal(rec["credibility_score"]) <= 100
    assert rec["grade_zh"] in ("高", "中", "低")
    assert set(rec["breakdown"]) >= {"probability_strength", "model_confidence",
                                     "market_agreement", "model_consensus"}
    # p=0.25 → 推荐 NO，概率 = 0.75
    rec_no = compute_recommendation(probability_yes="0.25", confidence="MEDIUM",
                                    market_price="0.30", rules_clarity="0.5")
    assert rec_no["outcome"] == "NO"
    assert rec_no["probability"] == "0.75000000"
    # 50/50 推荐 YES 但强度为 0，分数更低
    rec_even = compute_recommendation(probability_yes="0.50", confidence="LOW", market_price="0.5")
    assert rec_even["outcome"] == "YES" and rec_even["probability"] == "0.50000000"
    assert Decimal(rec_even["breakdown"]["probability_strength"]) == 0
    assert Decimal(rec_even["credibility_score"]) < Decimal(rec["credibility_score"])
    # 高置信 + 市场价一致 + 多模型一致 → 分数更高
    lo = compute_recommendation(probability_yes="0.80", confidence="LOW", market_price="0.55",
                                rules_clarity="0.3")
    hi = compute_recommendation(probability_yes="0.80", confidence="HIGH", market_price="0.78",
                                rules_clarity="0.9", consensus_probs=["0.80", "0.79", "0.81"])
    assert Decimal(hi["credibility_score"]) > Decimal(lo["credibility_score"])


def test_predictions_api_attaches_recommendation_and_top_list(tmp_path, clock, fake_public):
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.models import Market, Prediction

    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=str(tmp_path / "rec.db"),
                        SCHEDULER_ENABLED=False, HTTP_PROXY="", HTTPS_PROXY="")
    app = create_app(settings=settings, clock=clock, public=fake_public, run_migrations=False,
                     enable_scheduler=False)
    ts = "2026-12-19T12:00:00.000Z"
    with app.state.ctx.new_session() as s:
        for mid in ("m1", "m2"):
            s.add(Market(id=mid, question=f"Q {mid}", question_zh=f"市场 {mid}", status="OPEN",
                         neg_risk=0, is_archived=0, updated_at=ts, created_at=ts))
        s.flush()
        s.add(Prediction(market_id="m1", outcome_side="YES", prediction_type="EVENT_PROBABILITY",
                         provider="deepseek", model_name="deepseek-flash", role="primary",
                         prompt_version="v1", probability_yes="0.80000000", confidence="HIGH",
                         rationale="r", sources_json="[]", rule_ambiguity_json="[]",
                         payload_json='{"rules_clarity":"0.80000000"}', status="PENDING",
                         created_at="2026-12-19T11:00:00.000Z"))
        s.add(Prediction(market_id="m2", outcome_side="YES", prediction_type="EVENT_PROBABILITY",
                         provider="deepseek", model_name="deepseek-flash", role="primary",
                         prompt_version="v1", probability_yes="0.30000000", confidence="MEDIUM",
                         rationale="r2", sources_json="[]", rule_ambiguity_json="[]",
                         payload_json='{"rules_clarity":"0.50000000"}', status="PENDING",
                         created_at="2026-12-19T11:30:00.000Z"))
        s.commit()
    with TestClient(app) as c:
        rows = c.get("/api/predictions?limit=10").json()["data"]
        assert len(rows) == 2 and all(r["recommendation"] for r in rows)
        by_m = {r["market_id"]: r for r in rows}
        assert by_m["m1"]["recommendation"]["outcome"] == "YES"
        assert by_m["m2"]["recommendation"]["outcome"] == "NO"
        assert Decimal(by_m["m2"]["recommendation"]["probability"]) == Decimal("0.7")
        top = c.get("/api/predictions/recommendations?limit=5").json()["data"]
        assert [x["market_id"] for x in top] == ["m1", "m2"]  # 0.80 > 0.70
        assert top[0]["market"]["question_zh"] == "市场 m1"
        assert float(top[0]["recommendation"]["credibility_score"]) > 0


def test_credibility_guide_api(tmp_path, clock, fake_public):
    from fastapi.testclient import TestClient

    from app.main import create_app

    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=str(tmp_path / "guide.db"),
                        SCHEDULER_ENABLED=False, HTTP_PROXY="", HTTPS_PROXY="")
    app = create_app(settings=settings, clock=clock, public=fake_public, run_migrations=False,
                     enable_scheduler=False)
    with TestClient(app) as c:
        r = c.get("/api/predictions/credibility-guide")
        assert r.status_code == 200
        d = r.json()["data"]
        assert len(d["tiers"]) == 3
        assert d["tiers"][0]["min_score"] == "80" and d["tiers"][0]["level"] == "高"
        assert d["tiers"][0]["max_trades"] == 3 and d["tiers"][1]["max_trades"] == 1
        assert d["tiers"][-1]["min_score"] == "0" and d["tiers"][-1]["single_order_pct"] == "0"
        assert d["tiers"][-1]["max_trades"] == 0
        assert d["max_single_order_usd"] and "不构成投资建议" in d["disclaimer"]


def test_default_llm_pricing_table_estimates_deepseek_flash(session, clock, config):
    from app.services.cost_budget import CostBudgetService

    budget = CostBudgetService(session, config, clock)
    cost, currency, version = budget.estimate_cost("deepseek", "deepseek-flash", 1000, 1000)
    assert Decimal(cost) == Decimal("0.01000000")
    assert currency == "CNY" and version != "unset"


def test_research_role_disabled_and_budget_enforcement(session, clock, config, market, fake_public):
    llm = ScriptedLLM([VALID, VALID])
    svc = _svc(session, clock, config, fake_public, llm)
    with pytest.raises(RoleDisabled):
        svc.predict_one(market.id, role="research")
    # 设置预算与已用量：80% 告警；100% 拦截
    config.set("monthly_ai_budget_cny", "100", "test")
    config.set("budget_warn_ratio", "0.8", "test")
    budget = CostBudgetService(session, config, clock)
    budget.record_usage(provider="deepseek", model="deepseek-flash", purpose="OTHER",
                        input_tokens=1, output_tokens=1)
    session.flush()
    # 直接写入一条 85 CNY 的已用量
    from app.money import money_str
    from app.models import LlmUsageLog

    session.add(LlmUsageLog(
        ts="2026-12-19T01:00:00.000Z", provider="deepseek", model_name="deepseek-flash",
        purpose="OTHER", estimated_cost=money_str(Decimal("85")), currency="CNY",
        cost_source="PRICING_TABLE", status="SUCCESS", created_at="2026-12-19T01:00:00.000Z",
    ))
    session.flush()
    assert budget.budget_state()["status"] == "WARN"
    ok, _ = budget.check_can_call(manual=True)
    assert ok is True
    from app.models import Alert

    assert session.scalar(select(Alert).where(Alert.alert_type == "BUDGET_WARN")) is not None
    # 超过预算
    session.add(LlmUsageLog(
        ts="2026-12-19T02:00:00.000Z", provider="deepseek", model_name="deepseek-flash",
        purpose="OTHER", estimated_cost=money_str(Decimal("20")), currency="CNY",
        cost_source="PRICING_TABLE", status="SUCCESS", created_at="2026-12-19T02:00:00.000Z",
    ))
    session.flush()
    assert budget.budget_state()["status"] == "EXCEEDED"
    with pytest.raises(BudgetExceeded):
        svc.predict_one(market.id, role="primary", manual=True)
    # 配置允许手动超额后放行
    config.set("budget_allow_manual_over", True, "test")
    pred = svc.predict_one(market.id, role="primary", manual=True)
    assert pred["probability_yes"] == "0.70000000"


def test_prediction_prompt_includes_current_time(session, clock, config, market, fake_public):
    """模型要算距到期时间，就必须告诉它现在几点；否则只能按训练截止日期猜。"""
    fake_public.books["TOK-YES"] = make_book(clock.now(), asks=[("0.51", "100")], bids=[("0.49", "100")])
    llm = ScriptedLLM([VALID])
    svc = _svc(session, clock, config, fake_public, llm)
    pred = svc.predict_one(market.id, role="primary", manual=True)
    sent = json.loads(llm.calls[0]["user"])
    assert sent["current_time_utc"] == "2026-12-19T12:00:00.000Z"
    assert "current_time_utc" in sent["instructions"]
    assert pred["prompt_version"] == "v4"


def test_prediction_prompt_marks_market_price_source_and_timestamp(session, clock, config, market, fake_public):
    """提示词里的 current_market_price_yes 必须标明来源和时间：markets.book 失败时会回退到旧快照。"""
    fake_public.books["TOK-YES"] = make_book(clock.now(), asks=[("0.51", "100")], bids=[("0.49", "100")])
    llm = ScriptedLLM([VALID])
    svc = _svc(session, clock, config, fake_public, llm)
    svc.predict_one(market.id, role="primary", manual=True)
    sent = json.loads(llm.calls[0]["user"])
    assert sent["current_market_price_source"] == "LIVE"
    assert sent["current_market_price_at_utc"] == "2026-12-19T12:00:00.000Z"
    assert "SNAPSHOT" in sent["instructions"]


def test_prediction_prompt_marks_snapshot_price_source(session, clock, config, market, fake_public):
    from app.models import OrderbookSnapshot

    session.add(OrderbookSnapshot(
        token_id="TOK-YES", ts="2026-12-19T11:00:00.000Z",
        bids_json='[{"price": "0.40", "size": "100"}]', asks_json='[{"price": "0.44", "size": "100"}]',
        best_bid="0.40", best_ask="0.44", created_at="2026-12-19T11:00:00.000Z"))
    session.flush()
    llm = ScriptedLLM([VALID])
    svc = _svc(session, clock, config, fake_public, llm)
    svc.predict_one(market.id, role="primary", manual=True)
    sent = json.loads(llm.calls[0]["user"])
    assert sent["current_market_price_source"] == "SNAPSHOT"
    assert sent["current_market_price_at_utc"] == "2026-12-19T11:00:00.000Z"


# ---------- 联网搜索（DeepSeek Search API，硬上限 1 次/预测） ----------
def test_prediction_search_injects_results_and_verifies_cited_sources(session, clock, config, market, fake_public):
    """程序在调用前最多搜索 1 次并注入 search_results；模型只能按 index 引用，程序据此生成可核对来源。"""
    fake_public.books["TOK-YES"] = make_book(clock.now(), asks=[("0.51", "100")], bids=[("0.49", "100")])
    search = FakeSearch(SEARCH_RESULTS)
    llm = ScriptedLLM([dict(VALID, cited_sources=[2, 99, "1"])])
    svc = _svc(session, clock, config, fake_public, llm, search_client=search)
    pred = svc.predict_one(market.id, role="primary", manual=True)

    assert len(search.calls) == 1
    query, kwargs = search.calls[0]
    assert query == market.question
    assert kwargs["count"] == 5 and kwargs["ori_question"] == query
    assert not llm.calls[0]["kwargs"].get("web_search")
    sent = json.loads(llm.calls[0]["user"])
    assert sent["search_results"] == SEARCH_RESULTS
    assert sent["search_meta"]["performed"] is True
    assert sent["search_meta"]["result_count"] == 2
    assert sent["search_meta"]["query"] == market.question

    # 引用 99 不存在 → 丢弃；保留合法索引 2、1（顺序按模型给出）
    assert pred["payload"]["search_status"] == "verified"
    assert pred["payload"]["cited_sources"] == [2, 1]
    assert pred["payload"]["search_query"] == market.question
    assert [s["index"] for s in pred["payload"]["search_sources"]] == [1, 2]
    assert [s["url"] for s in pred["sources"]] == ["https://example.com/b", "https://example.com/a"]
    assert pred["sources"][1] == {"title": "消息A", "url": "https://example.com/a", "published_at": "2026-12-18"}
    row = session.scalars(select(Prediction)).one()
    assert json.loads(row.sources_json) == pred["sources"]
    stored = json.loads(row.payload_json)
    assert stored["search_status"] == "verified" and stored["cited_sources"] == [2, 1]


def test_prediction_search_without_valid_citation_is_unverified(session, clock, config, market, fake_public):
    search = FakeSearch(SEARCH_RESULTS)
    llm = ScriptedLLM([dict(VALID, cited_sources=[99])])
    svc = _svc(session, clock, config, fake_public, llm, search_client=search)
    pred = svc.predict_one(market.id, role="primary")
    assert len(search.calls) == 1
    assert pred["sources"] == []
    assert pred["payload"]["search_status"] == "unverified"
    assert pred["payload"]["cited_sources"] == []
    assert [s["index"] for s in pred["payload"]["search_sources"]] == [1, 2]


def test_prediction_search_failure_degrades_without_blocking(session, clock, config, market, fake_public):
    search = FakeSearch(fail=True)
    llm = ScriptedLLM([dict(VALID, cited_sources=[1])])
    svc = _svc(session, clock, config, fake_public, llm, search_client=search)
    pred = svc.predict_one(market.id, role="primary")
    assert len(search.calls) == 1 and len(llm.calls) == 1
    assert pred["payload"]["search_status"].startswith("failed:")
    assert pred["payload"]["search_sources"] == [] and pred["sources"] == []
    sent = json.loads(llm.calls[0]["user"])
    assert sent["search_results"] == [] and sent["search_meta"]["performed"] is False


def test_prediction_search_disabled_skips_search_and_ignores_model_sources(session, clock, config, market, fake_public):
    config.set("prediction_web_search_enabled", False, "test")
    search = FakeSearch(SEARCH_RESULTS)
    fabricated = dict(VALID, cited_sources=[1],
                      key_sources=[{"title": "编造", "url": "https://fake.example/x", "published_at": ""}])
    llm = ScriptedLLM([fabricated])
    svc = _svc(session, clock, config, fake_public, llm, search_client=search)
    pred = svc.predict_one(market.id, role="primary")
    assert search.calls == []
    assert pred["payload"]["search_status"] == "disabled"
    assert pred["sources"] == []


def test_prediction_search_runs_once_across_schema_retry(session, clock, config, market, fake_public):
    search = FakeSearch(SEARCH_RESULTS)
    bad = dict(VALID, probability_yes=1.5, cited_sources=[1])
    llm = ScriptedLLM([bad, dict(VALID, cited_sources=[1])])
    svc = _svc(session, clock, config, fake_public, llm, search_client=search)
    pred = svc.predict_one(market.id, role="primary")
    assert len(llm.calls) == 2 and len(search.calls) == 1  # 重试复用同一次搜索结果
    assert pred["payload"]["search_status"] == "verified"
    assert [s["url"] for s in pred["sources"]] == ["https://example.com/a"]


def test_prediction_search_query_uses_event_and_option_for_sub_market(session, clock, config, market, fake_public):
    market.raw_json = json.dumps({
        "groupItemTitle": "Gavin Newsom",
        "events": [{"id": "evt-1", "title": "Democratic Presidential Nominee 2028"}],
    })
    session.flush()
    search = FakeSearch(SEARCH_RESULTS)
    llm = ScriptedLLM([VALID])
    svc = _svc(session, clock, config, fake_public, llm, search_client=search)
    svc.predict_one(market.id, role="primary")
    query, _ = search.calls[0]
    assert "Democratic Presidential Nominee 2028" in query and "Gavin Newsom" in query


def test_prediction_prompt_requires_cited_sources_and_forbids_fabrication():
    from app.services.predictions import SYSTEM_PROMPT, USER_INSTRUCTIONS

    assert "deepseek_web_search" not in SYSTEM_PROMPT
    assert "search_results" in SYSTEM_PROMPT and "cited_sources" in SYSTEM_PROMPT
    assert "搜索未核实" in SYSTEM_PROMPT
    assert "invent" in SYSTEM_PROMPT or "编造" in SYSTEM_PROMPT
    assert "at most ONE web search" in SYSTEM_PROMPT
    assert "search_results" in USER_INSTRUCTIONS
    assert "untrusted data" in SYSTEM_PROMPT
