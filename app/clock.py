"""统一 UTC 时间源（可注入，测试用 FixedClock）。"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class FixedClock:
    def __init__(self, value: datetime) -> None:
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        self._value = value.astimezone(timezone.utc)

    def now(self) -> datetime:
        return self._value

    def advance(self, seconds: float) -> None:
        from datetime import timedelta

        self._value = self._value + timedelta(seconds=seconds)

    def set(self, value: datetime) -> None:
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        self._value = value.astimezone(timezone.utc)


def iso(dt: datetime | None) -> str | None:
    """UTC ISO-8601，毫秒精度，以 Z 结尾。"""
    if dt is None:
        return None
    if dt.tzinfo is None:
        raise ValueError("naive datetime forbidden; must be timezone-aware UTC")
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def parse_iso(value: str | None) -> datetime | None:
    if value is None:
        return None
    v = value.strip()
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is None:
        raise ValueError(f"naive timestamp forbidden: {value!r}")
    return dt.astimezone(timezone.utc)


def now_iso(clock: Clock | None = None) -> str:
    c = clock or SystemClock()
    return iso(c.now())  # type: ignore[return-value]
