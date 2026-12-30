"""到期日历（TRD-09）：按北京时间展示结算时间，到期前 N 小时提醒。"""
from __future__ import annotations

from datetime import timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock, iso, parse_iso
from app.models import Alert, Market, Position, TradingBook
from app.money import D
from app.services.audit import AuditService
from app.services.config_service import ConfigService

BEIJING = timezone(timedelta(hours=8))


def beijing_str(dt) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(BEIJING).strftime("%Y-%m-%d %H:%M") + "（北京）"


class CalendarService:
    def __init__(self, session: Session, config: ConfigService, clock: Clock | None = None) -> None:
        self.session = session
        self.config = config
        self.clock = clock or SystemClock()
        self.audit = AuditService(session, self.clock)

    def _open_positions(self, book_id: str | None = None) -> list[tuple[Position, Market, TradingBook]]:
        stmt = select(Position).where(Position.qty != "0.00000000")
        if book_id:
            stmt = stmt.where(Position.book_id == book_id)
        out: list[tuple[Position, Market, TradingBook]] = []
        for pos in self.session.scalars(stmt).all():
            if D(pos.qty) <= 0:
                continue
            market = self.session.get(Market, pos.market_id)
            book = self.session.get(TradingBook, pos.book_id)
            if market is not None and book is not None:
                out.append((pos, market, book))
        return out

    def upcoming(self, *, book_id: str | None = None, days: int | None = None) -> dict[str, Any]:
        now = self.clock.now()
        window_days = days if days is not None else self.config.get_int("calendar_days")
        cutoff = now + timedelta(days=window_days)
        remind_h = self.config.get_int("expiry_remind_hours")
        items: list[dict[str, Any]] = []
        for pos, market, book in self._open_positions(book_id):
            end = parse_iso(market.end_date_utc) if market.end_date_utc else None
            if end is None or end > cutoff:
                continue
            hours = (end - now).total_seconds() / 3600.0
            items.append({
                "book_id": book.id, "book_mode": book.mode, "book_name": book.name,
                "market_id": market.id, "token_id": pos.token_id,
                "question": market.question, "question_zh": market.question_zh,
                "outcome": pos.outcome, "qty": pos.qty,
                "end_date_utc": iso(end), "end_date_beijing": beijing_str(end),
                "hours_left": round(hours, 2), "expired": hours <= 0,
                "expiring_soon": (0 <= hours <= remind_h),
                "market_status": market.status,
            })
        items.sort(key=lambda x: x["end_date_utc"] or "")
        return {"now_utc": iso(now), "days": window_days, "remind_hours": remind_h, "items": items}

    def generate_expiry_alerts(self) -> int:
        remind_h = self.config.get_int("expiry_remind_hours")
        now = self.clock.now()
        created = 0
        for pos, market, book in self._open_positions():
            if not market.end_date_utc:
                continue
            end = parse_iso(market.end_date_utc)
            if end is None:
                continue
            hours = (end - now).total_seconds() / 3600.0
            if not (0 <= hours <= remind_h):
                continue
            key = f"expiry:{book.id}:{pos.token_id}:{market.end_date_utc[:10]}"
            existed = self.session.scalar(select(Alert).where(Alert.dedupe_key == key))
            if existed is not None:
                continue
            self.audit.alert(
                "EXPIRY", "WARN", "持仓即将到期",
                f"{market.question_zh or market.question}（{pos.outcome} {pos.qty} 股）将于 "
                f"{beijing_str(end)} 到期，剩余 {hours:.1f} 小时；请决定持有到期或提前卖出。",
                dedupe_key=key,
            )
            created += 1
        self.session.flush()
        return created
