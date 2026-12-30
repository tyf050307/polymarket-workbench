"""LLM/搜索用量与预算控制（CST-01）。"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock, now_iso
from app.models import LlmUsageLog
from app.money import D, ZERO, money_str, q8
from app.services.audit import AuditService
from app.services.config_service import ConfigService


class CostBudgetService:
    def __init__(self, session: Session, config: ConfigService, clock: Clock | None = None) -> None:
        self.session = session
        self.config = config
        self.clock = clock or SystemClock()
        self.audit = AuditService(session, self.clock)

    def month_prefix(self) -> str:
        return self.clock.now().strftime("%Y-%m")

    def monthly_spent(self) -> Decimal:
        prefix = self.month_prefix()
        rows = self.session.scalars(
            select(LlmUsageLog.estimated_cost).where(
                LlmUsageLog.ts.like(f"{prefix}%"), LlmUsageLog.currency == "CNY"
            )
        ).all()
        return q8(sum((D(r) for r in rows), ZERO))

    def budget_state(self) -> dict[str, Any]:
        budget = self.config.get_decimal("monthly_ai_budget_cny")
        warn_ratio = self.config.get_decimal("budget_warn_ratio")
        spent = self.monthly_spent()
        ratio = (spent / budget) if budget > 0 else ZERO
        if budget > 0 and spent >= budget:
            status = "EXCEEDED"
        elif budget > 0 and spent >= budget * warn_ratio:
            status = "WARN"
        else:
            status = "OK"
        return {
            "month": self.month_prefix(),
            "monthly_budget_cny": money_str(budget),
            "spent_cny": money_str(spent),
            "ratio": money_str(ratio),
            "warn_ratio": money_str(warn_ratio),
            "status": status,
        }

    def check_can_call(self, *, manual: bool) -> tuple[bool, str | None]:
        st = self.budget_state()
        if st["status"] == "WARN":
            self.audit.alert(
                "BUDGET_WARN", "WARN", "AI 月度预算接近上限",
                f"{st['month']} 已用 {st['spent_cny']} / {st['monthly_budget_cny']} CNY",
                dedupe_key=f"budget-warn:{st['month']}",
            )
        if st["status"] == "EXCEEDED":
            if not manual:
                return False, "BUDGET_EXCEEDED"
            if not self.config.get_bool("budget_allow_manual_over"):
                return False, "BUDGET_EXCEEDED_MANUAL_BLOCKED"
        return True, None

    def estimate_cost(self, provider: str, model: str, input_tokens: int | None,
                      output_tokens: int | None) -> tuple[str, str, str]:
        pricing = self.config.get_raw("llm_pricing_json") or {}
        pf = (provider or "").lower()
        entry = None
        if isinstance(pricing, dict):
            entry = pricing.get(f"{pf}/{model}") or pricing.get(model) or pricing.get(pf)
        if not isinstance(entry, dict):
            return "0.00000000", "CNY", "unset"
        try:
            in_price = D(str(entry.get("input_per_1k", "0")))
            out_price = D(str(entry.get("output_per_1k", "0")))
            cost = (Decimal(input_tokens or 0) / Decimal("1000")) * in_price + \
                   (Decimal(output_tokens or 0) / Decimal("1000")) * out_price
            return money_str(q8(cost)), str(entry.get("currency", "CNY")), str(entry.get("version", "unset"))
        except Exception:  # noqa: BLE001
            return "0.00000000", "CNY", "unset"

    def record_usage(self, *, provider: str, model: str, purpose: str,
                     role: str | None = None, config_hash: str | None = None,
                     input_tokens: int | None = None, cached_input_tokens: int | None = None,
                     output_tokens: int | None = None, status: str = "SUCCESS",
                     error: str | None = None, market_id: str | None = None,
                     usage: dict[str, Any] | None = None) -> LlmUsageLog:
        ts = now_iso(self.clock)
        u = usage or {}
        in_t = input_tokens if input_tokens is not None else u.get("input_tokens")
        out_t = output_tokens if output_tokens is not None else u.get("output_tokens")
        cached_t = cached_input_tokens if cached_input_tokens is not None else u.get("cached_input_tokens")
        cost, currency, pricing_version = self.estimate_cost(provider, model, in_t, out_t)
        row = LlmUsageLog(
            ts=ts, provider=provider, model_name=model, role=role, config_hash=config_hash,
            purpose=purpose, market_id=market_id, input_tokens=in_t,
            cached_input_tokens=cached_t, output_tokens=out_t,
            estimated_cost=cost, currency=currency, cost_source="PRICING_TABLE",
            pricing_version=pricing_version, status=status,
            error=(error[:1000] if error else None), created_at=ts,
        )
        self.session.add(row)
        self.session.flush()
        return row
