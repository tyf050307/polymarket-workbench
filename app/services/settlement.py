"""结算与赎回跟踪（TRD-08、05 §7）。

- 检测已结算市场（Gamma closed=true，必要时刷新）。
- PAPER：赢家按 $1/股、输家 $0 自动结算入账（SETTLEMENT_PAYOUT / realized_trades close_type=RESOLUTION）。
- LIVE：只创建/更新 redemptions 状态与提醒，不自动发起链上赎回；用户确认后按 REDEEM 入账。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock, now_iso
from app.config import Settings
from app.errors import Conflict, NotFound
from app.models import Market, Position, Redemption, TradingBook
from app.money import D, ZERO, money_str, q8
from app.runtime import RuntimeState
from app.services.audit import AuditService
from app.services.config_service import ConfigService
from app.services.market import MarketService
from app.services.positions import PositionService

REDEMPTION_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "DETECTED": ("REDEEMABLE", "FAILED"),
    "REDEEMABLE": ("SUBMITTED", "FAILED"),
    "SUBMITTED": ("CONFIRMED", "FAILED"),
    "CONFIRMED": (),
    "FAILED": ("REDEEMABLE",),
}


class SettlementService:
    def __init__(self, session: Session, settings: Settings, runtime: RuntimeState,
                 config: ConfigService, markets: MarketService | None = None,
                 clock: Clock | None = None) -> None:
        self.session = session
        self.settings = settings
        self.runtime = runtime
        self.config = config
        self.markets = markets
        self.clock = clock or SystemClock()
        self.positions = PositionService(session, self.clock)
        self.audit = AuditService(session, self.clock)

    def _refresh_market_resolution(self, market: Market) -> None:
        if market.status == "RESOLVED" and market.resolved_outcome in ("YES", "NO"):
            return
        if self.markets is None or self.markets.public is None:
            return
        try:
            raw = self.markets.public.get_market_by_condition(market.id, closed_only=True)
            if raw:
                self.markets.upsert_raw(raw)
                self.session.flush()
                self.session.refresh(market)
        except Exception:  # noqa: BLE001
            return

    def run_settlements(self) -> dict[str, Any]:
        ts = now_iso(self.clock)
        stats = {"settled_positions": 0, "payout_total": "0.00000000", "redemptions_created": 0,
                 "alerts": 0}
        payout_total = ZERO
        books = list(self.session.scalars(select(TradingBook).where(TradingBook.is_active == 1)).all())
        for book in books:
            positions = list(self.session.scalars(
                select(Position).where(Position.book_id == book.id)
            ).all())
            for pos in positions:
                if D(pos.qty) <= 0:
                    continue
                market = self.session.get(Market, pos.market_id)
                if market is None:
                    continue
                self._refresh_market_resolution(market)
                if market.status != "RESOLVED" or market.resolved_outcome not in ("YES", "NO"):
                    continue
                won = pos.outcome.upper() == market.resolved_outcome.upper()
                if book.mode == "PAPER":
                    if won:
                        payout_total += D(pos.qty)
                    self.positions.settle_position(
                        book.id, pos.token_id, won=won, close_type="RESOLUTION",
                        payout_per_share=Decimal("1") if won else ZERO, ts=ts,
                    )
                    stats["settled_positions"] += 1
                    self.audit.log("PAPER_SETTLED", actor="system", entity_type="position",
                                   entity_id=f"{book.id}:{pos.token_id}",
                                   details={"won": won, "outcome": market.resolved_outcome,
                                            "qty": pos.qty})
                else:
                    # LIVE：记录可赎回状态，等待人工确认；不自动链上赎回
                    existing = self.session.scalar(select(Redemption).where(
                        Redemption.market_id == market.id, Redemption.token_id == pos.token_id,
                        Redemption.status.in_(("DETECTED", "REDEEMABLE", "SUBMITTED")),
                    ))
                    if existing is None:
                        status = "REDEEMABLE" if won else "DETECTED"
                        r = Redemption(
                            account_id=None, market_id=market.id, token_id=pos.token_id,
                            qty=money_str(pos.qty), status=status, detected_at=ts,
                            updated_at=ts, created_at=ts,
                        )
                        self.session.add(r)
                        self.session.flush()
                        stats["redemptions_created"] += 1
                        if won:
                            self.audit.alert(
                                "REDEMPTION", "INFO", "持仓已结算，可赎回",
                                f"{market.question_zh or market.question}：{pos.qty} 股（{pos.outcome}）已结算，可在赎回跟踪中处理",
                                dedupe_key=f"redeemable:{market.id}:{pos.token_id}",
                            )
                            stats["alerts"] += 1
        self.session.flush()
        stats["payout_total"] = money_str(q8(payout_total))
        return stats

    def refresh_prediction_markets(self) -> dict[str, int]:
        """为仍有 PENDING 预测的市场补查 Gamma 结算状态并 upsert（供评分前调用）。"""
        from app.models import Prediction

        mids = set(self.session.scalars(
            select(Prediction.market_id).where(Prediction.status == "PENDING").distinct()
        ).all())
        stats = {"checked": 0, "resolved": 0, "errors": 0}
        if not mids or self.markets is None or self.markets.public is None:
            return stats
        public = self.markets.public
        if not hasattr(public, "get_market_by_condition"):
            return stats
        for mid in mids:
            market = self.session.get(Market, mid)
            if market is None or market.status == "RESOLVED":
                continue
            stats["checked"] += 1
            try:
                raw = public.get_market_by_condition(mid, closed_only=True)
                if raw:
                    updated = self.markets.upsert_raw(raw)
                    self.session.flush()
                    if updated is not None and updated.status == "RESOLVED":
                        stats["resolved"] += 1
            except Exception:  # noqa: BLE001
                stats["errors"] += 1
        return stats

    def update_redemption(self, redemption_id: str, new_status: str, *,
                          tx_hash: str | None = None, amount_received: Any = None,
                          fee: Any = "0", actor: str = "ui") -> Redemption:
        r = self.session.get(Redemption, redemption_id)
        if r is None:
            raise NotFound(f"redemption 不存在: {redemption_id}")
        if new_status not in REDEMPTION_TRANSITIONS.get(r.status, ()):
            raise Conflict(f"非法赎回状态转换: {r.status} → {new_status}")
        ts = now_iso(self.clock)
        r.status = new_status
        r.updated_at = ts
        if tx_hash:
            r.tx_hash = tx_hash
        if new_status == "CONFIRMED":
            book = None
            if self.runtime.live_book_id:
                book = self.session.get(TradingBook, self.runtime.live_book_id)
            if book is None:
                book = self.session.scalar(select(TradingBook).where(TradingBook.mode == "LIVE").limit(1))
            if book is None:
                book = self.session.scalar(select(TradingBook).where(TradingBook.mode == "PAPER").limit(1))
            amt = D(amount_received) if amount_received is not None else D(r.qty)
            fee_d = D(fee)
            r.amount_received = money_str(amt)
            pos = self.session.get(Position, (book.id, r.token_id)) if book else None
            qty = D(pos.qty) if pos is not None and D(pos.qty) > 0 else D(r.qty)
            payout_per_share = (amt / qty) if qty > 0 else ZERO
            if pos is not None and D(pos.qty) > 0:
                self.positions.settle_position(
                    book.id, r.token_id, won=True, close_type="REDEEM", fee=fee_d,
                    payout_per_share=payout_per_share, ts=ts,
                )
            elif book is not None:
                # 持仓批次已为零（例如已对账关闭），仍按实际到账记账
                from app.services.cash_ledger import CashLedgerService

                ledger = CashLedgerService(self.session, self.clock)
                if amt > 0:
                    ledger.append(book.id, "REDEEM_PAYOUT", amt, ref_type="redemption", ref_id=r.id)
                if fee_d > 0:
                    ledger.append(book.id, "REDEEM_FEE", -fee_d, ref_type="redemption", ref_id=r.id)
        self.audit.log("REDEMPTION_STATUS", actor=actor, entity_type="redemption", entity_id=r.id,
                       details={"to": new_status, "tx_hash": tx_hash,
                                "amount_received": str(amount_received)})
        self.session.flush()
        return r
