"""本地市场多因子扫描（Phase 4 / SCN-01~04、CST-02、06 §3）。

第一轮纠偏（2026-12-20）：
- 明确扫描范围是「本地缓存市场扫描」，不再宣称全市场；先过滤排除类别，再按明确顺序取样。
- YES / NO 分别按各自 token 的盘口与成交价评估（NO 不能拿 1 − YES 报价当成交价）。
- 买盘与卖盘分开检查：买盘（bids）不足、盘口过期、盘口来自历史快照时进入「待观察」，
  不进入「可复核候选」；出场滑点缺失时不得给 exit_difficulty 满分。
- 结果分为 可复核 / 待观察 / 已排除，返回原因计数与下一步信息；纯 Python 初筛零 LLM 调用。
- 权重/阈值全部来自 app_config；不改变权重与既有策略口径，新增 NO 候选仅展示。
"""
from __future__ import annotations

import json
from collections import Counter
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.adapters.polymarket_public import OrderBookDTO
from app.clock import Clock, SystemClock, iso, now_iso, parse_iso
from app.config import Settings
from app.models import Market, MarketToken, Prediction
from app.money import D, ZERO, money_str, q8
from app.services.config_service import ConfigService
from app.services.fees import fee_est, fee_per_share, vwap_for_buy, vwap_for_sell
from app.services.metrics import net_edge_calc

FACTOR_KEYS = ("net_edge", "spread", "liquidity", "time_to_resolution", "rules_clarity",
               "capital_efficiency", "exit_difficulty")

STATUS_REVIEWABLE = "REVIEWABLE"
STATUS_WATCH = "WATCH"
STATUS_EXCLUDED = "EXCLUDED"

REASON_LABELS: dict[str, str] = {
    "NO_BOOK_OR_SPREAD": "无盘口或双边价差不可用",
    "SPREAD_TOO_WIDE": "价差过宽",
    "BUY_DEPTH_TOO_LOW": "卖盘（买入）深度不足",
    "SELL_DEPTH_TOO_LOW": "买盘（卖出）深度不足",
    "BOOK_STALE": "盘口过期",
    "BOOK_SOURCE_HISTORICAL": "盘口来自历史快照",
    "BOOK_TIME_UNKNOWN": "盘口时间未知",
    "TIME_TOO_SOON": "距结算太近",
    "TIME_TOO_FAR": "距结算太远",
    "NO_END_DATE": "缺少结算时间",
    "RULES_UNCLEAR": "规则清晰度不足",
    "NO_MODEL_PROBABILITY": "缺少模型预测",
    "NET_EDGE_TOO_LOW": "扣费后净优势不足",
    "PROBABILITY_TOO_EXTREME": "概率过于极端（低于下限或高于上限，空间不够覆盖手续费）",
}

# 这些原因属于「数据不完整/可刷新后再看」，归入待观察；其余硬伤归入已排除。
WATCH_REASON_CODES = {
    "NO_MODEL_PROBABILITY", "NO_BOOK_OR_SPREAD", "BUY_DEPTH_TOO_LOW",
    "SELL_DEPTH_TOO_LOW", "BOOK_STALE", "BOOK_SOURCE_HISTORICAL", "BOOK_TIME_UNKNOWN",
}


def _clamp01(v: Decimal) -> Decimal:
    return min(max(v, ZERO), Decimal("1"))


def _reason_list(codes: list[str]) -> list[dict[str, str]]:
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for c in codes:
        if c in seen:
            continue
        seen.add(c)
        out.append({"code": c, "label": REASON_LABELS.get(c, c)})
    return out


def classify_status(failed: list[str]) -> str:
    if not failed:
        return STATUS_REVIEWABLE
    if all(f in WATCH_REASON_CODES for f in failed):
        return STATUS_WATCH
    return STATUS_EXCLUDED


