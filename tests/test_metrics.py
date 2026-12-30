from decimal import Decimal

from app.money import D
from app.services.metrics import brier, log_loss, max_drawdown_from_curve, net_edge_calc, performance_metrics


def test_net_edge_reference_sample():
    r = net_edge_calc(Decimal("0.70"), Decimal("0.55"), Decimal("0.02"))
    assert r.fee_per_share == Decimal("0.00495000")
    assert r.net_cost_per_share == Decimal("0.55495000")
    assert r.net_edge == Decimal("0.14505000")
    assert r.expected_roi_per_share == Decimal("0.26137490")


def test_brier_and_log_loss_reference_samples():
    assert brier(Decimal("0.8"), 1) == Decimal("0.04000000")
    assert brier(Decimal("0.3"), 0) == Decimal("0.09000000")
    assert log_loss(Decimal("0.8"), 1) == Decimal("0.22314355")
    assert log_loss(Decimal("0.3"), 0) == Decimal("0.35667494")
    # 边界 p=0/1 截断到 [1e-6, 1-1e-6]
    assert log_loss(Decimal("1"), 0) > Decimal("13")
    assert log_loss(Decimal("0"), 1) > Decimal("13")


def test_ev_metrics_reference_sample():
    trades = [
        {"realized_pnl": "2", "cost_basis": "10", "closed_at": "2026-01-01T00:00:00.000Z"},
        {"realized_pnl": "-1", "cost_basis": "10", "closed_at": "2026-01-02T00:00:00.000Z"},
        {"realized_pnl": "0.5", "cost_basis": "5", "closed_at": "2026-01-03T00:00:00.000Z"},
    ]
    m = performance_metrics(trades)
    assert m["closed_trade_count"] == 3
    assert m["ev_usd_per_trade"] == Decimal("0.50000000")
    assert m["ev_roi_per_trade"] == Decimal("0.06666667")
    assert m["roi_total"] == Decimal("1.5") / Decimal("25")
    assert m["win_rate"] == Decimal("0.66666667")
    assert m["profit_factor"] == Decimal("2.50000000")
    assert m["max_drawdown_abs"] == Decimal("1.00000000")
    assert m["max_drawdown_pct"] == Decimal("0.50000000")
    assert m["single_trade_concentration"] == Decimal("0.80000000")


def test_max_drawdown_peak_non_positive_gives_null_pct():
    r = max_drawdown_from_curve([Decimal("-1"), Decimal("-3"), Decimal("-2")])
    assert r["max_drawdown_abs"] == Decimal("2.00000000")
    assert r["max_drawdown_pct"] is None
    assert r["max_drawdown_basis"] == "equity_curve"


def test_empty_metrics_insufficient_sample():
    m = performance_metrics([])
    assert m["sample_status"] == "INSUFFICIENT_SAMPLE"
    assert m["ev_usd_per_trade"] is None


def test_float_rejected_for_money():
    import pytest

    with pytest.raises(TypeError):
        D(0.1)
