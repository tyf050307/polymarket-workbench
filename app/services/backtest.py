"""策略回测引擎与 walk-forward（Phase 4 / LAB-02、06 §6.3、08 §7）。

- 计入手续费与保守滑点模型（历史盘口缺失时），并在 assumptions_json 标注。
- 严格 point-in-time：成交价只用信号时间 + 延迟之后的第一条价格，不使用未来信息。
- 所有指标复用 06 §2 口径；样本不足标 INSUFFICIENT_SAMPLE。
- 回测模块不导入任何真实下单模块，不产生订单。
"""
from __future__ import annotations

import json
from datetime import timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock, iso, now_iso, parse_iso
from app.config import Settings
from app.errors import NotFound
from app.models import BacktestRun, Market, MarketSnapshot, MarketToken, StrategySignal
from app.money import D, ZERO, money_str, q8
from app.services.config_service import ConfigService
from app.services.fees import fee_est
from app.services.metrics import max_drawdown_from_curve, performance_metrics


def _slippage(model: dict[str, Any] | None, size: Decimal) -> Decimal:
    if not model:
        return ZERO
    spread = D(str(model.get("spread_per_share", "0"))) / Decimal("2")
    impact = D(str(model.get("depth_impact_per_100", "0"))) * (size / Decimal("100"))
    return q8(spread + impact)