def evaluate_market(
    *,
    market: Market,
    token: MarketToken,
    book: OrderBookDTO | None,
    config: ConfigService,
    now,
    fee_rate: Decimal,
    model_probability: Decimal | None = None,
    rules_clarity: Decimal | None = None,
    rules_clarity_source: str = "default",
    size: Decimal | None = None,
    prediction_time: str | None = None,
    prediction_prompt_version: str | None = None,
) -> dict[str, Any]:
    """纯计算：硬过滤 + 多因子综合评分。返回可 JSON 序列化字典（所有数值用字符串）。"""
    s = size if size is not None else D(str(config.get_raw("scan_default_size")))
    weights = {k: D(str(v)) for k, v in (config.get_raw("scan_weights_json") or {}).items()}
    max_spread = config.get_decimal("scan_max_spread")
    min_depth = config.get_decimal("scan_min_depth")
    min_hours = D(str(config.get_raw("scan_min_hours")))
    max_days = D(str(config.get_raw("scan_max_days")))
    min_clarity = config.get_decimal("scan_min_rules_clarity")
    min_edge = config.get_decimal("scan_min_net_edge")
    min_prob = config.get_decimal("scan_min_probability")
    max_prob = config.get_decimal("scan_max_probability")
    default_clarity = config.get_decimal("scan_default_rules_clarity")
    edge_full = config.get_decimal("scan_edge_full_score")
    depth_full = config.get_decimal("scan_depth_full_score")
    roi_full = config.get_decimal("scan_roi_full_score")
    max_slippage = config.get_decimal("scan_max_slippage")
    staleness_sec = config.get_int("book_staleness_sec")

    clarity = rules_clarity if rules_clarity is not None else default_clarity
    if rules_clarity is None:
        rules_clarity_source = "default"

    failed: list[str] = []
    # ---- 盘口与盘口来源/时效 ----
    best_bid = book.best_bid if book else None
    best_ask = book.best_ask if book else None
    spread = (best_ask - best_bid) if (best_bid is not None and best_ask is not None) else None
    book_source = (book.source if book is not None else None)
    book_ts_ms = book.ts_ms if book is not None else None
    book_ts = None
    book_age_sec: Decimal | None = None
    now_ms = int(now.timestamp() * 1000)
    p_exec = None
    buy_depth = ZERO
    bid_depth = ZERO
    sell_vwap = None
    exit_slippage: Decimal | None = None
    if book is None:
        failed.append("NO_BOOK_OR_SPREAD")
    else:
        if book_ts_ms is not None and book_ts_ms > 0:
            from datetime import datetime, timezone

            book_ts = iso(datetime.fromtimestamp(book_ts_ms / 1000.0, tz=timezone.utc))
            book_age_sec = Decimal(str(round((now_ms - book_ts_ms) / 1000.0, 3)))
            if book_age_sec > Decimal(staleness_sec):
                failed.append("BOOK_STALE")
        else:
            failed.append("BOOK_TIME_UNKNOWN")
        if str(book_source or "LIVE").upper() != "LIVE":
            failed.append("BOOK_SOURCE_HISTORICAL")
        p_exec, _ = vwap_for_buy([(b.price, b.size) for b in book.asks], s)
        buy_depth = sum((D(b.size) for b in book.asks if D(b.size) > 0), ZERO)
        sell_vwap, _ = vwap_for_sell([(b.price, b.size) for b in book.bids], s)
        bid_depth = sum((D(b.size) for b in book.bids if D(b.size) > 0), ZERO)
        if sell_vwap is not None and best_bid is not None and best_bid > 0:
            exit_slippage = (best_bid - sell_vwap) / best_bid
        if spread is None:
            failed.append("NO_BOOK_OR_SPREAD")
        elif spread > max_spread:
            failed.append("SPREAD_TOO_WIDE")
        # 买得进：卖盘（asks）深度与 VWAP；卖得出：买盘（bids）深度与 VWAP，分开检查
        if p_exec is None or buy_depth < min_depth:
            failed.append("BUY_DEPTH_TOO_LOW")
        if sell_vwap is None or bid_depth < min_depth or exit_slippage is None:
            failed.append("SELL_DEPTH_TOO_LOW")

    hours = None
    days = None
    if market.end_date_utc:
        end = parse_iso(market.end_date_utc)
        if end is not None:
            hours = Decimal(str((end - now).total_seconds() / 3600.0))
            days = hours / Decimal("24")
            if hours < min_hours:
                failed.append("TIME_TOO_SOON")
            if days > max_days:
                failed.append("TIME_TOO_FAR")
        else:
            failed.append("NO_END_DATE")
    else:
        failed.append("NO_END_DATE")
    if clarity < min_clarity:
        failed.append("RULES_UNCLEAR")

    fee_ps = ZERO
    net_edge = None
    expected_roi = None
    net_cost = None
    if model_probability is None:
        failed.append("NO_MODEL_PROBABILITY")
    else:
        # 概率太极端（默认 <1.5% 或 >98.5%）：剩余空间不够覆盖手续费，直接排除
        if model_probability < min_prob or model_probability > max_prob:
            failed.append("PROBABILITY_TOO_EXTREME")
    if model_probability is not None and p_exec is not None:
        ne = net_edge_calc(model_probability, p_exec, fee_rate)
        fee_ps = ne.fee_per_share
        net_edge = ne.net_edge
        expected_roi = ne.expected_roi_per_share
        net_cost = ne.net_cost_per_share
        if net_edge <= min_edge:
            failed.append("NET_EDGE_TOO_LOW")

    status = classify_status(failed)
    factors: dict[str, dict[str, Any]] = {}
    total_score = ZERO
    if status == STATUS_REVIEWABLE and net_edge is not None and expected_roi is not None:
        # 到这里必有 exit_slippage；若未来逻辑变化导致缺失，给 0 分而不是满分
        exit_norm = (
            _clamp01(Decimal("1") - exit_slippage / max_slippage)
            if (exit_slippage is not None and max_slippage > 0) else ZERO
        )
        norm = {
            "net_edge": _clamp01(net_edge / edge_full) if edge_full > 0 else ZERO,
            "spread": _clamp01(Decimal("1") - (spread or ZERO) / max_spread) if max_spread > 0 else ZERO,
            "liquidity": _clamp01(buy_depth / depth_full) if depth_full > 0 else ZERO,
            "time_to_resolution": _clamp01(Decimal("1") - (days or ZERO) / max_days) if max_days > 0 else ZERO,
            "rules_clarity": _clamp01(clarity),
            "capital_efficiency": _clamp01(expected_roi / roi_full) if roi_full > 0 else ZERO,
            "exit_difficulty": exit_norm,
        }
        raw = {
            "net_edge": str(net_edge), "spread": str(spread), "depth_shares": str(buy_depth),
            "hours_to_resolution": str(q8(hours or ZERO)), "days_to_resolution": str(q8(days or ZERO)),
            "rules_clarity": str(clarity), "expected_roi_per_share": str(expected_roi),
            "exit_slippage": str(exit_slippage) if exit_slippage is not None else None,
        }
        total_w = sum(weights.get(k, ZERO) for k in FACTOR_KEYS)
        for k in FACTOR_KEYS:
            w = weights.get(k, ZERO)
            contribution = norm[k] * w
            total_score += contribution
            factors[k] = {"raw": raw.get(k, raw.get("depth_shares")), "normalized": str(q8(norm[k])),
                          "weight": str(w), "contribution": str(q8(contribution))}
        total_score = q8((total_score / total_w) * Decimal("100")) if total_w > 0 else ZERO

    next_action = None
    if "NO_MODEL_PROBABILITY" in failed:
        next_action = "PREDICT"
    elif any(x in failed for x in ("BOOK_STALE", "BOOK_SOURCE_HISTORICAL", "BOOK_TIME_UNKNOWN",
                                  "NO_BOOK_OR_SPREAD", "BUY_DEPTH_TOO_LOW", "SELL_DEPTH_TOO_LOW")):
        next_action = "REFRESH_BOOK"

    return {
        "included": status == STATUS_REVIEWABLE,
        "status": status,
        "failed_filters": failed,
        "reasons": _reason_list(failed),
        "next_action": next_action,
        "total_score": str(total_score),
        "factors": factors,
        "inputs": {
            "market_id": market.id, "question": market.question, "question_zh": market.question_zh,
            "category": market.category, "token_id": token.token_id, "outcome": token.outcome,
            "size": str(s), "fee_rate": str(fee_rate), "best_bid": str(best_bid) if best_bid is not None else None,
            "best_ask": str(best_ask) if best_ask is not None else None,
            "p_exec": str(p_exec) if p_exec is not None else None,
            "fee_per_share": str(fee_ps), "net_cost_per_share": str(net_cost) if net_cost is not None else None,
            "net_edge": str(net_edge) if net_edge is not None else None,
            "expected_roi_per_share": str(expected_roi) if expected_roi is not None else None,
            "model_probability": str(model_probability) if model_probability is not None else None,
            "model_probability_source": "prediction" if model_probability is not None else None,
            "spread": str(spread) if spread is not None else None,
            "depth_shares": str(buy_depth),
            "buy_depth_shares": str(buy_depth),
            "sell_depth_shares": str(bid_depth),
            "sell_vwap": str(sell_vwap) if sell_vwap is not None else None,
            "book_source": book_source,
            "book_is_live": bool(book is not None and str(book_source or "LIVE").upper() == "LIVE"),
            "book_ts": book_ts,
            "book_ts_ms": book_ts_ms,
            "book_age_sec": str(book_age_sec) if book_age_sec is not None else None,
            "book_staleness_sec": staleness_sec,
            "hours_to_resolution": str(q8(hours)) if hours is not None else None,
            "days_to_resolution": str(q8(days)) if days is not None else None,
            "rules_clarity": str(clarity), "rules_clarity_source": rules_clarity_source,
            "exit_slippage": str(exit_slippage) if exit_slippage is not None else None,
            "end_date_utc": market.end_date_utc,
            "prediction_time": prediction_time,
            "prediction_prompt_version": prediction_prompt_version,
        },
        "weights": {k: str(v) for k, v in weights.items()},
    }



