"""订单服务：预览、提交、撤单、状态机、模拟盘成交（05 §3 / 06 §4/§6.4）。"""
from __future__ import annotations

import logging
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.adapters.polymarket_public import OrderBookDTO, PolymarketPublicClient
from app.clock import Clock, SystemClock, iso, now_iso, parse_iso
from app.config import Settings
from app.errors import (
    AppError, Conflict, ExchangeError, InsufficientBalance, InsufficientFundsForMinSize,
    InsufficientShares, InvalidOrder, LiveLockedError, NotFound, OrderIdentityUnverifiedError,
    ReadOnlyModeError, RiskRejected,
)
from app.models import (
    Market, MarketToken, Order, OrderEvent, OrderbookSnapshot, Position, Trade, TradingBook,
)
from app.money import D, ZERO, money_str, q8
from app.runtime import RuntimeState
from app.services.audit import AuditService
from app.services.cash_ledger import NON_TERMINAL_ORDER_STATUSES, CashLedgerService
from app.services.config_service import ConfigService
from app.services.fees import fee_est, fee_per_share, vwap_for_buy, vwap_for_sell
from app.services.market import MarketService
from app.services.metrics import net_edge_calc
from app.services.paper import FillLeg, book_age_ok, match_active, match_passive
from app.services.positions import PositionService
from app.services.risk import RiskResult, RiskService

TERMINAL_STATUSES = ("FILLED", "CANCELED", "REJECTED", "EXPIRED")
TRANSITIONS: dict[str, tuple[str, ...]] = {
    "SUBMITTING": ("OPEN", "PARTIALLY_FILLED", "FILLED", "REJECTED", "UNKNOWN"),
    "OPEN": ("PARTIALLY_FILLED", "FILLED", "CANCEL_REQUESTED", "EXPIRED", "UNKNOWN"),
    "PARTIALLY_FILLED": ("PARTIALLY_FILLED", "FILLED", "CANCEL_REQUESTED", "EXPIRED", "UNKNOWN"),
    "CANCEL_REQUESTED": ("CANCELED", "PARTIALLY_FILLED", "FILLED", "UNKNOWN"),
    "UNKNOWN": ("OPEN", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "REJECTED"),
    "FILLED": (),
    "CANCELED": (),
    "REJECTED": (),
    "EXPIRED": (),
}

logger = logging.getLogger(__name__)

@dataclass
class BookForPreview:
    book: OrderBookDTO | None


def v2_position_id(market: Market, token: MarketToken) -> str | None:
    """Protocol V2 市场（Gamma raw_json `version == "v2"`）返回该 outcome 的 positionId。

    这类市场必须按 positionIds 下单并由 SDK 以 Exchange V3（EIP-712 版本 3）签名；
    旧市场返回 None（继续用 token_id + Exchange V2）。非 v2 或数据缺失时返回 None。
    """
    if not market.raw_json:
        return None
    try:
        raw = json.loads(market.raw_json)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(raw, dict) or str(raw.get("version") or "").strip().lower() != "v2":
        return None
    pids = raw.get("positionIds")
    tids = raw.get("clobTokenIds")
    try:
        if isinstance(pids, str):
            pids = json.loads(pids)
        if isinstance(tids, str):
            tids = json.loads(tids)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(pids, list) or not pids:
        return None
    if isinstance(tids, list):
        tid_strs = [str(x) for x in tids]
        if token.token_id in tid_strs:
            idx = tid_strs.index(token.token_id)
            if idx < len(pids):
                return str(pids[idx])
    idx = int(token.outcome_index or 0)
    if 0 <= idx < len(pids):
        return str(pids[idx])
    return None


def is_v2_market(market: Market) -> bool:
    if not market.raw_json:
        return False
    try:
        raw = json.loads(market.raw_json)
    except Exception:  # noqa: BLE001
        return False
    return isinstance(raw, dict) and str(raw.get("version") or "").strip().lower() == "v2"


