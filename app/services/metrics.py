"""统一指标口径（06_STRATEGY_SPEC.md）。

- net_edge / fee_per_share / expected_roi_per_share  (§3)
- brier / log_loss (§4)
- ev_usd_per_trade / ev_roi_per_trade / roi_total / win_rate / profit_factor /
  max_drawdown_abs / max_drawdown_pct / single_trade_concentration (§2.2)
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Sequence

from app.money import D, ZERO, q8
from app.services.fees import fee_per_share


@dataclass(frozen=True)
class NetEdgeResult:
    p_exec: Decimal
    fee_per_share: Decimal
    net_cost_per_share: Decimal
    net_edge: Decimal
    expected_roi_per_share: Decimal


def net_edge_calc(p_model: Decimal | str, p_exec: Decimal | str, fee_rate: Decimal | str) -> NetEdgeResult:
    pm = D(p_model)
    pe = D(p_exec)
    fps = fee_per_share(fee_rate, pe)
    net_cost = pe + fps
    edge = q8(pm - net_cost)
    roi = q8(edge / net_cost) if net_cost > 0 else ZERO
    return NetEdgeResult(pe, fps, q8(net_cost), edge, roi)


def brier(p: float | Decimal, o: int) -> Decimal:
    pp = float(D(p) if not isinstance(p, float) else D(str(p)))
    return q8(Decimal(str((pp - o) ** 2)))


def log_loss(p: float | Decimal, o: int) -> Decimal:
    pp = float(D(p) if not isinstance(p, float) else D(str(p)))
    eps = 1e-6
    pp = min(max(pp, eps), 1 - eps)
    val = -(o * math.log(pp) + (1 - o) * math.log(1 - pp))
    return q8(Decimal(str(val)))


def _max_drawdown(curve: Sequence[Decimal]) -> tuple[Decimal | None, Decimal | None]:
    peak: Decimal | None = None
    max_abs = ZERO
    max_pct: Decimal | None = None
    for v in curve:
        if peak is None or v > peak:
            peak = v
        dd = peak - v
        if dd > max_abs:
            max_abs = dd
        if peak > 0:
            pct = dd / peak
            if max_pct is None or pct > max_pct:
                max_pct = pct
    return (q8(max_abs), q8(max_pct) if max_pct is not None else None)


def max_drawdown_from_curve(values: Sequence[Decimal | str]) -> dict[str, Any]:
    curve = [D(v) for v in values]
    abs_dd, pct = _max_drawdown(curve)
    return {
        "max_drawdown_abs": abs_dd if abs_dd is not None else ZERO,
        "max_drawdown_pct": pct,
        "max_drawdown_basis": "equity_curve",
    }


def performance_metrics(closed_trades: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """closed_trades 按 closed_at 升序，每条含 realized_pnl, cost_basis, closed_at。

    未平仓不计入；N=0 时返回 INSUFFICIENT_SAMPLE。
    """
    trades = sorted(closed_trades, key=lambda t: t.get("closed_at", ""))
    n = len(trades)
    if n == 0:
        return {
            "closed_trade_count": 0,
            "sample_status": "INSUFFICIENT_SAMPLE",
            "ev_usd_per_trade": None,
            "ev_roi_per_trade": None,
            "roi_total": None,
            "win_rate": None,
            "profit_factor": None,
            "max_drawdown_abs": None,
            "max_drawdown_pct": None,
            "max_drawdown_basis": "realized_curve",
            "single_trade_concentration": None,
        }
    pnls = [D(t["realized_pnl"]) for t in trades]
    bases = [D(t["cost_basis"]) for t in trades]
    total = sum(pnls, ZERO)
    total_cost = sum(bases, ZERO)
    rois = [p / b for p, b in zip(pnls, bases) if b > 0]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    cum = [ZERO]  # 累计已实现净收益曲线起点 0（06 §2.2.1）
    running = ZERO
    for p in pnls:
        running += p
        cum.append(running)
    abs_dd, pct = _max_drawdown(cum)
    pos_sum = sum(wins, ZERO)
    neg_sum = -sum(losses, ZERO)
    if neg_sum == 0:
        profit_factor: Decimal | str = "inf"
    else:
        profit_factor = q8(pos_sum / neg_sum)
    return {
        "closed_trade_count": n,
        "sample_status": "OK",
        "ev_usd_per_trade": q8(total / n),
        "ev_roi_per_trade": q8(sum(rois, ZERO) / n) if rois else None,
        "roi_total": q8(total / total_cost) if total_cost > 0 else None,
        "win_rate": q8(Decimal(len(wins)) / n),
        "profit_factor": profit_factor,
        "max_drawdown_abs": abs_dd if abs_dd is not None else ZERO,
        "max_drawdown_pct": pct,
        "max_drawdown_basis": "realized_curve",
        "single_trade_concentration": q8(max(pos_sum, ZERO) and max(wins) / pos_sum) if pos_sum > 0 else None,
    }