def run_backtest(
    signals: list[dict[str, Any]],
    price_series: dict[str, list[tuple[str, Decimal]]],
    resolutions: dict[str, int | None],
    *,
    fee_rate: Decimal = Decimal("0.01"),
    size: Decimal = Decimal("10"),
    delay_sec: int = 0,
    exit_after_sec: int | None = None,
    slippage_model: dict[str, Any] | None = None,
    initial_capital: Decimal = Decimal("1000"),
    min_trades: int = 5,
) -> dict[str, Any]:
    ordered = sorted(signals, key=lambda s: s["signal_time"])
    strict_trades: list[dict[str, Any]] = []
    exploratory_trades: list[dict[str, Any]] = []
    skipped = {"no_price": 0, "unresolved": 0, "invalid": 0}
    used_ref_price = 0
    used_slippage = _slippage(slippage_model, size)
    series_sorted: dict[str, list[tuple[Any, Decimal]]] = {}
    for tok, pts in price_series.items():
        parsed = []
        for ts, px in pts:
            dt = parse_iso(ts) if isinstance(ts, str) else ts
            if dt is not None:
                parsed.append((dt, D(px)))
        parsed.sort(key=lambda x: x[0])
        series_sorted[tok] = parsed

    for sig in ordered:
        token = sig.get("token_id")
        side = str(sig.get("side") or "BUY").upper()
        if side != "BUY":
            continue
        sig_dt = parse_iso(sig["signal_time"])
        if sig_dt is None:
            skipped["invalid"] += 1
            continue
        target = sig_dt + timedelta(seconds=delay_sec)
        pts = series_sorted.get(token, [])
        entry_dt = None
        entry_base: Decimal | None = None
        from_ref = False
        # 严格口径：只接受信号时间之后（且满足 delay）的真实存档价格
        for ts, px in pts:
            if ts > sig_dt and ts >= target and px > 0:
                entry_dt, entry_base = ts, px
                break
        # 参考价回退：找不到后续价格时才使用信号参考价，单独归入探索结果
        if entry_base is None and sig.get("ref_price") not in (None, ""):
            entry_base = D(str(sig["ref_price"]))
            entry_dt = sig_dt if sig_dt >= target else target
            from_ref = True
            used_ref_price += 1
        if entry_base is None or entry_dt is None:
            skipped["no_price"] += 1
            continue
        entry_price = entry_base + used_slippage
        if not (Decimal("0") < entry_price < Decimal("1")):
            skipped["invalid"] += 1
            continue
        buy_fee = fee_est(size, fee_rate, entry_price)
        cost = q8(size * entry_price + buy_fee)

        close_dt = None
        proceeds = None
        close_reason = None
        if exit_after_sec is not None:
            exit_target = entry_dt + timedelta(seconds=exit_after_sec)
            for ts, px in pts:
                if ts >= exit_target and px > 0:
                    exit_price = px - used_slippage
                    if exit_price <= 0:
                        break
                    sell_fee = fee_est(size, fee_rate, exit_price)
                    proceeds = q8(size * exit_price - sell_fee)
                    close_dt = ts
                    close_reason = "time_exit"
                    break
        if proceeds is None:
            res = resolutions.get(token)
            if res not in (0, 1):
                skipped["unresolved"] += 1
                continue
            proceeds = q8(size * Decimal(res))
            close_dt = pts[-1][0] if pts else entry_dt
            close_reason = "resolution"
        pnl = q8(proceeds - cost)
        roi = q8(pnl / cost) if cost > 0 else ZERO
        trade = {
            "token_id": token, "market_id": sig.get("market_id"), "signal_time": sig["signal_time"],
            "entry_time": iso(entry_dt), "entry_price": str(q8(entry_price)),
            "base_price": str(q8(entry_base)), "size": str(size), "cost": str(cost),
            "proceeds": str(proceeds), "pnl": str(pnl), "roi": str(roi),
            "close_reason": close_reason, "closed_at": iso(close_dt),
            "used_ref_price": from_ref,
        }
        if from_ref:
            exploratory_trades.append(trade)
        else:
            strict_trades.append(trade)

    strict_trades.sort(key=lambda t: t["closed_at"] or "")
    exploratory_trades.sort(key=lambda t: t["closed_at"] or "")

    def _s(v):
        if v is None:
            return None
        return v if isinstance(v, str) else str(v)

    def _calc_metrics(trades: list[dict[str, Any]]) -> dict[str, Any]:
        perf = performance_metrics([{"realized_pnl": t["pnl"], "cost_basis": t["cost"],
                                     "closed_at": t["closed_at"]} for t in trades])
        # 权益曲线口径（初始资金 + 累计已实现，06 §2.2.1）
        curve = [initial_capital]
        eq = initial_capital
        for t in trades:
            eq += D(t["pnl"])
            curve.append(q8(eq))
        dd = max_drawdown_from_curve(curve)
        n = len(trades)
        return {
            "samples": n,
            "sample_status": "OK" if n >= min_trades else "INSUFFICIENT_SAMPLE",
            "net_pnl": money_str(sum((D(t["pnl"]) for t in trades), ZERO)),
            "total_return_pct": money_str(q8((eq - initial_capital) / initial_capital)) if initial_capital > 0 else None,
            "ev_usd_per_trade": _s(perf.get("ev_usd_per_trade")),
            "ev_roi_per_trade": _s(perf.get("ev_roi_per_trade")),
            "win_rate": _s(perf.get("win_rate")),
            "profit_factor": _s(perf.get("profit_factor")),
            "max_drawdown_abs": money_str(dd["max_drawdown_abs"]),
            "max_drawdown_pct": money_str(dd["max_drawdown_pct"]) if dd["max_drawdown_pct"] is not None else None,
            "max_drawdown_basis": "equity_curve",
        }

    strict_metrics = _calc_metrics(strict_trades)
    exploratory_metrics = _calc_metrics(exploratory_trades)
    n_strict = len(strict_trades)
    n_ref = len(exploratory_trades)
    entries = n_strict + n_ref
    sig_total = len(ordered)
    estimated_fill_ratio = q8(Decimal(n_ref) / Decimal(entries)) if entries else ZERO
    entry_coverage_ratio = q8(Decimal(entries) / Decimal(sig_total)) if sig_total else ZERO
    strict_entry_ratio = q8(Decimal(n_strict) / Decimal(entries)) if entries else ZERO
    data_coverage = {
        "signals_total": sig_total,
        "strict_entries": n_strict,
        "ref_price_fallbacks": n_ref,
        "skipped": dict(skipped),
        "entry_coverage_ratio": str(entry_coverage_ratio),
        "strict_entry_ratio": str(strict_entry_ratio),
        "estimated_fill_ratio": str(estimated_fill_ratio),
    }
    strict_metrics.update({
        "signals_total": sig_total,
        "strict_samples": n_strict,
        "ref_price_samples": n_ref,
        "estimated_fill_ratio": str(estimated_fill_ratio),
        "entry_coverage_ratio": str(entry_coverage_ratio),
        "data_coverage": data_coverage,
        "exploratory_metrics": exploratory_metrics,
    })
    assumptions = {
        "fee_rate": str(fee_rate), "size": str(size), "delay_sec": delay_sec,
        "exit_after_sec": exit_after_sec, "initial_capital": str(initial_capital),
        "slippage_model": slippage_model or {}, "slippage_per_share": str(used_slippage),
        "entry_rule": "first price strictly after signal_time + delay_sec",
        "missing_book_handling": (
            "slippage model applied to all fills; ref_price fallback is kept in exploratory_trades/"
            "exploratory_metrics and excluded from strict metrics"
        ),
        "used_ref_price_trades": n_ref,
        "estimated_fill_ratio": str(estimated_fill_ratio),
        "data_coverage": data_coverage,
        "no_lookahead": True, "resolution_rule": "hold to resolution unless exit_after_sec set",
        "skipped": skipped,
    }
    return {
        "trades": strict_trades,
        "exploratory_trades": exploratory_trades,
        "metrics": strict_metrics,
        "exploratory_metrics": exploratory_metrics,
        "data_coverage": data_coverage,
        "assumptions": assumptions,
        "samples": n_strict,
        "strict_samples": n_strict,
        "ref_price_samples": n_ref,
        "skipped": skipped,
        "data_start": ordered[0]["signal_time"] if ordered else None,
        "data_end": ordered[-1]["signal_time"] if ordered else None,
    }


