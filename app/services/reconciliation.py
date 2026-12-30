"""对账服务（05 §4）。交易所状态为准；不一致 → MISMATCH 并冻结新 LIVE 订单。"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock, iso, now_iso, parse_iso
from app.config import Settings
from app.errors import ExchangeError
from app.models import (
    Market, MarketToken, Order, OrderEvent, Position, Trade, TradingBook,
)
from app.money import D, ZERO, money_str, q8, to_dec_str
from app.runtime import RuntimeState
from app.services.audit import AuditService
from app.services.cash_ledger import NON_TERMINAL_ORDER_STATUSES, CashLedgerService
from app.services.config_service import ConfigService
from app.services.fees import category_rate, fee_est
from app.services.positions import PositionService

TERMINAL = ("FILLED", "CANCELED", "REJECTED", "EXPIRED")

_REJECT_HTTP_STATUS_RE = re.compile(r"status_code=(\d{3})")

logger = logging.getLogger(__name__)

def exchange_rejected_error(last_error: str | None) -> bool:
    """订单提交时是否被交易所明确 HTTP 4xx 拒绝（订单未进入撮合/挂单）。

    旧版 _submit_live 把这类拒单也标成 UNKNOWN，导致对账一直报 CONFIRM_MISSING_ORDER；
    对账时若 last_error 记录了明确 4xx（不含 408 超时/429 限流）即可安全改判 REJECTED。
    """
    if not last_error:
        return False
    m = _REJECT_HTTP_STATUS_RE.search(str(last_error))
    if not m:
        return False
    code = int(m.group(1))
    return 400 <= code < 500 and code not in (408, 429)


@dataclass
class ExchangeOpenOrder:
    exchange_order_id: str
    token_id: str
    side: str
    price: Decimal
    size: Decimal
    filled_size: Decimal = ZERO
    status: str = "OPEN"
    created_at: str | None = None


@dataclass
class ExchangeFill:
    trade_id: str
    token_id: str
    side: str
    price: Decimal
    size: Decimal
    fee: Decimal = ZERO
    fee_asset: str = "USDC"
    role: str = "TAKER"
    traded_at: str = ""
    exchange_order_id: str | None = None


@dataclass
class ExchangePosition:
    token_id: str
    qty: Decimal
    market_id: str | None = None
    outcome: str | None = None
    # 交易所当前参考价（Data API current_price）；缺失或越界时为 None，不用于刷新本地标记价
    current_price: Decimal | None = None


@dataclass
class ExchangeState:
    open_orders: list[ExchangeOpenOrder] = field(default_factory=list)
    fills: list[ExchangeFill] = field(default_factory=list)
    cash_balance: Decimal | None = None
    # None 表示本次未取得持仓数据（跳过持仓对账）；[] 表示交易所无持仓
    positions: list[ExchangePosition] | None = None


def _position_price(raw: Any) -> Decimal | None:
    """Data API current_price → Decimal；缺失、非数值或越界（不在 (0,1)）时返回 None。"""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        price = D(to_dec_str(raw) if isinstance(raw, float) else str(raw))
    except Exception:  # noqa: BLE001
        return None
    if price <= 0 or price >= 1:
        return None
    return price


def exchange_positions_from_public(raw_positions: list[dict[str, Any]] | None) -> list[ExchangePosition]:
    """Data API v2 /v2/positions 原始数据 → ExchangePosition 列表（仅 qty > 0）。"""
    out: list[ExchangePosition] = []
    for p in raw_positions or []:
        if not isinstance(p, dict):
            continue
        tid = p.get("token_id")
        raw_qty = p.get("current_size")
        if tid is None or raw_qty is None:
            continue
        try:
            qty = D(to_dec_str(raw_qty) if isinstance(raw_qty, float) else str(raw_qty))
        except Exception:  # noqa: BLE001
            continue
        if qty <= 0:
            continue
        out.append(ExchangePosition(token_id=str(tid), qty=qty,
                                    current_price=_position_price(p.get("current_price"))))
    return out


def _trade_time_iso(value: Any) -> str:
    """把交易所 trade 的 match_time（unix 秒/毫秒/微秒或 ISO 字符串）转成 UTC ISO。"""
    if value is None:
        return ""
    s = str(value).strip()
    if not s:
        return ""
    if s.isdigit():
        n = int(s)
        if n > 10**15:  # 微秒
            n = n // 10**6
        elif n > 10**12:  # 毫秒
            n = n // 1000
        from datetime import datetime, timezone

        return iso(datetime.fromtimestamp(n, tz=timezone.utc))
    return s


class ReconciliationService:
    def __init__(self, session: Session, settings: Settings, runtime: RuntimeState,
                 config: ConfigService, clock: Clock | None = None) -> None:
        self.session = session
        self.settings = settings
        self.runtime = runtime
        self.config = config
        self.clock = clock or SystemClock()
        self.ledger = CashLedgerService(session, self.clock)
        self.positions = PositionService(session, self.clock)
        self.audit = AuditService(session, self.clock)

    def _token_market(self, token_id: str) -> MarketToken | None:
        return self.session.get(MarketToken, token_id)

    def _latest_state(self) -> dict[str, Any]:
        return {
            "recon_status": self.runtime.recon_status,
            "last_reconciled_at": self.runtime.last_reconciled_at.isoformat()
            if self.runtime.last_reconciled_at else None,
        }

    def reconcile_exchange(self, state: ExchangeState, *, book_id: str, actor: str = "system",
                           mode: str = "LIVE") -> dict[str, Any]:
        ts = now_iso(self.clock)
        mismatches: list[dict[str, Any]] = []
        imported_orders = 0
        imported_trades = 0
        reconciled = 0
        book = self.session.get(TradingBook, book_id)
        book_created = parse_iso(book.created_at) if (book is not None and book.created_at) else None

        local_open = list(self.session.scalars(
            select(Order).where(Order.book_id == book_id, Order.simulated == 0 if mode == "LIVE" else Order.simulated == 1,
                                Order.status.in_(NON_TERMINAL_ORDER_STATUSES))
        ).all())
        by_exchange_id = {o.exchange_order_id: o for o in local_open if o.exchange_order_id}
        ex_open_by_id = {o.exchange_order_id: o for o in state.open_orders}

        # 1) 交易所挂单 → 本地
        for ex in state.open_orders:
            local = by_exchange_id.get(ex.exchange_order_id)
            if local is None:
                # 检查是否已有本地终态订单（避免重复导入）
                existing_terminal = self.session.scalar(
                    select(Order).where(Order.exchange_order_id == ex.exchange_order_id)
                )
                if existing_terminal is not None:
                    local = existing_terminal
                else:
                    tok = self._token_market(ex.token_id)
                    if tok is None:
                        mismatches.append({"type": "UNKNOWN_TOKEN", "exchange_order_id": ex.exchange_order_id,
                                           "token_id": ex.token_id})
                        continue
                    local = Order(
                        client_order_id=f"ext-{ex.exchange_order_id}", exchange_order_id=ex.exchange_order_id,
                        book_id=book_id, market_id=tok.market_id, token_id=ex.token_id, outcome=tok.outcome,
                        side=ex.side, order_type="GTC", price=money_str(ex.price), size=money_str(ex.size),
                        filled_size="0.00000000", fee_paid="0.00000000", status="OPEN",
                        source="WEB_EXTERNAL", simulated=0, created_at=ex.created_at or ts, updated_at=ts,
                    )
                    self.session.add(local)
                    self.session.flush()
                    self.session.add(OrderEvent(order_id=local.id, from_status=None, to_status="OPEN",
                                                reason="imported_external", created_at=ts))
                    imported_orders += 1
            # 更新成交进度
            if ex.filled_size > D(local.filled_size):
                local.filled_size = money_str(ex.filled_size)
                if D(local.filled_size) >= D(local.size) or ex.status.upper() in ("FILLED", "MATCHED"):
                    target = "FILLED"
                else:
                    target = "PARTIALLY_FILLED"
                if target != local.status and target in _allowed(local.status):
                    self.session.add(OrderEvent(order_id=local.id, from_status=local.status, to_status=target,
                                                reason="reconciled_open_order", created_at=ts))
                    local.status = target
                    local.updated_at = ts
                    reconciled += 1

        # 2) 本地非终态但交易所无挂单 → 看成交或标不一致
        for local in local_open:
            if local.exchange_order_id and local.exchange_order_id in ex_open_by_id:
                continue
            fills = [f for f in state.fills if f.exchange_order_id == local.exchange_order_id]
            fill_qty = sum((f.size for f in fills), ZERO)
            if fill_qty > 0:
                target = "FILLED" if fill_qty >= D(local.size) else "PARTIALLY_FILLED"
                if D(local.filled_size) < fill_qty:
                    local.filled_size = money_str(min(fill_qty, D(local.size)))
                if target != local.status and target in _allowed(local.status):
                    self.session.add(OrderEvent(order_id=local.id, from_status=local.status, to_status=target,
                                                reason="reconciled_terminal_fills", created_at=ts))
                    local.status = target
                    local.updated_at = ts
                    reconciled += 1
            elif local.status == "UNKNOWN" and local.exchange_order_id is None and exchange_rejected_error(local.last_error):
                # 交易所明确 4xx 拒绝（如签名/参数校验失败）：订单从未进入交易所，改判 REJECTED
                self.session.add(OrderEvent(order_id=local.id, from_status="UNKNOWN", to_status="REJECTED",
                                            reason="resolved_by_exchange_rejection", created_at=ts))
                local.status = "REJECTED"
                local.updated_at = ts
                reconciled += 1
                self.audit.log("UNKNOWN_RESOLVED_REJECTED", actor=actor, entity_type="order",
                               entity_id=local.id, details={"last_error": local.last_error})
            else:
                if local.status == "UNKNOWN" or local.exchange_order_id is None:
                    # 无法证明不存在 → 保持 UNKNOWN，并记不一致提示人工
                    mismatches.append({"type": "CONFIRM_MISSING_ORDER", "order_id": local.id,
                                       "client_order_id": local.client_order_id,
                                       "status": local.status})
                else:
                    mismatches.append({"type": "LOCAL_ORDER_MISSING_ON_EXCHANGE", "order_id": local.id,
                                       "exchange_order_id": local.exchange_order_id})

        # 3) 交易所成交 → 本地 trades（幂等，按 exchange_trade_id 去重）
        seen_trade_ids = set(self.session.scalars(select(Trade.exchange_trade_id)).all())
        for f in state.fills:
            if f.trade_id in seen_trade_ids:
                continue
            # 账本初始化前的历史成交不导入当前 LIVE 账本（当前持仓与现金已由快照同步）
            if book_created is not None and f.traded_at:
                try:
                    ft = parse_iso(f.traded_at)
                    if ft is not None and ft < book_created:
                        continue
                except Exception:  # noqa: BLE001
                    pass
            tok = self._token_market(f.token_id)
            if tok is None:
                mismatches.append({"type": "UNKNOWN_TOKEN_FILL", "trade_id": f.trade_id,
                                   "token_id": f.token_id})
                continue
            order = None
            if f.exchange_order_id:
                order = self.session.scalar(select(Order).where(Order.exchange_order_id == f.exchange_order_id))
            trade = Trade(
                exchange_trade_id=f.trade_id, order_id=order.id if order else None, book_id=book_id,
                market_id=tok.market_id, token_id=f.token_id, outcome=tok.outcome, side=f.side,
                price=money_str(f.price), size=money_str(f.size), fee=money_str(f.fee),
                fee_asset=f.fee_asset, liquidity_role=f.role, source="WEB_EXTERNAL",
                simulated=0, traded_at=f.traded_at or ts, created_at=ts,
            )
            self.session.add(trade)
            self.session.flush()
            try:
                self.positions.apply_fill(trade)
            except Exception:  # noqa: BLE001
                logger.exception("fill apply failed: %s", f.trade_id)
                self.session.delete(trade)
                self.session.flush()
                mismatches.append({"type": "FILL_APPLY_FAILED", "trade_id": f.trade_id, "error": "FILL_APPLY_FAILED"})
                continue
            seen_trade_ids.add(f.trade_id)
            imported_trades += 1
            if order is not None:
                # 以该订单关联的全部成交汇总为准，避免与挂单 size_matched 重复累加
                linked = self.session.scalars(select(Trade.size).where(Trade.order_id == order.id)).all()
                total_filled = sum((D(x) for x in linked), ZERO)
                order.filled_size = money_str(min(total_filled, D(order.size)))
                order.updated_at = ts
                if D(order.filled_size) >= D(order.size):
                    if order.status != "FILLED" and "FILLED" in _allowed(order.status):
                        self.session.add(OrderEvent(order_id=order.id, from_status=order.status,
                                                    to_status="FILLED", reason="reconciled_fill", created_at=ts))
                        order.status = "FILLED"
                elif D(order.filled_size) > 0 and order.status in ("SUBMITTING", "OPEN", "CANCEL_REQUESTED", "UNKNOWN"):
                    if "PARTIALLY_FILLED" in _allowed(order.status):
                        self.session.add(OrderEvent(order_id=order.id, from_status=order.status,
                                                    to_status="PARTIALLY_FILLED",
                                                    reason="reconciled_partial_fill", created_at=ts))
                        order.status = "PARTIALLY_FILLED"

        # 4) 余额对账
        if state.cash_balance is not None:
            local_cash = self.ledger.cash_balance(book_id)
            diff = q8(state.cash_balance - local_cash)
            if abs(diff) > Decimal("0.01"):
                mismatches.append({"type": "CASH_MISMATCH", "local": money_str(local_cash),
                                   "exchange": money_str(state.cash_balance), "diff": money_str(diff)})

        # 5) 持仓对账
        if state.positions is not None:
            local_rows = list(self.session.scalars(
                select(Position).where(Position.book_id == book_id)
            ).all())
            local_pos = {p.token_id: D(p.qty) for p in local_rows}
            ex_pos = {p.token_id: p.qty for p in state.positions}
            try:
                dust = D(str(self.config.get_decimal("recon_position_dust_shares")))
            except Exception:  # noqa: BLE001
                dust = Decimal("0.01")
            for tid in set(local_pos) | set(ex_pos):
                lv = local_pos.get(tid, ZERO)
                ev = D(ex_pos.get(tid, ZERO))
                # 交易所卖出可能按整股/两位小数成交，留下极小零股尾差；允许不超过 dust 的尾差
                if lv != ev and abs(lv - ev) > dust:
                    mismatches.append({"type": "POSITION_MISMATCH", "token_id": tid,
                                       "local_qty": money_str(lv), "exchange_qty": money_str(ev)})
            # 5b) 刷新本地标记价（03 §3.9：total_equity = cash + Σ(qty × 标记价)）。
            # 只更新交易所已给价、且本地已有该 token 持仓的行；缺价不覆盖旧值，未知 token 不新建持仓。
            ex_marks = {p.token_id: p.current_price for p in state.positions if p.current_price is not None}
            marks_refreshed = 0
            for pos in local_rows:
                mark = ex_marks.get(pos.token_id)
                if mark is None:
                    continue
                qty = D(pos.qty)
                # 与 rebuild_position / 账户概览同口径：用成本合计，不用四舍五入后的均价乘股数
                cost = D(pos.cost_basis_total) if pos.cost_basis_total is not None else ZERO
                pos.market_price = money_str(mark)
                pos.unrealized_pnl = money_str(q8(qty * mark - cost))
                pos.updated_at = ts
                marks_refreshed += 1
            if marks_refreshed:
                self.session.flush()

        status = "MISMATCH" if mismatches else "OK"
        self.runtime.record_reconcile(status)
        if mismatches:
            self.audit.risk_event("RECON_MISMATCH", "CRITICAL",
                                  f"对账不一致 {len(mismatches)} 项，已冻结新 LIVE 订单",
                                  details={"mismatches": mismatches})
            self.audit.alert("RECON_MISMATCH", "CRITICAL", "对账不一致",
                             f"发现 {len(mismatches)} 项不一致，新 LIVE 订单已冻结",
                             dedupe_key=f"recon-mismatch:{ts[:16]}")
            self.audit.log("RECON_MISMATCH", actor=actor, details={"mismatches": mismatches})
        else:
            self.audit.log("RECON_OK", actor=actor,
                           details={"reconciled": reconciled, "imported_orders": imported_orders,
                                    "imported_trades": imported_trades})
        self.session.flush()
        return {
            "status": status, "mismatches": mismatches, "reconciled_orders": reconciled,
            "imported_external_orders": imported_orders, "imported_external_trades": imported_trades,
            "reconciled_at": ts,
        }

    def resolve_unknown_via_hash(self, adapter: Any, *, book_id: str, actor: str = "system") -> list[dict[str, Any]]:
        """A-09：按本地预计算订单哈希查询交易所，裁决本地 UNKNOWN 订单（不重发）。"""
        ts = now_iso(self.clock)
        out: list[dict[str, Any]] = []
        rows = list(self.session.scalars(
            select(Order).where(Order.book_id == book_id, Order.status == "UNKNOWN",
                                Order.simulated == 0)
        ).all())
        for o in rows:
            key = o.exchange_order_id or o.local_order_hash
            if not key:
                continue
            try:
                info = adapter.get_order(key)
            except Exception:  # noqa: BLE001
                logger.warning("order query failed: %s", o.id, exc_info=True)
                out.append({"order_id": o.id, "result": "query_failed", "error": "QUERY_FAILED"})
                continue
            if not isinstance(info, dict):
                out.append({"order_id": o.id, "result": "no_data"})
                continue
            st = str(info.get("status") or "").lower()
            target = None
            if st in ("live", "open", "active", "unmatched"):
                target = "OPEN"
            elif st in ("matched", "filled"):
                target = "FILLED"
            elif st in ("canceled", "cancelled"):
                target = "CANCELED"
            elif st in ("expired",):
                target = "EXPIRED"
            elif st in ("rejected", "invalid"):
                target = "REJECTED"
            if target is None or target not in _allowed(o.status):
                out.append({"order_id": o.id, "result": "unmapped_status", "exchange_status": st})
                continue
            if o.exchange_order_id is None:
                o.exchange_order_id = key
            self.session.add(OrderEvent(order_id=o.id, from_status=o.status, to_status=target,
                                        reason=f"resolved_by_hash:{st}", created_at=ts))
            o.status = target
            o.updated_at = ts
            self.audit.log("UNKNOWN_RESOLVED_BY_HASH", actor=actor, entity_type="order",
                           entity_id=o.id, details={"exchange_status": st, "target": target})
            out.append({"order_id": o.id, "result": target, "exchange_status": st})
        self.session.flush()
        return out

    def confirm_clear_mismatch(self, actor: str = "ui") -> dict[str, Any]:
        self.audit.log("RECON_MISMATCH_CLEARED_BY_USER", actor=actor)
        self.runtime.record_reconcile("OK")
        return {"status": "OK"}

    def build_state_from_adapter(self, adapter: Any, book_id: str, *,
                                 positions: list[ExchangePosition] | None = None) -> ExchangeState:
        """LIVE 适配器 → ExchangeState。仅解析必要字段，失败抛出 ExchangeError。"""
        try:
            raw_open = adapter.get_open_orders() or []
            raw_trades = adapter.get_trades() or []
            bal = adapter.get_balance_allowance_collateral() or {}
        except Exception as exc:  # noqa: BLE001
            raise ExchangeError(f"读取交易所状态失败: {exc}") from exc
        funder = (self.settings.poly_funder_address or "").strip().lower()
        open_orders: list[ExchangeOpenOrder] = []
        for o in raw_open:
            try:
                open_orders.append(ExchangeOpenOrder(
                    exchange_order_id=str(o.get("id") or o.get("orderID")),
                    token_id=str(o.get("asset_id") or o.get("token_id")),
                    side=str(o.get("side", "")).upper(),
                    price=D(str(o.get("price"))),
                    size=D(str(o.get("original_size") or o.get("size") or "0")),
                    filled_size=D(str(o.get("size_matched") or "0")),
                    status=str(o.get("status") or "OPEN").upper(),
                ))
            except Exception as exc:  # noqa: BLE001
                raise ExchangeError(f"无法解析交易所挂单: {exc}") from exc
        fills: list[ExchangeFill] = []
        for t in raw_trades:
            try:
                status = str(t.get("status") or "").upper()
                if status in ("FAILED", "INVALID", "CANCELED", "CANCELLED"):
                    continue
                trade_id = str(t.get("id") or t.get("tradeID"))
                token_id = str(t.get("asset_id") or t.get("token_id"))
                # CLOB /trades 返回的顶层 side 是用户自己的方向（与 Data API 成交一致）
                side = str(t.get("side", "")).upper()
                price = D(str(t.get("price")))
                size = D(str(t.get("size")))
                trader_side = str(t.get("trader_side") or "").upper()
                role = "TAKER" if trader_side.startswith("TAKER") else "MAKER"
                order_id: str | None = None
                if role == "TAKER":
                    oid = t.get("taker_order_id") or t.get("order_id")
                    order_id = str(oid) if oid else None
                else:
                    for mo in (t.get("maker_orders") or []):
                        if not isinstance(mo, dict):
                            continue
                        ma = str(mo.get("maker_address") or "").lower()
                        if funder and ma == funder:
                            if mo.get("order_id"):
                                order_id = str(mo["order_id"])
                            if mo.get("matched_amount") is not None:
                                size = D(str(mo["matched_amount"]))
                            if mo.get("price") is not None:
                                price = D(str(mo["price"]))
                            break
                fee = ZERO
                try:
                    bps = int(str(t.get("fee_rate_bps") or "0") or "0")
                except ValueError:
                    bps = 0
                if role == "TAKER" and Decimal("0") < price < Decimal("1"):
                    rate: Decimal | None = D(bps) / Decimal("10000") if bps > 0 else None
                    if rate is None or rate <= 0:
                        # CLOB /trades 的 fee_rate_bps 实测常为 0；回退到本地市场费率/类目费率
                        tok_row = self._token_market(token_id)
                        mkt = self.session.get(Market, tok_row.market_id) if tok_row is not None else None
                        if mkt is not None:
                            rate = D(mkt.fee_rate) if mkt.fee_rate is not None else category_rate(mkt.category)
                    if rate is not None and rate > 0:
                        fee = fee_est(size, rate, price)
                traded_at = _trade_time_iso(
                    t.get("match_time") or t.get("match_time_micro") or t.get("timestamp")
                )
                fills.append(ExchangeFill(
                    trade_id=trade_id, token_id=token_id, side=side, price=price, size=size,
                    fee=fee, fee_asset="USDC", role=role, traded_at=traded_at,
                    exchange_order_id=order_id,
                ))
            except Exception as exc:  # noqa: BLE001
                raise ExchangeError(f"无法解析交易所成交: {exc}") from exc
        cash = None
        try:
            bal_val = bal.get("balance") if isinstance(bal, dict) else None
            if bal_val is not None:
                cash = D(str(bal_val)) / Decimal("1000000")
        except Exception:  # noqa: BLE001
            cash = None
        return ExchangeState(open_orders=open_orders, fills=fills, cash_balance=cash, positions=positions)


def _allowed(status: str) -> tuple[str, ...]:
    mapping = {
        "SUBMITTING": ("OPEN", "PARTIALLY_FILLED", "FILLED", "REJECTED", "UNKNOWN"),
        "OPEN": ("PARTIALLY_FILLED", "FILLED", "CANCEL_REQUESTED", "EXPIRED", "UNKNOWN"),
        "PARTIALLY_FILLED": ("PARTIALLY_FILLED", "FILLED", "CANCEL_REQUESTED", "EXPIRED", "UNKNOWN"),
        "CANCEL_REQUESTED": ("CANCELED", "PARTIALLY_FILLED", "FILLED", "UNKNOWN"),
        "UNKNOWN": ("OPEN", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED", "REJECTED"),
    }
    return mapping.get(status, ())
