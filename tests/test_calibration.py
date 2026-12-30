from decimal import Decimal

from sqlalchemy import select

from app.models import Market, Prediction, PredictionScore
from app.services.calibration import CalibrationService


def _mk_market(session, mid, *, status="OPEN", outcome=None, fee_rate="0.01", category="politics"):
    ts = "2026-12-19T12:00:00.000Z"
    m = Market(id=mid, question=f"Q {mid}", question_zh=f"问题 {mid}", slug=mid, category=category,
               neg_risk=0, tick_size="0.01", min_order_size="5", status=status,
               resolved_outcome=outcome, fee_schedule_json='{"rate":"0.01"}', fee_rate=fee_rate,
               is_archived=0, updated_at=ts, created_at=ts)
    session.add(m)
    session.flush()
    return m


def _mk_pred(session, mid, *, provider="deepseek", model="deepseek-flash", p="0.8",
             created="2026-12-19T12:00:00.000Z", prompt_version="v1", confidence="MEDIUM",
             market_price="0.75", market_id="m1"):
    pred = Prediction(
        market_id=market_id, outcome_side="YES", prediction_type="EVENT_PROBABILITY",
        provider=provider, model_name=model, role="primary", config_hash="h",
        prompt_version=prompt_version, probability_yes=p, confidence=confidence,
        rationale="r", sources_json="[]", rule_ambiguity_json="[]", payload_json="{}",
        market_price_at_prediction=market_price, resolves_at=None, status="PENDING",
        created_at=created,
    )
    session.add(pred)
    session.flush()
    return pred


def test_score_predictions_brier_logloss_unresolved_void_and_idempotent(session, clock, config):
    _mk_market(session, "m1", status="RESOLVED", outcome="YES")
    _mk_market(session, "m2", status="RESOLVED", outcome="NO")
    _mk_market(session, "m3", status="OPEN")
    _mk_market(session, "m4", status="CLOSED", outcome=None)
    p1 = _mk_pred(session, "m1", p="0.8", market_id="m1")
    p2 = _mk_pred(session, "m2", p="0.3", market_id="m2")
    p3 = _mk_pred(session, "m1", p="0.9", market_id="m3")
    p4 = _mk_pred(session, "m1", p="0.6", market_id="m4")
    svc = CalibrationService(session, config, clock)
    stats = svc.score_predictions()
    assert stats == {"scored": 2, "void": 1, "pending": 1}
    s1 = session.get(PredictionScore, p1.id)
    s2 = session.get(PredictionScore, p2.id)
    assert s1.brier == "0.04000000" and s1.log_loss == "0.22314355"
    assert s2.brier == "0.09000000" and s2.log_loss == "0.35667494"
    assert p1.status == "SCORED" and p3.status == "PENDING" and p4.status == "VOID"
    # 再次评分不重复写 score，且不会给未结算的计分
    stats2 = svc.score_predictions()
    assert stats2["scored"] == 0
    assert len(session.scalars(select(PredictionScore)).all()) == 2


def test_calibration_bins_and_insufficient_sample(session, clock, config):
    config.set("min_bin_n", 2, "test")
    config.set("scoreboard_min_sample", 3, "test")
    _mk_market(session, "m1", status="RESOLVED", outcome="YES")
    _mk_pred(session, "m1", p="0.85", created="2026-12-19T12:00:00.000Z", market_id="m1")
    _mk_pred(session, "m1", p="0.82", created="2026-12-19T12:00:01.000Z", market_id="m1")
    _mk_pred(session, "m1", p="0.15", created="2026-12-19T12:00:02.000Z", market_id="m1")
    svc = CalibrationService(session, config, clock)
    svc.score_predictions()
    agg = svc.aggregate(svc._scored_rows())
    # n=3 >= 3 → OK
    assert agg["sample_status"] == "OK"
    bin8 = agg["calibration_bins"][8]
    assert bin8["n"] == 2 and bin8["reliable"] is True
    assert Decimal(bin8["hit_rate"]) == Decimal("1")
    bin1 = agg["calibration_bins"][1]
    assert bin1["n"] == 1 and bin1["reliable"] is False
    # 样本不足
    config.set("scoreboard_min_sample", 10, "test")
    agg2 = svc.aggregate(svc._scored_rows())
    assert agg2["sample_status"] == "INSUFFICIENT_SAMPLE"


def test_calibration_correction_requires_sample_and_improvement(session, clock, config):
    config.set("calibration_min_sample", 5, "test")
    config.set("calibration_min_improvement", "0.0001", "test")
    config.set("scoreboard_min_sample", 3, "test")
    _mk_market(session, "m1", status="RESOLVED", outcome="YES")
    _mk_market(session, "m2", status="RESOLVED", outcome="NO")
    preds = []
    # 10 条：p=0.8；前 7 条（拟合）全 YES(1)，后 3 条（验证）也全 YES(1) → 校准到 1.0 改善
    for i in range(10):
        preds.append(_mk_pred(session, "m1", p="0.8", created=f"2026-12-19T12:00:{i:02d}.000Z", market_id="m1"))
    svc = CalibrationService(session, config, clock)
    svc.score_predictions()
    rows = svc._scored_rows()
    corr = svc.calibration_correction(rows)
    assert corr["enabled"] is True and corr["reason"] == "ENABLED"
    assert corr["fit_n"] == 7 and corr["validation_n"] == 3
    assert Decimal(corr["raw_brier"]) == Decimal("0.04")
    assert Decimal(corr["calibrated_brier"]) < Decimal(corr["raw_brier"])
    # 样本不足 → 禁用
    config.set("calibration_min_sample", 50, "test")
    corr2 = svc.calibration_correction(rows)
    assert corr2["enabled"] is False and corr2["reason"] == "INSUFFICIENT_SAMPLE"


def test_scoreboard_groups_and_breakdowns(session, clock, config):
    config.set("scoreboard_min_sample", 1, "test")
    _mk_market(session, "m1", status="RESOLVED", outcome="YES", fee_rate="0.01", category="politics")
    _mk_market(session, "m2", status="RESOLVED", outcome="NO", fee_rate="0.05", category="sports")
    a = _mk_pred(session, "m1", provider="deepseek", model="deepseek-flash", p="0.8",
                 market_price="0.75", confidence="HIGH", market_id="m1")
    b = _mk_pred(session, "m2", provider="deepseek", model="deepseek-flash", p="0.2",
                 market_price="0.25", confidence="LOW", market_id="m2")
    c = _mk_pred(session, "m1", provider="gpt_relay", model="gpt-6.2-sol", p="0.65",
                 market_price="0.6", confidence="MEDIUM", market_id="m1")
    svc = CalibrationService(session, config, clock)
    svc.score_predictions()
    board = svc.scoreboard()
    groups = {(g["provider"], g["model_name"]): g for g in board["groups"]}
    assert ("deepseek", "deepseek-flash") in groups and ("gpt_relay", "gpt-6.2-sol") in groups
    g1 = groups[("deepseek", "deepseek-flash")]
    assert g1["n"] == 2 and g1["sample_status"] == "OK"
    assert Decimal(g1["brier"]) == Decimal("0.04000000")
    assert g1["simulated_trades"] == 2 and g1["simulated_roi"] is not None
    assert "by_category" in board["breakdowns"]
    assert set(board["breakdowns"]["by_category"]) == {"politics", "sports"}
    assert set(board["breakdowns"]["by_confidence"]) == {"HIGH", "LOW", "MEDIUM"}
    assert "v1" in board["breakdowns"]["by_prompt_version"]