class OrderService:
    def __init__(self, session: Session, settings: Settings, runtime: RuntimeState,
                 config: ConfigService, markets: MarketService, clock: Clock | None = None,
                 clob_factory: Callable[[Settings], Any] | None = None) -> None:
        self.session = session
        self.settings = settings
        self.runtime = runtime
        self.config = config
        self.markets = markets
        self.clock = clock or SystemClock()
        self.ledger = CashLedgerService(session, self.clock)
        self.positions = PositionService(session, self.clock)
        self.risk = RiskService(session, config, runtime, settings, self.clock)
        self.audit = AuditService(session, self.clock)
        self.clob_factory = clob_factory

    # ---------------- 状态机 ----------------
    def transition(self, order: Order, to_status: str, reason: str,
                   payload: Any = None, ts: str | None = None) -> None:
        frm = order.status
        if to_status == frm:
            # PARTIALLY_FILLED → PARTIALLY_FILLED 允许（追加成交）
            if to_status != "PARTIALLY_FILLED":
                return
        if to_status not in TRANSITIONS.get(frm, ()):
            raise Conflict(f"非法订单状态转换: {frm} → {to_status}")
        when = ts or now_iso(self.clock)
        self.session.add(OrderEvent(
            order_id=order.id, from_status=frm, to_status=to_status, reason=reason,
            exchange_payload_json=json.dumps(payload, ensure_ascii=False, default=str) if payload is not None else None,
            created_at=when,
        ))
        order.status = to_status
        order.updated_at = when
        self.session.flush()

    # ---------------- 查询 ----------------
    def get(self, order_id_or_client: str) -> Order | None:
        o = self.session.get(Order, order_id_or_client)
        if o is not None:
            return o
        return self.session.scalar(select(Order).where(Order.client_order_id == order_id_or_client))

    def _get_book(self, book_id: str) -> TradingBook:
        book = self.session.get(TradingBook, book_id)
        if book is None:
            raise NotFound(f"book 不存在: {book_id}")
        return book

    def _parse_order_inputs(self, price: Any, size: Any) -> tuple[Decimal, Decimal]:
        try:
            p = D(str(price))
            s = D(str(size))
        except Exception as exc:  # noqa: BLE001
            raise InvalidOrder(f"无效价格/股数: {exc}") from exc
        return p, s

    # ---------------- 检查清单（TRD-15） ----------------
    def _checklist(self, *, market: Market, side: str, price: Decimal, size: Decimal,
                   fee_rate: Decimal, p_exec: Decimal | None,
                   model_probability: Decimal | None) -> tuple[list[dict], bool]:
        if not self.config.get_bool("checklist_enabled"):
            return [], False
        hints: list[dict] = []
        blocking_enabled = self.config.get_bool("checklist_blocking")
        if side == "BUY":
            min_p = self.config.get_decimal("checklist_min_price")
            max_p = self.config.get_decimal("checklist_max_price")
            avoid_above = self.config.get_decimal("checklist_avoid_new_above")
            if price < min_p:
                hints.append({"code": "PRICE_BELOW_PREFERRED_RANGE", "level": "hint",
                              "message": f"价格 {price} 低于偏好区间下限 {min_p}（15¢ 以下不买彩票）"})
            if price > max_p:
                hints.append({"code": "PRICE_ABOVE_PREFERRED_RANGE", "level": "hint",
                              "message": f"价格 {price} 高于偏好区间上限 {max_p}"})
            if price > avoid_above:
                hints.append({"code": "AVOID_NEW_POSITION_ABOVE", "level": "hint",
                              "message": f"价格 {price} 高于 {avoid_above}：不建议开新仓"})
            if model_probability is not None and p_exec is not None:
                edge = net_edge_calc(model_probability, p_exec, fee_rate).net_edge
                need = self.config.get_decimal("checklist_min_edge_points")
                if edge < need:
                    hints.append({"code": "EDGE_BELOW_CHECKLIST", "level": "hint",
                                  "message": f"估计净 edge {edge} 低于清单要求 {need}"})
        for h in hints:
            h["blocking"] = blocking_enabled
        return hints, blocking_enabled and bool(hints)

    # ---------------- 预览 ----------------
    def _market_order_price(self, *, book: OrderBookDTO | None, side: str, size: Decimal,
                            market: Market) -> Decimal:
        """市价单（按设定股数吃单）：要求实时新鲜盘口，返回能吃完 size 股的最差保护价。

        真正的成交价仍按盘口档位逐档成交（通常不高于该保护价），不会以保护价成交；
        仅用于给交易所订单签名与本地风控/资金占用估算。
        """
        if book is None:
            raise InvalidOrder("市价单需要实时盘口：当前无可用盘口")
        if str(book.source or "LIVE").upper() != "LIVE":
            raise InvalidOrder("市价单需要实时盘口：当前只有历史快照")
        if not book_age_ok(book, self.clock.now(), self.config.get_int("book_staleness_sec")):
            raise InvalidOrder("市价单需要新鲜盘口：盘口已过期，请稍后重试")
        levels = book.asks if side == "BUY" else book.bids
        ordered = sorted(((D(l.price), D(l.size)) for l in levels if D(l.size) > 0 and D(l.price) > 0),
                         key=lambda x: x[0], reverse=(side == "SELL"))
        need = size
        filled = ZERO
        worst: Decimal | None = None
        for price, qty in ordered:
            take = min(need - filled, qty)
            if take <= 0:
                continue
            filled += take
            worst = price
            if filled >= need:
                break
        if worst is None or filled < need:
            avail = sum((q for _, q in ordered), ZERO)
            raise InvalidOrder(f"市价单盘口深度不足：需要 {size} 股，当前可成交 {q8(avail)} 股")
        return worst

    def preview(self, *, book_id: str, market_id: str, token_id: str, side: str,
                price: Any, size: Any, order_type: str = "GTC",
                model_probability: Any = None, market_order: bool = False) -> dict[str, Any]:
        book_row = self._get_book(book_id)
        market = self.markets.get(market_id)
        if market is None:
            raise NotFound(f"market 不存在: {market_id}")
        token = self.session.get(MarketToken, token_id)
        if token is None or token.market_id != market.id:
            raise InvalidOrder("token 不存在或不属于该市场")
        if side not in ("BUY", "SELL"):
            raise InvalidOrder("side 必须为 BUY 或 SELL")
        fee_rate = self.markets.fee_rate(market)
        book = self.markets.book(token_id)
        if market_order:
            try:
                size_d = D(str(size))
            except Exception as exc:  # noqa: BLE001
                raise InvalidOrder(f"无效股数: {exc}") from exc
            if size_d <= 0:
                raise InvalidOrder("股数必须大于 0")
            price_d = self._market_order_price(book=book, side=side, size=size_d, market=market)
            order_type = "FAK"
        else:
            price_d, size_d = self._parse_order_inputs(price, size)
        p_exec: Decimal | None = None
        if book is not None and side == "BUY":
            p_exec, _ = vwap_for_buy([(b.price, b.size) for b in book.asks], size_d)
        elif book is not None and side == "SELL":
            p_exec, _ = vwap_for_sell([(b.price, b.size) for b in book.bids], size_d)
        ref_price = p_exec if p_exec is not None else price_d
        fps = fee_per_share(fee_rate, ref_price)
        fee_estimated = fee_est(size_d, fee_rate, ref_price)
        available = self.ledger.available_cash(book_id)
        cash_balance = self.ledger.cash_balance(book_id)
        reserved = self.ledger.reserved_cash(book_id)
        positions = PositionService(self.session, self.clock)
        sellable = positions.sellable_qty(book_id, token_id)
        min_size = D(market.min_order_size) if market.min_order_size else ZERO
        min_order_cost = q8(min_size * price_d + fee_est(min_size, fee_rate, price_d))
        max_buy = ZERO
        if side == "BUY" and price_d > 0:
            per_share = price_d + fee_per_share(fee_rate, price_d)
            if per_share > 0:
                raw = (available / per_share)
                max_buy = (raw * Decimal("100")).to_integral_value(rounding="ROUND_FLOOR") / Decimal("100")
                if max_buy < min_size:
                    max_buy = ZERO
        insufficient_min = side == "BUY" and min_size > 0 and available < min_order_cost
        model_p = D(str(model_probability)) if model_probability is not None else None
        net_edge_info = None
        if model_p is not None and p_exec is not None:
            if side == "BUY":
                r = net_edge_calc(model_p, p_exec, fee_rate)
            else:
                r = net_edge_calc(Decimal("1") - model_p, p_exec, fee_rate)
            net_edge_info = {
                "p_exec": money_str(r.p_exec), "fee_per_share": money_str(r.fee_per_share),
                "net_cost_per_share": money_str(r.net_cost_per_share),
                "net_edge": money_str(r.net_edge),
                "expected_roi_per_share": money_str(r.expected_roi_per_share),
            }
        hints, blocked_by_checklist = self._checklist(
            market=market, side=side, price=price_d, size=size_d, fee_rate=fee_rate,
            p_exec=p_exec, model_probability=model_p,
        )
        # 风控预检（不落单、不写拒绝事件）
        equity = self.ledger.total_equity(book_id)
        risk = self.risk.evaluate(
            mode=book_row.mode, book_id=book_id, side=side, order_type=order_type,
            price=price_d, size=size_d, market=market, token=token, book=book,
            available_cash=available, sellable_qty=sellable, equity=equity,
            confirm=True, reconfirm_deviation=True,
        )
        immediate_estimate = None
        size_reference = None
        if (book is not None and book.source == "LIVE" and 0 < price_d < 1
                and book_age_ok(book, self.clock.now(), self.config.get_int("book_staleness_sec"))):
            matched = match_active(side=side, limit_price=price_d, size=size_d,
                                   order_type=order_type, book=book, fee_rate=fee_rate)
            filled = matched.filled
            gross = sum((leg.price * leg.size for leg in matched.fills), ZERO)
            fee = sum((leg.fee for leg in matched.fills), ZERO)
            immediate_estimate = {
                "fillable_qty": money_str(filled),
                "average_price": money_str(q8(gross / filled)) if filled else None,
                "fee": money_str(fee),
                "amount": money_str(q8(gross + fee if side == "BUY" else gross - fee)),
                "ts_ms": book.ts_ms,
            }
            size_reference = self._preview_size_reference(
                book_id=book_id, mode=book_row.mode, side=side, order_type=order_type,
                price=price_d, market=market, token=token, book=book, fee_rate=fee_rate,
                available=available, sellable=sellable, equity=equity, min_size=min_size,
                model_probability=model_p,
            )
        return {
            "market_id": market.id, "token_id": token_id, "side": side, "order_type": order_type,
            "market_order": bool(market_order),
            "immediate_estimate": immediate_estimate, "size_reference": size_reference,
            "price": money_str(price_d), "size": money_str(size_d),
            "p_exec": money_str(p_exec) if p_exec is not None else None,
            "fee_rate": money_str(fee_rate), "fee_per_share": money_str(fps),
            "fee_estimated": money_str(fee_estimated),
            "notional": money_str(q8(price_d * size_d)),
            "total_cost_estimate": money_str(q8(price_d * size_d + fee_estimated)),
            "available_cash": money_str(available), "cash_balance": money_str(cash_balance),
            "reserved_cash": money_str(reserved), "total_equity": money_str(equity),
            "sellable_qty": money_str(sellable),
            "min_order_size": money_str(min_size), "min_order_cost": money_str(min_order_cost),
            "max_buy_shares": money_str(max_buy),
            "insufficient_funds_for_min_size": insufficient_min,
            "insufficient_funds_message": (
                f"资金不足以满足最小下单量 {min_size} 股：至少需要 {min_order_cost} USDC"
                if insufficient_min else None
            ),
            "max_spread_note": "taker 按 VWAP 计费，不再另扣滑点" if p_exec is not None else "盘口不可用",
            "net_edge": net_edge_info,
            "checklist_hints": hints,
            "blocked_by_checklist": blocked_by_checklist,
            "risk_violations": risk.to_dicts(),
            "risk_passed": risk.passed,
        }

    # ---------------- 提交 ----------------
    def _preview_size_reference(self, *, book_id: str, mode: str, side: str, order_type: str,
                                price: Decimal, market: Market, token: MarketToken, book: OrderBookDTO,
                                fee_rate: Decimal, available: Decimal, sellable: Decimal,
                                equity: Decimal, min_size: Decimal,
                                model_probability: Decimal | None) -> dict[str, Any]:
        base = available if side == "BUY" else sellable
        unit_cost = price + fee_per_share(fee_rate, price)
        max_qty = self.config.get_decimal("max_single_order_usd") / price
        raw_pcts = ([self.config.get_raw("preview_buy_reference_pct")] if side == "BUY"
                    else self.config.get_raw("preview_sell_reference_pcts"))
        options = []
        if not isinstance(raw_pcts, list):
            return {"options": options, "min_qty": money_str(min_size)}
        pcts = set()
        for raw_pct in raw_pcts:
            try:
                pcts.add(D(str(raw_pct)))
            except ValueError:
                continue
        seen_qty = set()
        for pct in sorted(pcts):
            if base <= 0 or not 0 < pct <= 1:
                continue
            qty = min(base * pct / unit_cost if side == "BUY" else base * pct, max_qty)
            qty = (qty * 100).to_integral_value(rounding="ROUND_FLOOR") / 100
            if qty <= 0 or qty < min_size or qty in seen_qty:
                continue
            seen_qty.add(qty)
            # 与主预览保持一致：RK-12 价格偏离由提交时的 reconfirm 流程确认，不在这里把参考股数滤空
            risk = self.risk.evaluate(
                mode=mode, book_id=book_id, side=side, order_type=order_type,
                price=price, size=qty, market=market, token=token, book=book,
                available_cash=available, sellable_qty=sellable, equity=equity, confirm=True,
                reconfirm_deviation=True,
            )
            projected = match_active(side=side, limit_price=price, size=qty,
                                     order_type=order_type, book=book, fee_rate=fee_rate)
            if not risk.passed or projected.filled < qty:
                continue
            average = q8(sum((leg.price * leg.size for leg in projected.fills), ZERO) / qty)
            _, blocked = self._checklist(
                market=market, side=side, price=price, size=qty, fee_rate=fee_rate,
                p_exec=average, model_probability=model_probability,
            )
            if blocked:
                continue
            limit_cost = q8(price * qty + fee_est(qty, fee_rate, price))
            if side == "BUY" and limit_cost > base * pct:
                continue
            options.append({
                "target_pct": money_str(pct), "qty": money_str(qty),
                "actual_pct": money_str(q8((limit_cost if side == "BUY" else qty) / base)),
                "limit_cost": money_str(limit_cost) if side == "BUY" else None,
            })
        return {"options": options, "min_qty": money_str(min_size)}

    def submit(self, *, book_id: str, market_id: str, token_id: str, side: str,
               price: Any, size: Any, order_type: str = "GTC",
               client_order_id: str | None = None, confirm: bool = False,
               expiration_utc: str | None = None, reconfirm_deviation: bool = False,
               actor: str = "ui", model_probability: Any = None,
               market_order: bool = False) -> Order:
        coid = client_order_id or str(uuid.uuid4())
        existing = self.session.scalar(select(Order).where(Order.client_order_id == coid))
        if existing is not None:
            return existing  # 幂等
        book_row = self._get_book(book_id)
        if not confirm:
            raise InvalidOrder("提交订单需要 confirm=true")
        if book_row.mode not in ("PAPER", "LIVE"):
            raise ReadOnlyModeError("READ_ONLY 账本不允许下单")
        # 运行模式必须匹配
        if book_row.mode == "PAPER" and self.runtime.mode not in ("PAPER", "READ_ONLY"):
            raise InvalidOrder("当前模式与账本不一致")
        if self.runtime.mode == "READ_ONLY":
            raise ReadOnlyModeError("当前为 READ_ONLY 模式")
        market = self.markets.get(market_id)
        if market is None:
            raise NotFound(f"market 不存在: {market_id}")
        token = self.session.get(MarketToken, token_id)
        if token is None or token.market_id != market.id:
            raise InvalidOrder("token 不存在或不属于该市场")
        if side not in ("BUY", "SELL"):
            raise InvalidOrder("side 必须为 BUY 或 SELL")
        fee_rate = self.markets.fee_rate(market)
        book_dto = self.markets.book(token_id)
        if market_order:
            try:
                size_d = D(str(size))
            except Exception as exc:  # noqa: BLE001
                raise InvalidOrder(f"无效股数: {exc}") from exc
            if size_d <= 0:
                raise InvalidOrder("股数必须大于 0")
            price_d = self._market_order_price(book=book_dto, side=side, size=size_d, market=market)
            order_type = "FAK"
            expiration_utc = None
        else:
            price_d, size_d = self._parse_order_inputs(price, size)
            if order_type == "GTD":
                if not expiration_utc:
                    raise InvalidOrder("GTD 必须提供 expiration_utc")
                exp = parse_iso(expiration_utc)
                if exp is None or exp <= self.clock.now():
                    raise InvalidOrder("GTD 过期时间必须在未来")
            elif expiration_utc:
                expiration_utc = None
        available = self.ledger.available_cash(book_id)
        equity = self.ledger.total_equity(book_id)
        sellable = self.positions.sellable_qty(book_id, token_id)

        risk: RiskResult = self.risk.evaluate(
            mode=book_row.mode, book_id=book_id, side=side, order_type=order_type,
            price=price_d, size=size_d, market=market, token=token, book=book_dto,
            available_cash=available, sellable_qty=sellable, equity=equity,
            confirm=confirm, reconfirm_deviation=reconfirm_deviation,
        )
        if not risk.passed:
            self.risk.log_rejection(risk, actor=actor, market_id=market.id)
            self.session.commit()
            codes = {x.code for x in risk.violations}
            details = {"violations": risk.to_dicts(), "rules": sorted({x.rule for x in risk.violations})}
            if "INSUFFICIENT_FUNDS_FOR_MIN_SIZE" in codes:
                msg = next(x.message for x in risk.violations if x.code == "INSUFFICIENT_FUNDS_FOR_MIN_SIZE")
                raise InsufficientFundsForMinSize(msg, details=details)
            if "ORDER_IDENTITY_UNVERIFIED" in codes:
                raise OrderIdentityUnverifiedError("A-09 未验证，LIVE 禁用", details=details)
            if "LIVE_LOCKED" in codes:
                raise LiveLockedError("LIVE 未解锁或未授权", details=details)
            if codes <= {"INSUFFICIENT_BALANCE"}:
                raise InsufficientBalance("可用资金不足", details=details)
            if codes <= {"INSUFFICIENT_SHARES"}:
                raise InsufficientShares("可卖股数不足", details=details)
            raise RiskRejected("风控拒绝", details=details)

        model_p = D(str(model_probability)) if model_probability is not None else None
        p_exec = None
        if book_dto is not None:
            if side == "BUY":
                p_exec, _ = vwap_for_buy([(b.price, b.size) for b in book_dto.asks], size_d)
            else:
                p_exec, _ = vwap_for_sell([(b.price, b.size) for b in book_dto.bids], size_d)
        hints, blocked = self._checklist(
            market=market, side=side, price=price_d, size=size_d, fee_rate=fee_rate,
            p_exec=p_exec, model_probability=model_p,
        )
        if blocked:
            self.audit.log("RISK_REJECTED", actor=actor, entity_type="market", entity_id=market.id,
                           details={"rules": ["CHECKLIST"], "hints": hints})
            self.audit.risk_event("RISK_REJECTED", "WARN", "下单前检查清单拦截", market_id=market.id,
                                  details={"hints": hints})
            self.session.commit()
            raise RiskRejected("下单前检查清单拦截", details={"violations": hints, "rules": ["CHECKLIST"]})

        ts = now_iso(self.clock)
        order = Order(
            client_order_id=coid, book_id=book_id, market_id=market.id, token_id=token_id,
            outcome=token.outcome, side=side, order_type=order_type, price=money_str(price_d),
            size=money_str(size_d), filled_size="0.00000000", fee_paid="0.00000000",
            expiration_utc=expiration_utc, status="SUBMITTING", source="APP",
            simulated=1 if book_row.mode == "PAPER" else 0,
            raw_json=json.dumps({"market_order": True}) if market_order else None,
            created_at=ts, updated_at=ts,
        )
        self.session.add(order)
        self.session.flush()
        self.session.add(OrderEvent(order_id=order.id, from_status=None, to_status="SUBMITTING",
                                    reason="created", created_at=ts))
        self.audit.log("ORDER_CREATED", actor=actor, entity_type="order", entity_id=order.id,
                       details={"mode": book_row.mode, "side": side, "price": str(price_d),
                                "size": str(size_d), "client_order_id": coid})
        if book_row.mode == "PAPER":
            self._submit_paper(order, market, fee_rate, book_dto)
        else:
            self._submit_live(order, market, token, price_d, size_d, fee_rate)
        self.session.flush()
        return order

    def _apply_leg(self, order: Order, market: Market, leg: FillLeg, ts: str,
                   source: str = "APP", exchange_trade_id: str | None = None) -> Trade:
        trade = Trade(
            exchange_trade_id=exchange_trade_id, order_id=order.id, book_id=order.book_id,
            market_id=order.market_id, token_id=order.token_id, outcome=order.outcome,
            side=order.side, price=money_str(leg.price), size=money_str(leg.size),
            fee=money_str(leg.fee), fee_asset="USDC", liquidity_role=leg.role,
            source=source, simulated=order.simulated, traded_at=ts, created_at=ts,
        )
        self.session.add(trade)
        self.session.flush()
        self.positions.apply_fill(trade)
        # 汇总
        prev_filled = D(order.filled_size)
        prev_notional = prev_filled * (D(order.avg_fill_price) if order.avg_fill_price else ZERO)
        new_filled = prev_filled + leg.size
        new_notional = prev_notional + leg.price * leg.size
        order.filled_size = money_str(new_filled)
        order.avg_fill_price = money_str(new_notional / new_filled) if new_filled > 0 else None
        order.fee_paid = money_str(D(order.fee_paid) + leg.fee)
        return trade

    def _apply_match(self, order: Order, market: Market, fills: list[FillLeg], ts: str,
                     source: str = "APP") -> None:
        for leg in fills:
            self._apply_leg(order, market, leg, ts, source=source)
        filled = D(order.filled_size)
        size = D(order.size)
        if filled >= size:
            self.transition(order, "FILLED", "filled", ts=ts)
        elif filled > 0:
            if order.status in ("SUBMITTING", "OPEN"):
                self.transition(order, "PARTIALLY_FILLED", "partially_filled", ts=ts)
            elif order.status == "PARTIALLY_FILLED":
                self.transition(order, "PARTIALLY_FILLED", "more_filled", ts=ts)
            elif order.status == "CANCEL_REQUESTED":
                self.transition(order, "PARTIALLY_FILLED", "filled_during_cancel", ts=ts)
            elif order.status == "UNKNOWN":
                self.transition(order, "PARTIALLY_FILLED", "reconciled_fills", ts=ts)

    def _submit_paper(self, order: Order, market: Market, fee_rate: Decimal,
                      book: OrderBookDTO | None) -> None:
        now = self.clock.now()
        ts = now_iso(self.clock)
        size = D(order.size)
        price = D(order.price)
        max_age = self.config.get_int("paper_book_max_age_sec")
        if book is None:
            if order.order_type in ("FOK", "FAK"):
                # 状态机：SUBMITTING → OPEN → EXPIRED
                self.transition(order, "OPEN", "accepted_no_book", ts=ts)
                self.transition(order, "EXPIRED", "NO_BOOK", ts=ts)
            else:
                self.transition(order, "OPEN", "NO_BOOK", ts=ts)
            order.last_error = "NO_BOOK"
            return
        result = match_active(
            side=order.side, limit_price=price, size=size, order_type=order.order_type,
            book=book, fee_rate=fee_rate, now=now, max_age_sec=max_age,
        )
        if result.fills:
            self._apply_match(order, market, result.fills, ts)
        if D(order.filled_size) >= size:
            return
        if result.status_hint == "FILLED":
            return
        if result.status_hint == "EXPIRED":
            if order.status == "SUBMITTING":
                # 状态机：SUBMITTING → OPEN → EXPIRED（FOK/FAK 无成交直接失效）
                self.transition(order, "OPEN", "accepted_no_fill", ts=ts)
                self.transition(order, "EXPIRED", result.reason or "EXPIRED", ts=ts)
            elif order.status == "PARTIALLY_FILLED":
                # FAK 部分成交后剩余取消
                self.transition(order, "CANCEL_REQUESTED", "FAK_REMAINDER_CANCELED", ts=ts)
                self.transition(order, "CANCELED", "FAK_REMAINDER_CANCELED", ts=ts)
            order.last_error = result.reason
            return
        if result.status_hint == "PARTIALLY_FILLED":
            if order.order_type == "FAK":
                self.transition(order, "CANCEL_REQUESTED", "FAK_REMAINDER_CANCELED", ts=ts)
                self.transition(order, "CANCELED", "FAK_REMAINDER_CANCELED", ts=ts)
            # GTC/GTD 部分成交后保持 PARTIALLY_FILLED 等待后续
            return
        # OPEN or STALE_BOOK / NO_CROSS
        if order.status == "SUBMITTING":
            self.transition(order, "OPEN", result.reason or "resting", ts=ts)
        order.last_error = result.reason if result.reason not in (None, "touch_no_fill") else None

    def _submit_live(self, order: Order, market: Market, token: MarketToken,
                     price: Decimal, size: Decimal, fee_rate: Decimal) -> None:
        ts = now_iso(self.clock)
        if not self.settings.allow_live_trading or self.runtime.mode != "LIVE":
            self.transition(order, "REJECTED", "LIVE_LOCKED", ts=ts)
            raise LiveLockedError("LIVE 未解锁")
        if not (self.settings.a09_verified and self.runtime.a09_verified):
            self.transition(order, "REJECTED", "ORDER_IDENTITY_UNVERIFIED", ts=ts)
            raise OrderIdentityUnverifiedError("A-09 未验证，LIVE 禁用")
        if self.clob_factory is None:
            self.transition(order, "REJECTED", "NO_CLOB_CLIENT", ts=ts)
            raise ExchangeError("CLOB 适配器未配置")
        adapter = self.clob_factory(self.settings)
        metadata = "0x" + order.id.replace("-", "")[:32] + "0" * 32  # 16 字节本地订单 UUID 放入 bytes32
        # Protocol V2 市场必须传 positionId 走 Exchange V3 签名，否则服务端按 V3 校验会拒签
        position_id = v2_position_id(market, token)
        if is_v2_market(market) and not position_id:
            self.transition(order, "REJECTED", "V2_POSITION_ID_MISSING", ts=ts)
            order.last_error = "V2 市场缺少 positionIds，无法按 Protocol V2 签名"
            self.runtime.consecutive_failures += 1
            self.audit.log("ORDER_REJECTED_LOCAL", entity_type="order", entity_id=order.id,
                           details={"error": order.last_error})
            return
        # 阶段1：本地签名与参数准备——失败时订单尚未发送，可安全标 REJECTED
        try:
            signed = adapter.create_signed_order(
                token_id=token.token_id, side=order.side, price=price, size=size,
                tick_size=market.tick_size or "0.01", neg_risk=bool(market.neg_risk),
                metadata=metadata,
                expiration=int(parse_iso(order.expiration_utc).timestamp()) if order.expiration_utc else 0,
                position_id=position_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("order signing failed: %s", order.id)
            self.transition(order, "REJECTED", f"SIGN_FAILED:{type(exc).__name__}", ts=ts)
            order.last_error = "SIGN_FAILED"
            self.runtime.consecutive_failures += 1
            self.audit.log("ORDER_REJECTED_LOCAL", entity_type="order", entity_id=order.id,
                           details={"error": order.last_error})
            return
        # 本地预计算订单哈希（A-09：提交前即可确定交易所 orderID，超时后可按此查询）
        try:
            if hasattr(adapter, "compute_order_hash"):
                order.local_order_hash = adapter.compute_order_hash(
                    signed.raw, neg_risk=bool(market.neg_risk),
                    version=getattr(signed, "version", None),
                )
                self.session.flush()
        except Exception:  # noqa: BLE001
            logger.warning("local order hash failed: %s", order.id, exc_info=True)
            self.audit.log("LOCAL_ORDER_HASH_FAILED", entity_type="order", entity_id=order.id,
                           details={"error": "LOCAL_ORDER_HASH_FAILED"})
        # 阶段2：提交交易所——超时/连接中断等结果未知 -> UNKNOWN，禁止重发（05 §3）
        try:
            resp = adapter.post_signed_order(signed, order_type=order.order_type)
        except TimeoutError:
            logger.warning("order submit timed out: %s", order.id)
            self.transition(order, "UNKNOWN", "SUBMIT_TIMEOUT", ts=ts)
            order.last_error = "SUBMIT_TIMEOUT"
            self.runtime.consecutive_failures += 1
            self.audit.log("ORDER_UNKNOWN", entity_type="order", entity_id=order.id,
                           details={"reason": "timeout", "error": order.last_error})
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("order submit failed: %s", order.id)
            self.transition(order, "UNKNOWN", f"SUBMIT_ERROR:{type(exc).__name__}", ts=ts)
            order.last_error = "SUBMIT_ERROR"
            self.runtime.consecutive_failures += 1
            self.audit.log("ORDER_UNKNOWN", entity_type="order", entity_id=order.id,
                           details={"error": order.last_error})
            return
        if isinstance(resp, dict) and resp.get("success") is False:
            self.transition(order, "REJECTED", "exchange_rejected", payload=resp, ts=ts)
            order.last_error = str(resp.get("errorMsg") or resp.get("error") or "rejected")
            self.runtime.consecutive_failures += 1
            return
        order_id = resp.get("orderID") if isinstance(resp, dict) else None
        if order_id:
            order.exchange_order_id = str(order_id)
        if order.local_order_hash and order_id and str(order_id).lower() != str(order.local_order_hash).lower():
            self.audit.log("ORDER_HASH_MISMATCH", entity_type="order", entity_id=order.id,
                           details={"local": order.local_order_hash, "exchange": str(order_id)})
        order.submitted_at = ts
        self.transition(order, "OPEN", "submitted", payload=resp, ts=ts)
        self.audit.log("ORDER_SUBMITTED_LIVE", entity_type="order", entity_id=order.id,
                       details={"exchange_order_id": order_id})

    # ---------------- 撤单 ----------------
    def cancel(self, order_id: str, actor: str = "ui") -> Order:
        order = self.get(order_id)
        if order is None:
            raise NotFound(f"order 不存在: {order_id}")
        if order.status in TERMINAL_STATUSES:
            raise Conflict(f"订单已终态 {order.status}，不可撤单")
        if order.source == "WEB_EXTERNAL":
            raise Conflict("WEB_EXTERNAL 外部订单不可由程序自动撤改")
        ts = now_iso(self.clock)
        if order.simulated == 1:
            self.transition(order, "CANCEL_REQUESTED", "user_cancel", ts=ts)
            self.transition(order, "CANCELED", "user_cancel", ts=ts)
            self.audit.log("ORDER_CANCELED", actor=actor, entity_type="order", entity_id=order.id)
            return order
        # LIVE 路径
        self.transition(order, "CANCEL_REQUESTED", "user_cancel", ts=ts)
        if self.clob_factory is None or not order.exchange_order_id:
            order.last_error = "CLOB 不可用或缺少 exchange_order_id"
            return order
        adapter = self.clob_factory(self.settings)
        try:
            adapter.request_cancel(order.exchange_order_id)
            self.transition(order, "CANCELED", "canceled", ts=ts)
            self.audit.log("ORDER_CANCELED", actor=actor, entity_type="order", entity_id=order.id)
        except Exception as exc:  # noqa: BLE001
            # 撤单与成交竞态：查询交易所订单状态，若已成交则标 FILLED（由对账补齐成交）
            try:
                info = adapter.get_order(order.exchange_order_id)
            except Exception:  # noqa: BLE001
                logger.warning("order cancel failed: %s", order.id, exc_info=True)
                order.last_error = "CANCEL_FAILED"
                self.transition(order, "UNKNOWN", "CANCEL_FAILED_UNKNOWN", ts=ts)
                return order
            status = str(info.get("status", "")).lower() if isinstance(info, dict) else ""
            if status in ("matched", "filled"):
                self.transition(order, "FILLED", "filled_before_cancel", payload=info, ts=ts)
            else:
                order.last_error = "CANCEL_FAILED"
        return order

    def cancel_all(self, book_id: str | None = None, actor: str = "ui") -> list[Order]:
        stmt = select(Order).where(Order.status.in_(NON_TERMINAL_ORDER_STATUSES),
                                   Order.source == "APP")
        if book_id:
            stmt = stmt.where(Order.book_id == book_id)
        out = []
        for o in self.session.scalars(stmt).all():
            out.append(self.cancel(o.id, actor=actor))
        return out

    # ---------------- 挂单检查（模拟盘被动成交 / GTD 过期） ----------------
    def process_resting(self, book_id: str | None = None) -> dict[str, int]:
        now = self.clock.now()
        ts = now_iso(self.clock)
        max_age = self.config.get_int("paper_book_max_age_sec")
        fraction = self.config.get_decimal("paper_passive_fill_fraction")
        queue_model = self.config.get_str("paper_queue_model")
        stmt = select(Order).where(
            Order.simulated == 1, Order.status.in_(("OPEN", "PARTIALLY_FILLED")),
            Order.source == "APP",
        )
        if book_id:
            stmt = stmt.where(Order.book_id == book_id)
        filled_n = 0
        expired_n = 0
        for o in self.session.scalars(stmt).all():
            # GTD 过期
            if o.order_type == "GTD" and o.expiration_utc:
                exp = parse_iso(o.expiration_utc)
                if exp is not None and exp <= now:
                    self.transition(o, "EXPIRED", "GTD_EXPIRED", ts=ts)
                    expired_n += 1
                    continue
            if not self.config.get_bool("paper_resting_auto_fill"):
                continue
            snap = self.session.scalar(
                select(OrderbookSnapshot).where(
                    OrderbookSnapshot.token_id == o.token_id,
                    OrderbookSnapshot.ts > o.updated_at,
                ).order_by(OrderbookSnapshot.ts.asc()).limit(1)
            )
            if snap is None:
                continue
            raw = {"timestamp": int(parse_iso(snap.ts).timestamp() * 1000),
                   "bids": json.loads(snap.bids_json), "asks": json.loads(snap.asks_json)}
            book = PolymarketPublicClient.parse_book(o.token_id, raw)
            market = self.markets.get(o.market_id)
            rate = self.markets.fee_rate(market) if market else ZERO
            remaining = D(o.size) - D(o.filled_size)
            res = match_passive(
                side=o.side, limit_price=D(o.price), remaining=remaining, book=book,
                fee_rate=rate, fraction=fraction, queue_model=queue_model, now=now,
                max_age_sec=max_age, order_ts_ms=int(parse_iso(o.updated_at).timestamp() * 1000),
            )
            if res.fills:
                self._apply_match(o, market, res.fills, ts)
                filled_n += 1
            else:
                # 记录已评估到的最新快照时间，避免下次重复评估同一旧快照
                o.updated_at = snap.ts
        self.session.flush()
        return {"filled_orders": filled_n, "expired_orders": expired_n}
