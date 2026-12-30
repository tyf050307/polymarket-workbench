"""预测评分、校准曲线与模型记分板（Phase 2 / 06 §4、08 §5）。"""
from __future__ import annotations

import json
from collections import defaultdict
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock, iso, now_iso, parse_iso
from app.models import Market, Prediction, PredictionScore
from app.money import D, ZERO, money_str, q8
from app.services.config_service import ConfigService
from app.services.fees import category_rate
from app.services.metrics import brier, log_loss, max_drawdown_from_curve

BIN_COUNT = 10
EPS = Decimal("0.001")


def _clamp01(p: Decimal) -> Decimal:
    return min(max(p, EPS), Decimal("1") - EPS)


class CalibrationService:
    def __init__(self, session: Session, config: ConfigService,
                 clock: Clock | None = None) -> None:
        self.session = session
        self.config = config
        self.clock = clock or SystemClock()

    # ---------- 评分 ----------
    def score_predictions(self) -> dict[str, int]:
        stats = {"scored": 0, "void": 0, "pending": 0}
        ts = now_iso(self.clock)
        preds = list(self.session.scalars(
            select(Prediction).where(Prediction.status == "PENDING")
        ).all())
        for p in preds:
            if p.prediction_type != "EVENT_PROBABILITY" or not p.probability_yes:
                stats["pending"] += 1
                continue
            market = self.session.get(Market, p.market_id)
            if market is None:
                stats["pending"] += 1
                continue
            if market.status == "RESOLVED" and market.resolved_outcome in ("YES", "NO"):
                o = 1 if market.resolved_outcome == "YES" else 0
                pv = D(p.probability_yes)
                b = brier(pv, o)
                ll = log_loss(pv, o)
                existing = self.session.get(PredictionScore, p.id)
                if existing is None:
                    self.session.add(PredictionScore(
                        prediction_id=p.id, resolved_outcome=o,
                        outcome_source=f"gamma:{market.id}", brier=money_str(b),
                        log_loss=money_str(ll), scored_at=ts,
                        notes=f"prompt_version={p.prompt_version}",
                    ))
                p.status = "SCORED"
                stats["scored"] += 1
            elif market.status == "CLOSED" and market.resolved_outcome not in ("YES", "NO"):
                p.status = "VOID"
                stats["void"] += 1
            else:
                stats["pending"] += 1
        self.session.flush()
        return stats

    def mark_void(self, prediction_id: str) -> Prediction:
        p = self.session.get(Prediction, prediction_id)
        if p is None:
            raise KeyError(prediction_id)
        p.status = "VOID"
        self.session.flush()
        return p

    # ---------- 聚合 ----------
    def _scored_rows(self) -> list[dict[str, Any]]:
        rows = self.session.execute(
            select(Prediction, PredictionScore, Market)
            .join(PredictionScore, PredictionScore.prediction_id == Prediction.id)
            .join(Market, Market.id == Prediction.market_id)
        ).all()
        out: list[dict[str, Any]] = []
        for pred, score, market in rows:
            out.append({
                "prediction": pred, "score": score, "market": market,
                "p": D(pred.probability_yes), "o": int(score.resolved_outcome),
                "brier": D(score.brier), "log_loss": D(score.log_loss),
                "created_at": pred.created_at or "",
            })
        return out

    def _bins(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        min_bin_n = self.config.get_int("min_bin_n")
        bins: list[dict[str, Any]] = []
        for i in range(BIN_COUNT):
            lo = Decimal(i) / BIN_COUNT
            hi = Decimal(i + 1) / BIN_COUNT
            sel = [r for r in rows if (lo <= r["p"] < hi) or (i == BIN_COUNT - 1 and r["p"] == hi)]
            n = len(sel)
            if n == 0:
                bins.append({"lo": str(lo), "hi": str(hi), "n": 0, "mean_pred": None,
                             "hit_rate": None, "diff": None, "reliable": False})
                continue
            mean_pred = sum((r["p"] for r in sel), ZERO) / n
            hit = Decimal(sum(r["o"] for r in sel)) / n
            bins.append({
                "lo": str(lo), "hi": str(hi), "n": n,
                "mean_pred": money_str(mean_pred), "hit_rate": money_str(hit),
                "diff": money_str(mean_pred - hit),
                "reliable": n >= min_bin_n,
            })
        return bins

    def aggregate(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        min_sample = self.config.get_int("scoreboard_min_sample")
        n = len(rows)
        base: dict[str, Any] = {
            "n": n,
            "sample_status": "OK" if n >= min_sample else "INSUFFICIENT_SAMPLE",
            "brier": None, "log_loss": None,
            "calibration_bins": self._bins(rows),
            "calibration_correction": self.calibration_correction(rows),
        }
        if n == 0:
            return base
        base["brier"] = money_str(sum((r["brier"] for r in rows), ZERO) / n)
        base["log_loss"] = money_str(sum((r["log_loss"] for r in rows), ZERO) / n)
        return base

    def calibration_correction(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        """按时间留出验证：仅当样本 ≥ calibration_min_sample 且验证集 Brier 改善才启用。"""
        min_sample = self.config.get_int("calibration_min_sample")
        min_impr = self.config.get_decimal("calibration_min_improvement")
        ordered = sorted(rows, key=lambda r: r["created_at"])
        n = len(ordered)
        if n < min_sample:
            raw_b = money_str(sum((r["brier"] for r in ordered), ZERO) / n) if n else None
            return {"enabled": False, "reason": "INSUFFICIENT_SAMPLE",
                    "required_sample": min_sample, "raw_brier": raw_b,
                    "calibrated_brier": None, "improvement": None,
                    "fit_n": n, "validation_n": 0, "bins": []}
        split = max(1, int(n * 0.7))
        fit = ordered[:split]
        val = ordered[split:]
        if not val:
            return {"enabled": False, "reason": "NO_VALIDATION_SPLIT", "required_sample": min_sample,
                    "raw_brier": None, "calibrated_brier": None, "improvement": None,
                    "fit_n": len(fit), "validation_n": 0, "bins": []}
        # 拟合分箱经验命中率
        bin_hits: list[dict[str, Any]] = []
        for i in range(BIN_COUNT):
            lo = Decimal(i) / BIN_COUNT
            hi = Decimal(i + 1) / BIN_COUNT
            sel = [r for r in fit if (lo <= r["p"] < hi) or (i == BIN_COUNT - 1 and r["p"] == hi)]
            if sel:
                bin_hits.append({"lo": str(lo), "hi": str(hi), "n": len(sel),
                                 "hit_rate": sum((Decimal(r["o"]) for r in sel), ZERO) / len(sel)})
            else:
                bin_hits.append({"lo": str(lo), "hi": str(hi), "n": 0, "hit_rate": None})

        def correct(p: Decimal) -> Decimal:
            idx = min(int(p * BIN_COUNT), BIN_COUNT - 1)
            hr = bin_hits[idx]["hit_rate"]
            if hr is None:
                return _clamp01(p)
            return _clamp01(Decimal(str(hr)))

        raw_b = sum((r["brier"] for r in val), ZERO) / len(val)
        cal_b = sum((brier(correct(r["p"]), r["o"]) for r in val), ZERO) / len(val)
        improvement = raw_b - cal_b
        enabled = improvement >= min_impr
        return {
            "enabled": enabled,
            "reason": "ENABLED" if enabled else "NO_IMPROVEMENT",
            "required_sample": min_sample,
            "raw_brier": money_str(raw_b),
            "calibrated_brier": money_str(cal_b),
            "improvement": money_str(improvement),
            "fit_n": len(fit), "validation_n": len(val),
            "bins": bin_hits,
        }

    def _strategy_metrics(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        """基于已结算预测的简易模拟：选模型概率更高的一边，按当时市场价格吃单并扣费。"""
        trades: list[dict[str, Any]] = []
        ordered = sorted(rows, key=lambda r: r["created_at"])
        for r in ordered:
            pred: Prediction = r["prediction"]
            market: Market = r["market"]
            if pred.market_price_at_prediction is None:
                continue
            price = D(pred.market_price_at_prediction)
            if not (Decimal("0") < price < Decimal("1")):
                continue
            fee_rate = D(market.fee_rate) if market.fee_rate is not None else category_rate(market.category)
            fee_ps = q8(fee_rate * price * (Decimal("1") - price))
            cost = price + fee_ps
            if cost <= 0:
                continue
            pick_yes = r["p"] >= price
            side_prob = r["p"] if pick_yes else Decimal("1") - r["p"]
            net_edge = side_prob - cost
            won = (r["o"] == 1) == pick_yes
            payout = Decimal("1") if won else ZERO
            roi = (payout - cost) / cost
            trades.append({"roi": roi, "net_edge": net_edge, "won": won})
        if not trades:
            return {"simulated_trades": 0, "simulated_roi": None, "avg_net_edge": None,
                    "max_drawdown_abs": None, "max_drawdown_pct": None}
        n = len(trades)
        roi_avg = sum((t["roi"] for t in trades), ZERO) / n
        edge_avg = sum((t["net_edge"] for t in trades), ZERO) / n
        # 权益曲线：初始 100，每笔按固定 1 单位名义收益累加（等权简化），用于回撤口径
        curve = [Decimal("100")]
        equity = Decimal("100")
        for t in trades:
            equity += t["roi"] * Decimal("10")
            curve.append(equity)
        dd = max_drawdown_from_curve(curve)
        return {
            "simulated_trades": n,
            "simulated_roi": money_str(roi_avg),
            "avg_net_edge": money_str(edge_avg),
            "max_drawdown_abs": money_str(dd["max_drawdown_abs"]),
            "max_drawdown_pct": money_str(dd["max_drawdown_pct"]) if dd["max_drawdown_pct"] is not None else None,
        }

    def _group_all(self, key_fn) -> dict[str, Any]:
        rows = self._scored_rows()
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            groups[str(key_fn(r))].append(r)
        return {k: self.aggregate(v) for k, v in sorted(groups.items())}

    # ---------- 记分板 ----------
    def scoreboard(self) -> dict[str, Any]:
        rows = self._scored_rows()
        by_model: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            pred: Prediction = r["prediction"]
            by_model[(pred.provider, pred.model_name)].append(r)
        all_preds = list(self.session.scalars(select(Prediction)).all())
        total_by_model: dict[tuple[str, str], int] = defaultdict(int)
        for p in all_preds:
            total_by_model[(p.provider, p.model_name)] += 1

        groups: list[dict[str, Any]] = []
        for (provider, model), grows in sorted(by_model.items()):
            agg = self.aggregate(grows)
            strat = self._strategy_metrics(grows)
            group = {
                "provider": provider, "model_name": model,
                "n_predictions": total_by_model.get((provider, model), len(grows)),
                **agg, **strat,
            }
            group["sample_status"] = "OK" if agg["n"] >= self.config.get_int("scoreboard_min_sample") \
                else "INSUFFICIENT_SAMPLE"
            groups.append(group)
        breakdowns = {
            "by_category": self._group_all(lambda r: r["market"].category or "unknown"),
            "by_confidence": self._group_all(lambda r: r["prediction"].confidence),
            "by_prompt_version": self._group_all(lambda r: r["prediction"].prompt_version),
        }
        return {
            "generated_at": iso(self.clock.now()),
            "metric_basis": "brier/log_loss on scored predictions; simulated_roi from scored predictions with market price (taker fee applied)",
            "groups": groups,
            "breakdowns": breakdowns,
        }
