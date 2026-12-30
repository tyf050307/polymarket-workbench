"""本地止盈止损条件单（Phase 5 / AUT-01、AUT-02、AUT-07、05 §6）。

- 默认只提醒（auto_execute_enabled=false）；开启自动执行需配置并写审计日志。
- 止损两种独立触发器：价格回撤 % 与概率下降百分点，stop_loss_logic=OR(默认)/AND。
- 触发使用最新盘口 best_bid；盘口过期不触发。
- 自动执行：提交带滑点上限的可成交限价卖单（FAK）；未成交冷却后重试，
  达到 conditional_max_attempts 标 FAILED 并发 CRITICAL 告警；已有未成交卖单不重复卖。
- 保护性挂单默认关闭；启用后与本地条件单互斥（防双卖）。
- 程序离线期间不会触发；重启后从数据库恢复 ACTIVE 条件单。
"""
from __future__ import annotations

import json
from decimal import ROUND_FLOOR, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.polymarket_public import OrderBookDTO
from app.clock import Clock, SystemClock, now_iso, parse_iso
from app.config import Settings
from app.errors import Conflict, InvalidOrder, NotFound
from app.models import ConditionalOrder, Market, MarketToken, Order, Position, TradingBook
from app.money import D, ZERO, money_str, q8
from app.runtime import RuntimeState
from app.services.audit import AuditService
from app.services.cash_ledger import NON_TERMINAL_ORDER_STATUSES
from app.services.config_service import ConfigService
from app.services.positions import PositionService

VALID_TYPES = ("TAKE_PROFIT", "STOP_LOSS")
ACTIVE_STATUSES = ("ACTIVE", "TRIGGERED")
TERMINAL_STATUSES = ("COMPLETED", "CANCELED", "EXPIRED", "FAILED")


def has_active_conditional_orders(session: Session) -> bool:
    """是否存在需要处理的活跃条件单（ACTIVE/TRIGGERED）。"""
    return session.scalar(
        select(ConditionalOrder.id).where(
            ConditionalOrder.status.in_(ACTIVE_STATUSES)
        ).limit(1)
    ) is not None


def run_conditional_cycle(session: Session, config: ConfigService, clock: Clock,
                          service: "ConditionalOrderService") -> list[dict[str, Any]] | None:
    """条件单调度周期：没有活跃条件单时不写 job_runs，直接返回 None。

    `HeartbeatService.record_job` 会先插入 RUNNING 行再执行被包裹的函数，所以
    「无事可做」的判断必须在调用它之前完成。检查周期默认 5 秒，空跑仍记录会每天
    产生约 1.7 万行无用日志。
    """
    if not has_active_conditional_orders(session):
        return None
    from app.services.reports import HeartbeatService

    return HeartbeatService(session, config, clock).record_job(
        "conditional_check", service.process
    )


def evaluate_stop_loss(config: ConfigService, entry_price: Decimal, current_price: Decimal) -> dict[str, Any]:
    dd = config.get_decimal("stop_loss_price_drawdown_pct")
    pp = config.get_decimal("stop_loss_probability_points")
    logic = config.get_str("stop_loss_logic").upper()
    price_cond = current_price <= entry_price * (Decimal("1") - dd)
    prob_cond = (entry_price - current_price) >= pp
    triggered = (price_cond and prob_cond) if logic == "AND" else (price_cond or prob_cond)
    return {"triggered": triggered, "price_condition": price_cond,
            "probability_condition": prob_cond, "logic": logic,
            "entry_price": str(entry_price), "current_price": str(current_price)}


