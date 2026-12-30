"""下单前风控 RK-01 ~ RK-12（05 §5）。所有阈值来自 ConfigService。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.polymarket_public import OrderBookDTO
from app.clock import Clock, SystemClock, now_iso, parse_iso
from app.config import Settings
from app.models import Market, MarketToken, Order, Position, RealizedTrade, TradingBook
from app.money import D, ZERO, q8
from app.runtime import RuntimeState
from app.services.audit import AuditService
from app.services.cash_ledger import NON_TERMINAL_ORDER_STATUSES
from app.services.config_service import ConfigService
from app.services.fees import fee_est

VALID_TYPES = ("GTC", "GTD", "FOK", "FAK")


@dataclass
class Violation:
    rule: str
    code: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class RiskResult:
    violations: list[Violation] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.violations

    def to_dicts(self) -> list[dict[str, Any]]:
        return [{"rule": v.rule, "code": v.code, "message": v.message, "details": v.details}
                for v in self.violations]


class RiskService:
    def __init__(self, session: Session, config: ConfigService, runtime: RuntimeState,
                 settings: Settings, clock: Clock | None = None) -> None:
        self.session = session
        self.config = config
        self.runtime = runtime
        self.settings = settings
        self.clock = clock or SystemClock()
        self.audit = AuditService(session, self.clock)

    def evaluate(self, *, mode: str, book_id: str, side: str, order_type: str,
                 price: Decimal, size: Decimal, market: Market, token: MarketToken,
                 book: OrderBookDTO | None, available_cash: Decimal | None = None,
                 sellable_qty: Decimal | None = None, equity: Decimal | None = None,
                 confirm: bool = False, reconfirm_deviation: bool = False,
                 live_unlocked: bool | None = None, live_scope: str | None = None) -> RiskResult:
        v: list[Violation] = []
        price = D(price)
        size = D(size)
        cfg = self.config
        now = self.clock.now()

        # RK-01 模式与授权（LIVE）
        if mode == "LIVE":
            unlocked = (self.runtime.mode == "LIVE") if live_unlocked is None else live_unlocked
            if not self.settings.allow_live_trading:
                v.append(Violation("RK-01", "LIVE_LOCKED", "ALLOW_LIVE_TRADING 未开启"))
            if not unlocked:
                v.append(Violation("RK-01", "LIVE_LOCKED", "LIVE 未解锁"))
            if not self.runtime.a09_verified or not self.settings.a09_verified:
                v.append(Violation("RK-01", "ORDER_IDENTITY_UNVERIFIED", "A-09 订单唯一识别未验证，LIVE 禁用"))
            if not confirm:
                v.append(Violation("RK-01", "INVALID_ORDER", "LIVE 订单需要 confirm=true"))
            if mode == "LIVE" and self.runtime.live_book_id and book_id != self.runtime.live_book_id:
                v.append(Violation("RK-01", "LIVE_LOCKED", "book 与当前 LIVE 账本不一致"))

        # RK-02 系统状态
        if self.runtime.kill_switch_engaged:
            v.append(Violation("RK-02", "RISK_REJECTED", "总开关已冻结"))
        if mode == "LIVE":
            max_age = cfg.get_int("reconcile_max_age_sec")
            if self.runtime.recon_status != "OK" or not self.runtime.recon_is_fresh(max_age):
                v.append(Violation("RK-02", "RECON_MISMATCH", "对账状态非 OK 或已过期"))
        if self.runtime.consecutive_failures >= cfg.get_int("consecutive_failure_limit"):
            v.append(Violation("RK-11", "RISK_REJECTED", "连续失败次数达到冻结阈值"))
        # UNKNOWN 订单冻结同 token 同方向 LIVE 新单（05 §3.10）
        if mode == "LIVE":
            unknown = self.session.scalar(
                select(Order).where(
                    Order.token_id == token.token_id, Order.side == side,
                    Order.status == "UNKNOWN", Order.simulated == 0,
                ).limit(1)
            )
            if unknown is not None:
                v.append(Violation("RK-02", "RISK_REJECTED", "存在 UNKNOWN 订单，冻结同 token 同方向新单"))

        # RK-03 市场状态
        if market.status != "OPEN":
            v.append(Violation("RK-03", "INVALID_ORDER", f"市场状态 {market.status} 不可交易"))
        if token.market_id != market.id:
            v.append(Violation("RK-03", "INVALID_ORDER", "token 与市场不匹配"))
        if market.end_date_utc:
            try:
                end = parse_iso(market.end_date_utc)
                if end is not None and end <= now:
                    v.append(Violation("RK-03", "INVALID_ORDER", "市场已过期"))
            except Exception:  # noqa: BLE001
                pass

        # RK-04 订单参数与最小量可负担
        if order_type not in VALID_TYPES:
            v.append(Violation("RK-04", "INVALID_ORDER", f"非法订单类型 {order_type}"))
        if not (price > 0 and price < 1):
            v.append(Violation("RK-04", "INVALID_ORDER", "价格必须在 (0,1)"))
        tick = D(market.tick_size) if market.tick_size else None
        if tick and tick > 0:
            rem = (price / tick) % 1
            if rem != 0:
                v.append(Violation("RK-04", "INVALID_ORDER", f"价格未对齐 tick_size={tick}"))
        min_size = D(market.min_order_size) if market.min_order_size else ZERO
        if size < min_size or size <= 0:
            v.append(Violation("RK-04", "INVALID_ORDER", f"股数 {size} 小于最小下单量 {min_size}"))
        if (size * Decimal("100")) % 1 != 0:
            # SDK V2 尺寸精度为 2 位小数
            v.append(Violation("RK-04", "INVALID_ORDER", "股数最多 2 位小数"))
        rate = self.session.get(Market, market.id).fee_rate if market.fee_rate is not None else None
        fee_rate = D(rate) if rate is not None else D("0")
        if side == "BUY":
            avail = D(available_cash) if available_cash is not None else ZERO
            if min_size > 0 and 0 < price < 1:
                min_cost = q8(min_size * price + fee_est(min_size, fee_rate, price))
                if avail < min_cost:
                    v.append(Violation(
                        "RK-04", "INSUFFICIENT_FUNDS_FOR_MIN_SIZE",
                        f"可用资金 {avail} 不足以满足最小下单量（需至少 {min_cost}）",
                        {"available_cash": str(avail), "min_order_cost": str(min_cost),
                         "min_order_size": str(min_size)},
                    ))

        # RK-05 资金/持仓
        notional = q8(price * size)
        fee = fee_est(size, fee_rate, price) if 0 < price < 1 else ZERO
        if side == "BUY":
            avail = D(available_cash) if available_cash is not None else ZERO
            if avail < notional + fee:
                v.append(Violation("RK-05", "INSUFFICIENT_BALANCE", "可用资金不足（已计挂单冻结）",
                                   {"available_cash": str(avail), "required": str(q8(notional + fee))}))
        else:
            sellable = D(sellable_qty) if sellable_qty is not None else ZERO
            if sellable < size:
                v.append(Violation("RK-05", "INSUFFICIENT_SHARES", "可卖股数不足（已扣挂单冻结）",
                                   {"sellable_qty": str(sellable), "required": str(size)}))

        # 敞口计算辅助
        positions = list(self.session.scalars(select(Position).where(Position.book_id == book_id)).all())
        open_buys = list(self.session.scalars(
            select(Order).where(
                Order.book_id == book_id, Order.side == "BUY",
                Order.status.in_(NON_TERMINAL_ORDER_STATUSES),
            )
        ).all())

        def pos_value(p: Position) -> Decimal:
            q = D(p.qty)
            mark = D(p.market_price) if p.market_price is not None else (
                D(p.avg_cost) if p.avg_cost is not None else ZERO)
            return q * mark

        def open_notional(o: Order) -> Decimal:
            rem = max(D(o.size) - D(o.filled_size), ZERO)
            return rem * D(o.price)

        total_exposure = sum((pos_value(p) for p in positions), ZERO) + sum(
            (open_notional(o) for o in open_buys), ZERO)
        after_total = total_exposure + notional if side == "BUY" else total_exposure

        # RK-06 单笔上限
        max_single = cfg.get_decimal("max_single_order_usd")
        if notional > max_single:
            v.append(Violation("RK-06", "RISK_REJECTED", f"单笔名义金额 {notional} 超过上限 {max_single}",
                               {"notional": str(notional), "limit": str(max_single)}))
        # RK-07 总敞口
        max_total_usd_raw = cfg.get_raw("max_total_exposure_usd")
        if max_total_usd_raw is not None:
            limit_total = D(str(max_total_usd_raw))
        else:
            eq = D(equity) if equity is not None else ZERO
            limit_total = q8(eq * cfg.get_decimal("max_total_exposure_pct"))
        if after_total > limit_total:
            v.append(Violation("RK-07", "RISK_REJECTED", f"总敞口 {after_total} 超过上限 {limit_total}",
                               {"after": str(after_total), "limit": str(limit_total)}))
        # RK-08 单市场
        market_exp = sum((pos_value(p) for p in positions if p.market_id == market.id), ZERO) + sum(
            (open_notional(o) for o in open_buys if o.market_id == market.id), ZERO)
        after_market = market_exp + notional if side == "BUY" else market_exp
        max_market = cfg.get_decimal("max_market_exposure_usd")
        if after_market > max_market:
            v.append(Violation("RK-08", "RISK_REJECTED", f"单市场敞口 {after_market} 超过上限 {max_market}",
                               {"after": str(after_market), "limit": str(max_market)}))
        # RK-09 相关性簇（event_id 优先，其次 category，再次 market_id）
        cluster_key = self._cluster_key(market)
        cluster_exp = ZERO
        for p in positions:
            m = self.session.get(Market, p.market_id)
            if m is not None and self._cluster_key(m) == cluster_key:
                cluster_exp += pos_value(p)
        for o in open_buys:
            m = self.session.get(Market, o.market_id)
            if m is not None and self._cluster_key(m) == cluster_key:
                cluster_exp += open_notional(o)
        after_cluster = cluster_exp + notional if side == "BUY" else cluster_exp
        max_cluster = cfg.get_decimal("max_cluster_exposure_usd")
        if after_cluster > max_cluster:
            v.append(Violation("RK-09", "RISK_REJECTED",
                               f"相关性簇[{cluster_key}]敞口 {after_cluster} 超过上限 {max_cluster}",
                               {"cluster": cluster_key, "after": str(after_cluster), "limit": str(max_cluster)}))
        # RK-10 日亏损
        if side == "BUY":
            day_start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
            all_rows = self.session.execute(
                select(RealizedTrade.realized_pnl, RealizedTrade.closed_at)
                .where(RealizedTrade.book_id == book_id)
            ).all()
            daily_loss = ZERO
            for pnl_s, closed_at in all_rows:
                ca = parse_iso(closed_at)
                if ca is not None and ca >= day_start:
                    pnl = D(pnl_s)
                    if pnl < 0:
                        daily_loss += -pnl
            max_daily = cfg.get_decimal("max_daily_loss_usd")
            if daily_loss >= max_daily:
                v.append(Violation("RK-10", "RISK_REJECTED",
                                   f"当日已实现亏损 {daily_loss} 达到上限 {max_daily}",
                                   {"daily_loss": str(daily_loss), "limit": str(max_daily)}))
        # RK-12 价格防呆
        mid: Decimal | None = None
        if book is not None and book.best_bid is not None and book.best_ask is not None:
            mid = (book.best_bid + book.best_ask) / 2
        if mid is not None and mid > 0 and not reconfirm_deviation:
            band = cfg.get_decimal("price_sanity_band_pct")
            deviation = abs(price - mid) / mid
            if deviation > band:
                v.append(Violation("RK-12", "RISK_REJECTED",
                                   f"限价 {price} 偏离 mid {mid} 超过 {band}",
                                   {"price": str(price), "mid": str(mid), "deviation": str(q8(deviation))}))

        result = RiskResult(violations=v)
        return result

    @staticmethod
    def _cluster_key(market: Market) -> str:
        if market.event_id:
            return f"event:{market.event_id}"
        if market.category:
            return f"category:{market.category}"
        return f"market:{market.id}"

    def log_rejection(self, result: RiskResult, actor: str, market_id: str | None = None) -> None:
        rules = [x.rule for x in result.violations]
        self.audit.log("RISK_REJECTED", actor=actor, entity_type="market", entity_id=market_id,
                       details={"rules": rules, "violations": result.to_dicts()})
        self.audit.risk_event("RISK_REJECTED", "WARN", f"风控拒绝: {','.join(rules)}",
                              market_id=market_id, details={"violations": result.to_dicts()})
