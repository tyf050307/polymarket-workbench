"""策略信号契约与首批策略（Phase 4 / LAB-01、LAB-06、06 §6.1/§6.2）。

策略只输出 StrategySignal，不导入/不调用任何真实下单模块。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock, iso, now_iso
from app.models import (
    Market, MarketSnapshot, MarketToken, Prediction, SmartMoneySignal, StrategySignal, Wallet,
)
from app.money import D, ZERO, money_str, q8
from app.services.config_service import ConfigService
from app.services.fees import category_rate
from app.services.metrics import net_edge_calc

STRATEGIES: dict[str, dict[str, str]] = {
    "ai_probability_edge": {
        "name": "AI 概率套利", "version": "v1",
        "description": "最新模型预测概率相对可成交价格扣费后 net_edge ≥ strategy_min_edge",
    },
    "smart_money_follow": {
        "name": "聪明钱跟随", "version": "v1",
        "description": "合格候选钱包出现 NEW_POSITION/ADD 时产生跟随信号",
    },
    "group_consensus": {
        "name": "群体共识", "version": "v1",
        "description": "多个合格候选钱包同一事件同一方向达到共识阈值",
    },
}


@dataclass
class StrategySignalData:
    strategy_id: str
    strategy_version: str
    market_id: str
    token_id: str
    side: str
    signal_time: str
    ref_price: str
    model_probability: str | None = None
    net_edge: str | None = None
    factors_json: str = "{}"
    confidence: str | None = None
    params_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy_id": self.strategy_id, "strategy_version": self.strategy_version,
            "market_id": self.market_id, "token_id": self.token_id, "side": self.side,
            "signal_time": self.signal_time, "ref_price": self.ref_price,
            "model_probability": self.model_probability, "net_edge": self.net_edge,
            "factors_json": self.factors_json, "confidence": self.confidence,
            "params_hash": self.params_hash,
        }


def _hash_params(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class StrategyService:
    def __init__(self, session: Session, config: ConfigService, clock: Clock | None = None) -> None:
        self.session = session
        self.config = config
        self.clock = clock or SystemClock()

    def list_strategies(self) -> list[dict[str, str]]:
        return [{"strategy_id": k, **v} for k, v in STRATEGIES.items()]

    def _latest_snapshot_price(self, token_id: str) -> Decimal | None:
        snap = self.session.scalar(
            select(MarketSnapshot).where(MarketSnapshot.token_id == token_id)
            .order_by(MarketSnapshot.ts.desc()).limit(1)
        )
        if snap is None:
            return None
        val = snap.midpoint or snap.last_trade_price
        return D(val) if val else None

    def _persist(self, data: StrategySignalData) -> tuple[bool, str]:
        existing = self.session.scalar(select(StrategySignal).where(
            StrategySignal.strategy_id == data.strategy_id,
            StrategySignal.market_id == data.market_id,
            StrategySignal.token_id == data.token_id,
            StrategySignal.side == data.side,
            StrategySignal.signal_time == data.signal_time,
        ))
        if existing is not None:
            return False, existing.id
        ts = now_iso(self.clock)
        row = StrategySignal(
            strategy_id=data.strategy_id, strategy_version=data.strategy_version,
            market_id=data.market_id, token_id=data.token_id, side=data.side,
            signal_time=data.signal_time, ref_price=data.ref_price,
            model_probability=data.model_probability, net_edge=data.net_edge,
            factors_json=data.factors_json, confidence=data.confidence,
            status="NEW", created_at=ts,
        )
        self.session.add(row)
        self.session.flush()
        return True, row.id

    def generate(self, strategy_id: str) -> dict[str, Any]:
        if strategy_id not in STRATEGIES:
            raise KeyError(f"unknown strategy_id: {strategy_id}")
        if strategy_id == "ai_probability_edge":
            signals = self._gen_ai_edge()
        elif strategy_id == "smart_money_follow":
            signals = self._gen_smart_money_follow()
        elif strategy_id == "group_consensus":
            signals = self._gen_group_consensus()
        else:  # pragma: no cover
            signals = []
        created, skipped, ids = 0, 0, []
        for s in signals:
            ok, sid = self._persist(s)
            ids.append(sid)
            if ok:
                created += 1
            else:
                skipped += 1
        return {"strategy_id": strategy_id, "generated": created, "skipped_existing": skipped,
                "signal_ids": ids}

    # ---------- ai_probability_edge ----------
    def _gen_ai_edge(self) -> list[StrategySignalData]:
        out: list[StrategySignalData] = []
        threshold = self.config.get_decimal("strategy_min_edge")
        params = {"strategy_min_edge": str(threshold), "prompt_version":
                  self.config.get_str("prediction_prompt_version")}
        ph = _hash_params(params)
        markets = list(self.session.scalars(select(Market).where(Market.status == "OPEN")).all())
        from app.services.market import is_excluded_category

        excluded_cats = self.config.get_raw("market_excluded_categories") or []
        if isinstance(excluded_cats, list):
            markets = [m for m in markets if not is_excluded_category(m.category, excluded_cats)]
        ts = now_iso(self.clock)
        for market in markets:
            pred = self.session.scalar(
                select(Prediction).where(Prediction.market_id == market.id,
                                         Prediction.probability_yes.is_not(None))
                .order_by(Prediction.created_at.desc()).limit(1)
            )
            if pred is None:
                continue
            token = self.session.scalar(select(MarketToken).where(
                MarketToken.market_id == market.id, MarketToken.outcome == "YES"))
            if token is None:
                continue
            price = self._latest_snapshot_price(token.token_id)
            if price is None and pred.market_price_at_prediction:
                price = D(pred.market_price_at_prediction)
            if price is None or not (Decimal("0") < price < Decimal("1")):
                continue
            fee_rate = D(market.fee_rate) if market.fee_rate is not None else category_rate(market.category)
            p_model = D(pred.probability_yes)
            ne = net_edge_calc(p_model, price, fee_rate)
            if ne.net_edge < threshold:
                continue
            factors = {
                "probability_yes": pred.probability_yes, "market_price": str(price),
                "fee_rate": str(fee_rate), "fee_per_share": str(ne.fee_per_share),
                "net_edge": str(ne.net_edge), "expected_roi_per_share": str(ne.expected_roi_per_share),
                "prediction_id": pred.id, "provider": pred.provider, "model": pred.model_name,
                "prompt_version": pred.prompt_version, "params_hash": ph,
            }
            out.append(StrategySignalData(
                strategy_id="ai_probability_edge", strategy_version=STRATEGIES["ai_probability_edge"]["version"],
                market_id=market.id, token_id=token.token_id, side="BUY", signal_time=ts,
                ref_price=money_str(price), model_probability=money_str(p_model),
                net_edge=money_str(ne.net_edge), factors_json=json.dumps(factors, ensure_ascii=False),
                confidence=pred.confidence, params_hash=ph,
            ))
        return out

    # ---------- smart_money_follow ----------
    def _gen_smart_money_follow(self) -> list[StrategySignalData]:
        out: list[StrategySignalData] = []
        params = {"min_closed_trades": self.config.get_raw("min_closed_trades"),
                  "follow_delay_sec": self.config.get_raw("follow_delay_sec")}
        ph = _hash_params(params)
        rows = self.session.execute(
            select(SmartMoneySignal, Wallet).join(Wallet, Wallet.address == SmartMoneySignal.wallet_address)
            .where(SmartMoneySignal.signal_type.in_(("NEW_POSITION", "ADD")), Wallet.is_candidate == 1)
            .order_by(SmartMoneySignal.detected_at.desc()).limit(200)
        ).all()
        for sig, wallet in rows:
            if not self.session.get(Market, sig.market_id):
                continue
            price = self._latest_snapshot_price(sig.token_id)
            if price is None:
                try:
                    det = json.loads(sig.details_json or "{}")
                    if det.get("price") is not None:
                        price = D(str(det["price"]))
                except Exception:  # noqa: BLE001
                    price = None
            if price is None:
                continue
            factors = {"wallet": wallet.address, "wallet_signal": sig.signal_type,
                       "market_id": sig.market_id, "event_id": sig.event_id,
                       "detected_at": sig.detected_at, "params_hash": ph}
            out.append(StrategySignalData(
                strategy_id="smart_money_follow", strategy_version=STRATEGIES["smart_money_follow"]["version"],
                market_id=sig.market_id, token_id=sig.token_id, side="BUY",
                signal_time=sig.detected_at, ref_price=money_str(price),
                factors_json=json.dumps(factors, ensure_ascii=False), confidence="MEDIUM",
                params_hash=ph,
            ))
        return out

    # ---------- group_consensus ----------
    def _gen_group_consensus(self) -> list[StrategySignalData]:
        out: list[StrategySignalData] = []
        params = {"min_wallets_consensus": self.config.get_raw("min_wallets_consensus"),
                  "consensus_window": self.config.get_raw("consensus_window")}
        ph = _hash_params(params)
        rows = list(self.session.scalars(
            select(SmartMoneySignal).where(SmartMoneySignal.signal_type == "CONSENSUS")
            .order_by(SmartMoneySignal.detected_at.desc()).limit(100)
        ).all())
        for sig in rows:
            if not self.session.get(Market, sig.market_id):
                continue
            price = self._latest_snapshot_price(sig.token_id)
            if price is None:
                continue
            details = json.loads(sig.details_json or "{}")
            factors = {"wallet_count": details.get("wallet_count"),
                       "wallets": details.get("wallets"), "event_id": sig.event_id,
                       "params_hash": ph}
            out.append(StrategySignalData(
                strategy_id="group_consensus", strategy_version=STRATEGIES["group_consensus"]["version"],
                market_id=sig.market_id, token_id=sig.token_id,
                side="BUY" if sig.side.upper() == "BUY" else "BUY",
                signal_time=sig.detected_at, ref_price=money_str(price),
                factors_json=json.dumps(factors, ensure_ascii=False), confidence="HIGH",
                params_hash=ph,
            ))
        return out