def walk_forward(
    signals: list[dict[str, Any]],
    price_series: dict[str, list[tuple[str, Decimal]]],
    resolutions: dict[str, int | None],
    param_candidates: list[dict[str, Any]],
    *,
    folds: int = 2,
    min_trades: int = 5,
) -> dict[str, Any]:
    """滚动切分：每折只用该折之前的数据选择参数，再在该折上测试（不含未来信息）。"""
    ordered = sorted(signals, key=lambda s: s["signal_time"])
    if not ordered or folds < 2:
        return {"folds": [], "note": "not enough signals for walk-forward"}
    fold_size = max(1, len(ordered) // folds)
    out: list[dict[str, Any]] = []
    for i in range(1, folds):
        start = i * fold_size
        end = len(ordered) if i == folds - 1 else (i + 1) * fold_size
        test_signals = ordered[start:end]
        train_signals = ordered[:start]
        if not test_signals:
            continue
        best_params = None
        best_score = None
        for params in param_candidates or [{}]:
            tr = run_backtest(train_signals, price_series, resolutions, min_trades=min_trades, **params)
            score = tr["metrics"]["net_pnl"]
            score_d = D(score) if score is not None else ZERO
            if best_score is None or score_d > best_score:
                best_score, best_params = score_d, params
        chosen = best_params if best_params is not None else {}
        te = run_backtest(test_signals, price_series, resolutions, min_trades=min_trades, **chosen)
        out.append({
            "fold": i, "train_signal_count": len(train_signals),
            "test_signal_count": len(test_signals),
            "chosen_params": chosen,
            "test_metrics": te["metrics"],
        })
    return {"folds": out, "param_candidates": param_candidates}


class BacktestService:
    def __init__(self, session: Session, settings: Settings, config: ConfigService,
                 clock: Clock | None = None) -> None:
        self.session = session
        self.settings = settings
        self.config = config
        self.clock = clock or SystemClock()

    def _price_series(self, token_ids: set[str]) -> dict[str, list[tuple[str, Decimal]]]:
        out: dict[str, list[tuple[str, Decimal]]] = {}
        for tid in token_ids:
            snaps = list(self.session.scalars(
                select(MarketSnapshot).where(MarketSnapshot.token_id == tid)
                .order_by(MarketSnapshot.ts.asc())
            ).all())
            pts: list[tuple[str, Decimal]] = []
            for s in snaps:
                px = s.midpoint or s.last_trade_price
                if px:
                    pts.append((s.ts, D(px)))
            if pts:
                out[tid] = pts
        return out

    def _resolutions(self, token_ids: set[str]) -> dict[str, int | None]:
        res: dict[str, int | None] = {}
        for tid in token_ids:
            tok = self.session.get(MarketToken, tid)
            if tok is None:
                continue
            market = self.session.get(Market, tok.market_id)
            if market is None:
                continue
            if market.status == "RESOLVED" and market.resolved_outcome in ("YES", "NO"):
                res[tid] = 1 if tok.outcome == market.resolved_outcome else 0
            else:
                res[tid] = None
        return res

    def run(self, strategy_id: str, *, params: dict[str, Any] | None = None,
            strategy_version: str | None = None) -> dict[str, Any]:
        params = params or {}
        signals = list(self.session.scalars(
            select(StrategySignal).where(StrategySignal.strategy_id == strategy_id)
            .order_by(StrategySignal.signal_time.asc())
        ).all())
        token_ids = {s.token_id for s in signals}
        price_series = self._price_series(token_ids)
        resolutions = self._resolutions(token_ids)
        fee_rate = D(str(params.get("fee_rate", self.config.get_raw("backtest_fee_rate"))))
        size = D(str(params.get("size", self.config.get_raw("backtest_size"))))
        delay = int(params.get("delay_sec", 0))
        exit_after = params.get("exit_after_sec")
        slippage_model = params.get("slippage_model") or self.config.get_raw("backtest_slippage_model_json")
        initial = D(str(self.config.get_raw("backtest_initial_capital")))
        min_trades = self.config.get_int("min_backtest_trades")
        result = run_backtest(
            [{"market_id": s.market_id, "token_id": s.token_id, "side": s.side,
              "signal_time": s.signal_time, "ref_price": s.ref_price} for s in signals],
            price_series, resolutions, fee_rate=fee_rate, size=size, delay_sec=delay,
            exit_after_sec=exit_after, slippage_model=slippage_model,
            initial_capital=initial, min_trades=min_trades,
        )
        version = strategy_version or (signals[0].strategy_version if signals else "v1")
        ts = now_iso(self.clock)
        run = BacktestRun(
            strategy_id=strategy_id, strategy_version=version,
            params_json=json.dumps(params, ensure_ascii=False), data_start=result["data_start"],
            data_end=result["data_end"], assumptions_json=json.dumps(result["assumptions"], ensure_ascii=False),
            metrics_json=json.dumps(result["metrics"], ensure_ascii=False), status="SUCCESS",
            error=None, created_at=ts, finished_at=now_iso(self.clock),
        )
        self.session.add(run)
        self.session.flush()
        return {"run_id": run.id, "strategy_id": strategy_id, "status": run.status,
                **result}

    def get(self, run_id: str) -> dict[str, Any]:
        row = self.session.get(BacktestRun, run_id)
        if row is None:
            raise NotFound(f"backtest 不存在: {run_id}")
        return {
            "id": row.id, "strategy_id": row.strategy_id, "strategy_version": row.strategy_version,
            "params": json.loads(row.params_json or "{}"), "data_start": row.data_start,
            "data_end": row.data_end, "assumptions": json.loads(row.assumptions_json or "{}"),
            "metrics": json.loads(row.metrics_json or "{}"), "status": row.status,
            "error": row.error, "created_at": row.created_at, "finished_at": row.finished_at,
        }
