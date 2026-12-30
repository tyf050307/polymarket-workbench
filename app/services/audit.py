"""审计日志与告警写入。"""
from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock, now_iso
from app.models import Alert, AuditLog, RiskEvent

_SENSITIVE_KEYS = re.compile(r"(private|secret|passphrase|password|token|api_key|authorization)", re.I)


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if _SENSITIVE_KEYS.search(str(k)):
                out[k] = "***"
            else:
                out[k] = redact(v)
        return out
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str) and len(value) > 12:
        # 仅脱敏明显像密钥的长十六进制串
        if re.fullmatch(r"0x[0-9a-fA-F]{64}", value):
            return "0x***"
    return value


class AuditService:
    def __init__(self, session: Session, clock: Clock | None = None) -> None:
        self.session = session
        self.clock = clock or SystemClock()

    def log(self, action: str, actor: str = "system", entity_type: str | None = None,
            entity_id: str | None = None, details: dict[str, Any] | None = None) -> AuditLog:
        ts = now_iso(self.clock)
        row = AuditLog(
            ts=ts, actor=actor, action=action, entity_type=entity_type, entity_id=entity_id,
            details_json=json.dumps(redact(details or {}), ensure_ascii=False), created_at=ts,
        )
        self.session.add(row)
        self.session.flush()
        return row

    def risk_event(self, event_type: str, severity: str, message: str,
                   market_id: str | None = None, details: dict[str, Any] | None = None) -> RiskEvent:
        ts = now_iso(self.clock)
        row = RiskEvent(
            event_type=event_type, severity=severity, market_id=market_id, message=message,
            details_json=json.dumps(redact(details or {}), ensure_ascii=False), created_at=ts,
        )
        self.session.add(row)
        self.session.flush()
        return row

    def alert(self, alert_type: str, level: str, title: str, body: str, dedupe_key: str) -> Alert | None:
        existing = self.session.scalar(select(Alert).where(Alert.dedupe_key == dedupe_key))
        if existing is not None:
            return existing
        ts = now_iso(self.clock)
        row = Alert(alert_type=alert_type, level=level, title=title, body=body,
                    dedupe_key=dedupe_key, created_at=ts)
        try:
            with self.session.begin_nested():
                self.session.add(row)
                self.session.flush()
        except IntegrityError:
            return self.session.scalar(select(Alert).where(Alert.dedupe_key == dedupe_key))
        return row