def build_market_decisions(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把逐 token（YES/NO）评估汇总为市场级结论：一个市场最多只给一个可执行方向。

    REVIEWABLE：在合法方向中选扣费后每股净优势最高的一边，输出「买 YES」/「买 NO」；
    WATCH / EXCLUDED：没有可执行方向时给出一个代表方向与原因，同样每个市场只占一行。
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for it in items:
        mid = str((it.get("inputs") or {}).get("market_id") or "")
        if mid not in groups:
            groups[mid] = []
            order.append(mid)
        groups[mid].append(it)
    out: list[dict[str, Any]] = []
    for mid in order:
        its = groups[mid]
        reviewable_its = [it for it in its if it["status"] == STATUS_REVIEWABLE]
        note: str | None = None
        both = len(reviewable_its) > 1
        if reviewable_its:
            chosen = max(reviewable_its, key=lambda it: (
                Decimal((it.get("inputs") or {}).get("net_edge") or "0"),
                Decimal(it.get("total_score") or "0"),
            ))
            status = STATUS_REVIEWABLE
            recommendation = f"买 {chosen['inputs']['outcome']}"
            if both:
                note = ("YES/NO 两边都过筛，只推荐每股扣费后优势更高的 "
                        f"{chosen['inputs']['outcome']}（{chosen['inputs']['net_edge']}）")
        else:
            watch_its = [it for it in its if it["status"] == STATUS_WATCH]
            if watch_its:
                status = STATUS_WATCH
                chosen = next((it for it in watch_its if it.get("next_action") == "PREDICT"), watch_its[0])
            else:
                status = STATUS_EXCLUDED
                chosen = its[0]
            recommendation = None
        others = []
        for it in its:
            if it is chosen:
                continue
            oinp = it.get("inputs") or {}
            others.append({
                "outcome": oinp.get("outcome"), "status": it["status"],
                "failed_filters": it.get("failed_filters", []),
                "reasons": it.get("reasons", []),
                "net_edge": oinp.get("net_edge"),
            })
        out.append({
            "market_id": mid, "status": status,
            "recommendation": recommendation,
            "outcome": chosen["inputs"]["outcome"],
            "item": chosen, "other_sides": others,
            "both_reviewable": both, "note": note,
        })
    return out


def _market_category(market: Market) -> str | None:
    if market.category:
        return market.category
    if market.raw_json:
        try:
            from app.services.market import _category

            return _category(json.loads(market.raw_json))
        except Exception:  # noqa: BLE001
            return None
    return None


class ScanService:
    def __init__(self, session: Session, settings: Settings, config: ConfigService,
                 markets: Any = None, clock: Clock | None = None,
                 prediction_service: Any = None,
                 book_provider: Callable[[Market, MarketToken], OrderBookDTO | None] | None = None) -> None:
        self.session = session
        self.settings = settings
        self.config = config
        self.markets = markets
        self.clock = clock or SystemClock()
        self.prediction_service = prediction_service
        self.book_provider = book_provider

    def _latest_prediction(self, market_id: str) -> Prediction | None:
        return self.session.scalar(
            select(Prediction).where(Prediction.market_id == market_id,
                                     Prediction.probability_yes.is_not(None))
            .order_by(Prediction.created_at.desc()).limit(1)
        )

    def _book_for(self, market: Market, token: MarketToken) -> OrderBookDTO | None:
        if self.book_provider is not None:
            try:
                return self.book_provider(market, token)
            except Exception:  # noqa: BLE001
                return None
        if self.markets is not None:
            try:
                return self.markets.book(token.token_id)
            except Exception:  # noqa: BLE001
                return None
        return None

    def _fee_rate(self, market: Market) -> Decimal:
        if market.fee_rate is not None:
            return D(market.fee_rate)
        if self.markets is not None:
            return self.markets.fee_rate(market)
        return ZERO

    def _select_markets(self, cfg: ConfigService, market_ids: list[str] | None,
                        excluded_cats: list[str]) -> tuple[list[Market], dict[str, Any]]:
        from app.services.market import is_excluded_category

        limit = cfg.get_int("scan_max_markets")
        base = select(Market).where(Market.status == "OPEN")
        total_open = int(self.session.scalar(
            select(func.count()).select_from(Market).where(Market.status == "OPEN")
        ) or 0)
        if market_ids:
            base = base.where(Market.id.in_(market_ids))
        # 明确顺序：先按到期时间升序（无到期日排后），再按 id；先过滤类别，再截取 limit
        rows = list(self.session.scalars(
            base.order_by(Market.end_date_utc.is_(None), Market.end_date_utc.asc(), Market.id.asc())
        ).all())
        eligible: list[Market] = []
        excluded_by_category = 0
        excluded_by_time_window = 0
        now = self.clock.now()
        min_hours = float(cfg.get_raw("scan_min_hours"))
        max_days = float(cfg.get_raw("scan_max_days"))
        for m in rows:
            if is_excluded_category(_market_category(m), excluded_cats):
                excluded_by_category += 1
                continue
            # 取样前先去掉已到期/太近/太远的市场，避免它们占满最早的 50 个名额
            end = parse_iso(m.end_date_utc) if m.end_date_utc else None
            if end is None:
                excluded_by_time_window += 1
                continue
            hours = (end - now).total_seconds() / 3600.0
            if hours <= 0 or hours < min_hours or hours > max_days * 24:
                excluded_by_time_window += 1
                continue
            eligible.append(m)
        selected = eligible[:max(limit, 1)] if not market_ids else eligible[:max(limit, len(eligible))]
        scope = {
            "label": "本地市场扫描（仅本地 SQLite 已缓存 OPEN 市场，非全站）",
            "mode": "LOCAL_CACHE",
            "is_full_market": False,
            "order": "end_date_utc ASC, id ASC（无到期日排后）",
            "total_open_local": total_open,
            "excluded_by_category": excluded_by_category,
            "excluded_by_time_window": excluded_by_time_window,
            "eligible_markets": len(eligible),
            "selected_markets": len(selected),
            "market_limit": limit,
            "requested_market_ids": len(market_ids) if market_ids else None,
        }
        return selected, scope

    def _evaluate_token(self, *, market: Market, token: MarketToken, pred: Prediction | None,
                        p_yes: Decimal | None, clarity: Decimal | None,
                        clarity_src: str, now) -> dict[str, Any]:
        if token.outcome == "YES":
            p_model = p_yes
        else:
            p_model = (Decimal("1") - p_yes) if p_yes is not None else None
        book = self._book_for(market, token)
        result = evaluate_market(
            market=market, token=token, book=book, config=self.config, now=now,
            fee_rate=self._fee_rate(market), model_probability=p_model,
            rules_clarity=clarity, rules_clarity_source=clarity_src,
            prediction_time=pred.created_at if pred is not None else None,
            prediction_prompt_version=pred.prompt_version if pred is not None else None,
        )
        result["prediction_id"] = pred.id if pred is not None else None
        result["inputs"]["prediction_time"] = pred.created_at if pred is not None else None
        result["inputs"]["prediction_prompt_version"] = pred.prompt_version if pred is not None else None
        return result

    def _prediction_context(self, pred: Prediction | None) -> tuple[Decimal | None, Decimal | None, str]:
        p_yes = D(pred.probability_yes) if pred is not None and pred.probability_yes else None
        clarity = None
        clarity_src = "default"
        if pred is not None and pred.payload_json:
            try:
                payload = json.loads(pred.payload_json)
                if payload.get("rules_clarity") is not None:
                    clarity = D(str(payload["rules_clarity"]))
                    clarity_src = "prediction"
            except Exception:  # noqa: BLE001
                pass
        return p_yes, clarity, clarity_src

    def run_scan(self, *, top_n: int | None = None, enrich_llm: bool = False,
                 manual: bool = True, market_ids: list[str] | None = None) -> dict[str, Any]:
        cfg = self.config
        excluded_cats = cfg.get_raw("market_excluded_categories") or []
        if not isinstance(excluded_cats, list):
            excluded_cats = []
        markets, scope = self._select_markets(cfg, market_ids, excluded_cats)
        now = self.clock.now()
        items: list[dict[str, Any]] = []
        evaluated_markets = 0
        llm_calls = 0
        for market in markets:
            tokens = list(self.session.scalars(
                select(MarketToken).where(
                    MarketToken.market_id == market.id,
                    MarketToken.outcome.in_(("YES", "NO")),
                ).order_by(MarketToken.outcome_index.asc(), MarketToken.token_id.asc())
            ).all())
            if not tokens:
                continue
            evaluated_markets += 1
            pred = self._latest_prediction(market.id)
            p_yes, clarity, clarity_src = self._prediction_context(pred)
            for token in tokens:
                items.append(self._evaluate_token(
                    market=market, token=token, pred=pred, p_yes=p_yes,
                    clarity=clarity, clarity_src=clarity_src, now=now,
                ))

        # 可选：仅对“只差模型概率”的重点候选调用 primary LLM（CST-02），按市场去重调用一次
        if enrich_llm and self.prediction_service is not None:
            daily_limit = cfg.get_int("scan_daily_llm_limit")
            cap = max(daily_limit - self._llm_calls_today(), 0)
            candidates = [it for it in items if it["failed_filters"] == ["NO_MODEL_PROBABILITY"]]
            candidates.sort(key=lambda x: Decimal(x["inputs"]["depth_shares"] or "0"), reverse=True)
            picked: list[str] = []
            for it in candidates:
                mid = it["inputs"]["market_id"]
                if mid not in picked:
                    picked.append(mid)
            for mid in picked[:cap]:
                try:
                    res = self.prediction_service.predict_one(mid, role="primary", manual=manual)
                    llm_calls += 1
                    market = self.session.get(Market, mid)
                    if market is None:
                        continue
                    p_yes_new = D(res["probability_yes"])
                    clarity_new = D(str((res.get("payload") or {}).get("rules_clarity") or
                                        cfg.get_raw("scan_default_rules_clarity")))
                    tokens = list(self.session.scalars(
                        select(MarketToken).where(
                            MarketToken.market_id == mid,
                            MarketToken.outcome.in_(("YES", "NO")),
                        ).order_by(MarketToken.outcome_index.asc(), MarketToken.token_id.asc())
                    ).all())
                    new_items: list[dict[str, Any]] = []
                    for token in tokens:
                        if token.outcome == "YES":
                            p_model = p_yes_new
                        else:
                            p_model = Decimal("1") - p_yes_new
                        fresh = evaluate_market(
                            market=market, token=token, book=self._book_for(market, token),
                            config=cfg, now=now, fee_rate=self._fee_rate(market),
                            model_probability=p_model, rules_clarity=clarity_new,
                            rules_clarity_source="prediction",
                            prediction_time=res.get("created_at") or now_iso(self.clock),
                            prediction_prompt_version=res.get("prompt_version"),
                        )
                        fresh["prediction_id"] = res["id"]
                        fresh["inputs"]["prediction_time"] = res.get("created_at") or now_iso(self.clock)
                        fresh["inputs"]["prediction_prompt_version"] = res.get("prompt_version")
                        new_items.append(fresh)
                    items = [it for it in items if it["inputs"]["market_id"] != mid] + new_items
                except Exception as exc:  # noqa: BLE001
                    for it in items:
                        if it["inputs"]["market_id"] == mid:
                            it["llm_error"] = f"{type(exc).__name__}: {exc}"

        reviewable = [it for it in items if it["status"] == STATUS_REVIEWABLE]
        reviewable.sort(key=lambda x: Decimal(x["total_score"]), reverse=True)
        if top_n:
            reviewable = reviewable[:top_n]
        watch = [it for it in items if it["status"] == STATUS_WATCH]
        excluded = [it for it in items if it["status"] == STATUS_EXCLUDED]
        decisions = build_market_decisions(items)
        candidate_decisions = [d for d in decisions if d["status"] == STATUS_REVIEWABLE]
        candidate_decisions.sort(key=lambda d: Decimal(d["item"]["total_score"]), reverse=True)
        if top_n:
            candidate_decisions = candidate_decisions[:top_n]
        watch_decisions = [d for d in decisions if d["status"] == STATUS_WATCH]
        excluded_decisions = [d for d in decisions if d["status"] == STATUS_EXCLUDED]
        reason_counter: Counter[str] = Counter()
        for it in items:
            if it["status"] != STATUS_REVIEWABLE:
                for code in it["failed_filters"]:
                    reason_counter[code] += 1
        scope["outcomes_evaluated"] = len(items)
        return {
            "generated_at": iso(now),
            "scope": scope,
            "evaluated_markets": evaluated_markets,
            "evaluated_outcomes": len(items),
            "included_count": len(reviewable),
            "watch_count": len(watch),
            "excluded_count": len(excluded),
            "decision_counts": {"reviewable": len(candidate_decisions),
                                "watch": len(watch_decisions),
                                "excluded": len(excluded_decisions)},
            "reason_counts": dict(reason_counter),
            "reason_labels": REASON_LABELS,
            "llm_calls": llm_calls,
            "weights": {k: str(v) for k, v in (cfg.get_raw("scan_weights_json") or {}).items()},
            "thresholds": {
                "max_spread": str(cfg.get_decimal("scan_max_spread")),
                "min_depth": str(cfg.get_decimal("scan_min_depth")),
                "min_hours": str(cfg.get_raw("scan_min_hours")),
                "max_days": str(cfg.get_raw("scan_max_days")),
                "min_rules_clarity": str(cfg.get_decimal("scan_min_rules_clarity")),
                "min_net_edge": str(cfg.get_decimal("scan_min_net_edge")),
                "min_probability": str(cfg.get_decimal("scan_min_probability")),
                "max_probability": str(cfg.get_decimal("scan_max_probability")),
                "size": str(cfg.get_raw("scan_default_size")),
                "book_staleness_sec": str(cfg.get_int("book_staleness_sec")),
            },
            # 兼容旧调用：items 仅可复核；all_items 为全部结果
            "items": reviewable,
            "reviewable_items": reviewable,
            "watch_items": watch,
            "excluded_items": excluded,
            # 市场级决策：每个市场最多一行、最多一个「买 YES / 买 NO」建议（前端主视图使用）
            "candidate_decisions": candidate_decisions,
            "watch_decisions": watch_decisions,
            "excluded_decisions": excluded_decisions,
            "all_items": items,
        }

    def _llm_calls_today(self) -> int:
        from app.models import LlmUsageLog

        day = self.clock.now().strftime("%Y-%m-%d")
        rows = self.session.scalars(select(LlmUsageLog).where(
            LlmUsageLog.ts.like(f"{day}%"), LlmUsageLog.purpose == "SCAN",
            LlmUsageLog.role == "primary", LlmUsageLog.status == "SUCCESS",
        )).all()
        return len(rows)
