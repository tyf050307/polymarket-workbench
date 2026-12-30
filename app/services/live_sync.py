"""LIVE 账本初始化同步：以交易所当前余额与真实持仓为基线。

为什么需要：LIVE 账本不能像 PAPER 一样用虚拟初始资金；它的现金必须与交易所 pUSD 余额对平，
持仓必须包含用户在网页上已持有（或此前买入）的仓位，否则卖出风控与对账都会失败。

约定：
- 只在 LIVE 账本为空（无任何 cash_ledger 记录）时写入初始余额调整（ADJUSTMENT）并同步持仓快照；
- 同步持仓用 SYSTEM 成交记录 + FIFO 批次占位，不重复扣减现金（现金基线已包含这些持仓的支出）；
- 历史网页成交不会导入当前 LIVE 账本（对账时会跳过账本创建时间之前的成交）。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.polymarket_public import PolymarketPublicClient
from app.clock import Clock, SystemClock, now_iso
from app.config import Settings
from app.models import MarketToken, Position, PositionLot, Trade
from app.money import D, ZERO, money_str, q8, to_dec_str
from app.runtime import RuntimeState
from app.services.audit import AuditService
from app.services.cash_ledger import CashLedgerService
from app.services.config_service import ConfigService
from app.services.positions import PositionService


def _dec(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        return D(to_dec_str(v) if isinstance(v, float) else str(v))
    except Exception:  # noqa: BLE001
        return None


class LiveBootstrapService:
    def __init__(self, session: Session, settings: Settings, runtime: RuntimeState,
                 config: ConfigService, public: PolymarketPublicClient | None = None,
                 clock: Clock | None = None) -> None:
        self.session = session
        self.settings = settings
        self.runtime = runtime
        self.config = config
        self.public = public
        self.clock = clock or SystemClock()
        self.ledger = CashLedgerService(session, self.clock)
        self.positions = PositionService(session, self.clock)
        self.audit = AuditService(session, self.clock)

    def bootstrap(self, book_id: str, *, adapter: Any) -> dict[str, Any]:
        """首次同步现金基线并导入当前真实持仓；已初始化过则幂等跳过。"""
        cash = self._exchange_cash(adapter)
        cash_synced = False
        if not self.ledger.ledger_rows(book_id, limit=1):
            self.ledger.append(book_id, "ADJUSTMENT", cash, ref_type="reconcile",
                               ref_id="initial_live_cash", note="LIVE 初始余额对账同步")
            self.audit.log("LIVE_CASH_BOOTSTRAP", actor="system", entity_type="book",
                           entity_id=book_id, details={"cash": money_str(cash)})
            cash_synced = True

        positions_synced = 0
        errors: list[str] = []
        raw_positions: list[dict[str, Any]] = []
        if self.public is None:
            errors.append("公共客户端未配置，未同步真实持仓")
        elif not (self.settings.poly_funder_address or "").strip():
            errors.append("未配置 POLY_FUNDER_ADDRESS，未同步真实持仓")
        else:
            try:
                raw_positions = self.public.get_positions(self.settings.poly_funder_address) or []
            except Exception as exc:  # noqa: BLE001
                errors.append(f"读取真实持仓失败: {type(exc).__name__}: {exc}")
                raw_positions = []

        ts = now_iso(self.clock)
        for p in raw_positions:
            if not isinstance(p, dict):
                continue
            token_id = str(p.get("token_id") or "")
            qty = _dec(p.get("current_size"))
            if not token_id or qty is None or qty <= 0:
                continue
            token = self._ensure_token(token_id, p.get("condition_id"))
            if token is None:
                errors.append(f"本地缺少持仓 token 元数据: {token_id[:12]}…")
                continue
            boot_tid = f"bootstrap:{book_id}:{token_id}"
            if self.session.scalar(select(Trade.id).where(Trade.exchange_trade_id == boot_tid)) is not None:
                continue
            existing = self.session.get(Position, (book_id, token_id))
            if existing is not None and D(existing.qty) > 0:
                continue
            avg = _dec(p.get("avg_price"))
            cur = _dec(p.get("current_price"))
            if avg is None or avg < 0 or avg > 1:
                avg = cur if (cur is not None and Decimal("0") <= cur <= Decimal("1")) else ZERO
            trade = Trade(
                exchange_trade_id=boot_tid, order_id=None, book_id=book_id,
                market_id=token.market_id, token_id=token_id, outcome=token.outcome,
                side="BUY", price=money_str(avg), size=money_str(qty), fee="0.00000000",
                fee_asset="USDC", liquidity_role="UNKNOWN", source="SYSTEM", simulated=0,
                traded_at=ts, created_at=ts,
            )
            self.session.add(trade)
            self.session.flush()
            self.session.add(PositionLot(
                book_id=book_id, token_id=token_id, open_trade_id=trade.id,
                qty_opened=money_str(qty), qty_remaining=money_str(qty),
                unit_cost=money_str(avg), opened_at=ts, created_at=ts,
            ))
            self.session.flush()
            self.positions.rebuild_position(book_id, token_id)
            pos = self.session.get(Position, (book_id, token_id))
            if pos is not None:
                mark = cur if (cur is not None and cur > 0) else avg
                pos.market_price = money_str(mark)
                pos.unrealized_pnl = money_str(q8(qty * mark - qty * avg))
            positions_synced += 1
        self.session.flush()
        if positions_synced:
            self.audit.log("LIVE_POSITIONS_BOOTSTRAP", actor="system", entity_type="book",
                           entity_id=book_id, details={"positions_synced": positions_synced})
        return {
            "cash": money_str(cash), "cash_synced": cash_synced,
            "positions_synced": positions_synced, "errors": errors,
        }

    def _ensure_token(self, token_id: str, condition_id: Any) -> MarketToken | None:
        tok = self.session.get(MarketToken, token_id)
        if tok is not None:
            return tok
        if self.public is None or not condition_id:
            return None
        getter = getattr(self.public, "get_market_by_condition", None)
        if getter is None:
            return None
        from app.services.market import MarketService

        ms = MarketService(self.session, self.public, self.clock)
        try:
            raw = getter(str(condition_id), closed_only=False)
            if not raw:
                raw = getter(str(condition_id), closed_only=True)
        except TypeError:
            try:
                raw = getter(str(condition_id))
            except Exception:  # noqa: BLE001
                raw = None
        except Exception:  # noqa: BLE001
            raw = None
        if raw:
            try:
                ms.upsert_raw(raw)
                self.session.flush()
            except Exception:  # noqa: BLE001
                pass
        return self.session.get(MarketToken, token_id)

    @staticmethod
    def _exchange_cash(adapter: Any) -> Decimal:
        bal = adapter.get_balance_allowance_collateral() or {}
        raw = bal.get("balance") if isinstance(bal, dict) else None
        if raw is None:
            raise RuntimeError("交易所未返回 pUSD 余额")
        return (D(str(raw)) / Decimal("1000000")).quantize(Decimal("0.000001"))