class ConditionalOrderService:
    def __init__(self, session: Session, settings: Settings, runtime: RuntimeState,
                 config: ConfigService, markets: Any = None, clock: Clock | None = None,
                 order_service: Any = None,
                 book_provider: Any = None) -> None:
        self.session = session
        self.settings = settings
        self.runtime = runtime
        self.config = config
        self.markets = markets
        self.clock = clock or SystemClock()
        self.order_service = order_service
        self.book_provider = book_provider
        self.audit = AuditService(session, self.clock)
        self.positions = PositionService(session, self.clock)

    # ---------- 查询 ----------
    def get(self, co_id: str) -> ConditionalOrder | None:
        return self.session.get(ConditionalOrder, co_id)

    def list(self, *, book_id: str | None = None, status: str | None = None) -> list[ConditionalOrder]:
        stmt = select(ConditionalOrder).order_by(ConditionalOrder.created_at.desc())
        if book_id:
            stmt = stmt.where(ConditionalOrder.book_id == book_id)
        if status:
            stmt = stmt.where(ConditionalOrder.status == status)
        return list(self.session.scalars(stmt).all())

    @staticmethod
    def to_dict(co: ConditionalOrder) -> dict[str, Any]:
        return {
            "id": co.id, "book_id": co.book_id, "market_id": co.market_id,
            "token_id": co.token_id, "type": co.type, "trigger_price": co.trigger_price,
            "size": co.size, "slippage_cap": co.slippage_cap, "status": co.status,
            "triggered_at": co.triggered_at, "linked_order_id": co.linked_order_id,
            "attempts": co.attempts, "created_at": co.created_at, "updated_at": co.updated_at,
        }

    # ---------- 创建 / 取消 ----------
    def create(self, *, book_id: str, market_id: str, token_id: str, type: str,
               size: Any, trigger_price: Any = None, slippage_cap: Any = None,
               actor: str = "ui") -> ConditionalOrder:
        if type not in VALID_TYPES:
            raise InvalidOrder("条件单类型必须为 TAKE_PROFIT 或 STOP_LOSS")
        market = self.session.get(Market, market_id)
        token = self.session.get(MarketToken, token_id)
        if market is None or token is None or token.market_id != market.id:
            raise InvalidOrder("市场或 token 无效")
        book_row = self.session.get(TradingBook, book_id)
        if book_row is None:
            raise NotFound(f"book 不存在: {book_id}")
        size_d = D(str(size))
        if size_d <= 0:
            raise InvalidOrder("条件单股数必须大于 0")
        pos = self.session.get(Position, (book_id, token_id))
        if pos is None or D(pos.qty) <= 0:
            raise InvalidOrder("没有该 token 持仓，无法创建条件单")
        sellable = self.positions.sellable_qty(book_id, token_id)
        if size_d > sellable:
            raise InvalidOrder(f"条件单股数 {size_d} 超过可卖数量 {sellable}")
        entry_price = D(pos.avg_cost) if pos.avg_cost else None
        if type == "TAKE_PROFIT":
            if trigger_price is None:
                raise InvalidOrder("止盈条件单必须提供 trigger_price")
            tp = D(str(trigger_price))
            if not (Decimal("0") < tp < Decimal("1")):
                raise InvalidOrder("trigger_price 必须在 (0,1)")
            trigger_d = tp
        else:
            if trigger_price is not None and str(trigger_price) != "":
                tp = D(str(trigger_price))
                if not (Decimal("0") < tp < Decimal("1")):
                    raise InvalidOrder("trigger_price 必须在 (0,1)")
                trigger_d = tp
            else:
                if entry_price is None:
                    raise InvalidOrder("缺少持仓成本价，无法计算止损参考位")
                dd = self.config.get_decimal("stop_loss_price_drawdown_pct")
                trigger_d = q8(entry_price * (Decimal("1") - dd))
        # 保护性挂单与本地条件单互斥（防双卖）
        if self.config.get_bool("protective_order_enabled"):
            open_sell = self.session.scalar(select(Order).where(
                Order.book_id == book_id, Order.token_id == token_id, Order.side == "SELL",
                Order.status.in_(NON_TERMINAL_ORDER_STATUSES),
            ))
            if open_sell is not None:
                raise Conflict("保护性挂单已启用且存在未成交卖单，禁止同时启用本地条件单（防双卖）")
        cap = D(str(slippage_cap)) if slippage_cap is not None else self.config.get_decimal("slippage_cap")
        if cap < 0:
            raise InvalidOrder("slippage_cap 不能为负")
        ts = now_iso(self.clock)
        co = ConditionalOrder(
            book_id=book_id, market_id=market_id, token_id=token_id, type=type,
            trigger_price=money_str(trigger_d), size=money_str(size_d),
            slippage_cap=money_str(cap), status="ACTIVE", attempts=0,
            created_at=ts, updated_at=ts,
        )
        self.session.add(co)
        self.session.flush()
        self.audit.log("CONDITIONAL_ORDER_CREATED", actor=actor, entity_type="conditional_order",
                       entity_id=co.id,
                       details={"type": type, "trigger_price": co.trigger_price,
                                "size": co.size, "auto_execute_enabled":
                                self.config.get_bool("auto_execute_enabled")})
        return co

    def cancel(self, co_id: str, actor: str = "ui") -> ConditionalOrder:
        co = self.get(co_id)
        if co is None:
            raise NotFound(f"条件单不存在: {co_id}")
        if co.status in TERMINAL_STATUSES:
            raise Conflict(f"条件单已终态 {co.status}")
        co.status = "CANCELED"
        co.updated_at = now_iso(self.clock)
        self.audit.log("CONDITIONAL_ORDER_CANCELED", actor=actor, entity_type="conditional_order",
                       entity_id=co.id)
        self.session.flush()
        return co

    def submit_protective_order(self, *, book_id: str, market_id: str, token_id: str,
                                price: Any, size: Any, actor: str = "ui") -> Any:
        """保护性挂单（交易所 GTC 限价卖单，离线备份）。默认关闭；与本地条件单互斥。"""
        if not self.config.get_bool("protective_order_enabled"):
            raise Conflict("保护性挂单默认关闭（protective_order_enabled=false）")
        if self.order_service is None:
            raise InvalidOrder("下单服务未配置")
        existing_co = self.session.scalar(select(ConditionalOrder).where(
            ConditionalOrder.book_id == book_id, ConditionalOrder.token_id == token_id,
            ConditionalOrder.status.in_(ACTIVE_STATUSES),
        ))
        if existing_co is not None:
            raise Conflict("存在启用的本地条件单，禁止同时创建保护性挂单（防双卖）")
        order = self.order_service.submit(
            book_id=book_id, market_id=market_id, token_id=token_id, side="SELL",
            price=price, size=size, order_type="GTC", confirm=True,
            reconfirm_deviation=True, actor=actor,
        )
        self.audit.log("PROTECTIVE_ORDER_SUBMITTED", actor=actor, entity_type="order",
                       entity_id=order.id, details={"token_id": token_id, "price": str(price)})
        return order

    # ---------- 触发与执行 ----------
    def _alert(self, alert_type: str, level: str, title: str, body: str, key: str) -> None:
        self.audit.alert(alert_type, level, title, body, dedupe_key=key)

    def _book_for(self, token_id: str) -> OrderBookDTO | None:
        if self.book_provider is not None:
            try:
                return self.book_provider(token_id)
            except Exception:  # noqa: BLE001
                return None
        if self.markets is not None:
            try:
                return self.markets.book(token_id)
            except Exception:  # noqa: BLE001
                return None
        return None

    def _book_fresh(self, book: OrderBookDTO, now) -> bool:
        max_age = self.config.get_int("book_staleness_sec")
        age_ms = int(now.timestamp() * 1000) - book.ts_ms
        return 0 <= age_ms <= max_age * 1000

    def evaluate_stop_loss(self, entry_price: Decimal, current_price: Decimal) -> dict[str, Any]:
        return evaluate_stop_loss(self.config, entry_price, current_price)

    def _is_triggered(self, co: ConditionalOrder, book: OrderBookDTO,
                      pos: Position) -> dict[str, Any]:
        if book.best_bid is None:
            return {"triggered": False, "reason": "no_bid"}
        cur = D(book.best_bid)
        if co.type == "TAKE_PROFIT":
            trig = cur >= D(co.trigger_price)
            return {"triggered": trig, "best_bid": str(cur),
                    "trigger_price": co.trigger_price}
        entry = D(pos.avg_cost) if pos.avg_cost else None
        if entry is None:
            return {"triggered": False, "reason": "no_entry_price"}
        res = self.evaluate_stop_loss(entry, cur)
        res["best_bid"] = str(cur)
        return res

    def _align_sell_limit(self, market: Market, best_bid: Decimal, cap: Decimal) -> Decimal:
        raw_limit = best_bid - cap
        tick = D(market.tick_size) if market.tick_size else Decimal("0.01")
        if tick <= 0:
            tick = Decimal("0.01")
        aligned = (raw_limit / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
        if aligned < tick:
            aligned = tick
        if aligned >= Decimal("1"):
            aligned = Decimal("1") - tick
        return q8(aligned)

    def _execute(self, co: ConditionalOrder, book: OrderBookDTO, pos: Position) -> dict[str, Any]:
        ts = now_iso(self.clock)
        # 已有未成交卖单 → 不重复卖（防止与手工/保护性卖单双卖）
        open_sell = self.session.scalar(select(Order).where(
            Order.book_id == co.book_id, Order.token_id == co.token_id, Order.side == "SELL",
            Order.status.in_(NON_TERMINAL_ORDER_STATUSES),
        ))
        if open_sell is not None:
            self._alert("CONDITIONAL_SKIPPED", "WARN", "条件单触发但已有未成交卖单",
                        f"条件单 {co.id} 触发，但已有未成交卖单 {open_sell.id}，避免重复卖出，本轮未下单",
                        key=f"conditional-existing-sell:{co.id}:{open_sell.id}")
            self.audit.log("CONDITIONAL_SKIPPED_EXISTING_SELL", entity_type="conditional_order",
                           entity_id=co.id, details={"existing_order_id": open_sell.id})
            return {"result": "skipped_existing_sell"}
        sellable = self.positions.sellable_qty(co.book_id, co.token_id)
        size = min(D(co.size), sellable)
        if size <= 0:
            co.status = "FAILED"
            co.updated_at = ts
            self._alert("CONDITIONAL_FAILED", "CRITICAL", "条件单执行失败：可卖数量为 0",
                        f"条件单 {co.id} 触发时无可用持仓", key=f"conditional-failed:{co.id}")
            return {"result": "failed_no_shares"}
        market = self.session.get(Market, co.market_id)
        best_bid = D(book.best_bid) if book.best_bid is not None else ZERO
        if best_bid <= 0:
            return {"result": "no_bid"}
        limit = self._align_sell_limit(market, best_bid, D(co.slippage_cap))
        co.attempts += 1
        co.updated_at = ts
        order = None
        err = None
        if self.order_service is None:
            err = "order_service not configured"
        else:
            try:
                order = self.order_service.submit(
                    book_id=co.book_id, market_id=co.market_id, token_id=co.token_id,
                    side="SELL", price=money_str(limit), size=money_str(size),
                    order_type="FAK", confirm=True, reconfirm_deviation=True, actor="conditional",
                )
                co.linked_order_id = order.id
            except Exception as exc:  # noqa: BLE001
                err = f"{type(exc).__name__}: {exc}"
        self.session.flush()
        if order is not None and D(order.filled_size) >= D(order.size):
            co.status = "COMPLETED"
            self._alert("CONDITIONAL_COMPLETED", "INFO", "条件单已执行",
                        f"条件单 {co.id}（{co.type}）已卖出 {order.filled_size} 股",
                        key=f"conditional-completed:{co.id}")
            self.audit.log("CONDITIONAL_EXECUTED", entity_type="conditional_order",
                           entity_id=co.id, details={"order_id": order.id, "attempts": co.attempts})
            return {"result": "completed", "order_id": order.id}
        max_attempts = self.config.get_int("conditional_max_attempts")
        if co.attempts >= max_attempts:
            co.status = "FAILED"
            self._alert("CONDITIONAL_FAILED", "CRITICAL", "条件单执行失败",
                        f"条件单 {co.id}（{co.type}）重试 {co.attempts} 次仍未成交，已标记 FAILED。"
                        f"最后错误：{err or (order.last_error if order else '未成交')}",
                        key=f"conditional-failed:{co.id}")
            self.audit.log("CONDITIONAL_FAILED", entity_type="conditional_order", entity_id=co.id,
                           details={"attempts": co.attempts, "error": err})
            return {"result": "failed", "attempts": co.attempts, "error": err}
        co.status = "TRIGGERED"
        co.triggered_at = ts
        self.audit.log("CONDITIONAL_RETRY_SCHEDULED", entity_type="conditional_order",
                       entity_id=co.id, details={"attempts": co.attempts, "error": err,
                                                 "order_id": order.id if order else None})
        return {"result": "retry_pending", "attempts": co.attempts, "order_id": order.id if order else None}

    def process(self) -> list[dict[str, Any]]:
        now = self.clock.now()
        ts = now_iso(self.clock)
        auto = self.config.get_bool("auto_execute_enabled")
        cooldown = self.config.get_int("conditional_retry_cooldown_sec")
        out: list[dict[str, Any]] = []
        rows = list(self.session.scalars(
            select(ConditionalOrder).where(ConditionalOrder.status.in_(ACTIVE_STATUSES))
        ).all())
        for co in rows:
            pos = self.session.get(Position, (co.book_id, co.token_id))
            if pos is None or D(pos.qty) <= 0:
                co.status = "EXPIRED"
                co.updated_at = ts
                self.audit.log("CONDITIONAL_EXPIRED_NO_POSITION", entity_type="conditional_order",
                               entity_id=co.id)
                out.append({"id": co.id, "result": "expired_no_position"})
                continue
            book = self._book_for(co.token_id)
            if book is None or not self._book_fresh(book, now):
                out.append({"id": co.id, "result": "stale_or_no_book"})
                continue
            if co.status == "TRIGGERED":
                if not auto:
                    out.append({"id": co.id, "result": "triggered_alert_only"})
                    continue
                trig_dt = parse_iso(co.triggered_at) if co.triggered_at else None
                if trig_dt is not None and (now - trig_dt).total_seconds() < cooldown:
                    out.append({"id": co.id, "result": "cooldown"})
                    continue
                res = self._execute(co, book, pos)
                out.append({"id": co.id, **res})
                continue
            evaluation = self._is_triggered(co, book, pos)
            if not evaluation.get("triggered"):
                out.append({"id": co.id, "result": "not_triggered", "evaluation": evaluation})
                continue
            co.status = "TRIGGERED"
            co.triggered_at = ts
            co.updated_at = ts
            self.audit.log("CONDITIONAL_TRIGGERED", entity_type="conditional_order",
                           entity_id=co.id, details={"evaluation": evaluation, "auto": auto})
            if not auto:
                self._alert("CONDITIONAL_TRIGGERED", "WARN", "条件单触发（仅提醒）",
                            f"条件单 {co.id}（{co.type}）已触发，auto_execute_enabled=false，未自动下单；"
                            f"请在界面手动处理。",
                            key=f"conditional-trigger:{co.id}")
                out.append({"id": co.id, "result": "triggered_alert_only", "evaluation": evaluation})
                continue
            res = self._execute(co, book, pos)
            out.append({"id": co.id, **res, "evaluation": evaluation})
        self.session.flush()
        return out

    def process_when_active(self) -> list[dict[str, Any]] | None:
        """没有活跃条件单时直接返回 None，供调度任务跳过 job_runs 记录。

        条件单检查默认每 5 秒一次；无单可查时仍写 job_runs 会每天产生约 1.7 万行
        无用日志。返回 None 表示本轮无事可做。
        """
        if not has_active_conditional_orders(self.session):
            return None
        return self.process()
