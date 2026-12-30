"""每日摘要（AUT-05）与心跳/调度失败告警（AUT-06）。"""
from __future__ import annotations

import json
import time
from datetime import timedelta, timezone
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock, iso, parse_iso, now_iso
from app.models import (
    Alert, ConditionalOrder, JobRun, Order, Position, Prediction, RealizedTrade, TradingBook,
)
from app.money import D, ZERO, money_str, q8
from app.services.audit import AuditService
from app.services.cash_ledger import CashLedgerService, NON_TERMINAL_ORDER_STATUSES
from app.services.config_service import ConfigService

BEIJING = timezone(timedelta(hours=8))


class DailySummaryService:
    def __init__(self, session: Session, config: ConfigService, clock: Clock | None = None) -> None:
        self.session = session
        self.config = config
        self.clock = clock or SystemClock()
        self.audit = AuditService(session, self.clock)

    def _active_book(self) -> TradingBook | None:
        # 优先默认模拟盘（策略/条件单测试主用），否则取任一活跃账本
        paper = self.session.scalar(
            select(TradingBook).where(TradingBook.is_active == 1, TradingBook.mode == "PAPER",
                                      TradingBook.strategy_id.is_(None))
            .order_by(TradingBook.created_at.desc()).limit(1)
        )
        if paper is not None:
            return paper
        return self.session.scalar(
            select(TradingBook).where(TradingBook.is_active == 1).order_by(TradingBook.created_at.desc()).limit(1)
        )

    def build_summary(self, book_id: str | None = None) -> dict[str, Any]:
        now = self.clock.now()
        bg = now.astimezone(BEIJING)
        date_bj = bg.strftime("%Y-%m-%d")
        book = self.session.get(TradingBook, book_id) if book_id else self._active_book()
        summary: dict[str, Any] = {"date_beijing": date_bj, "generated_at": iso(now), "book": None}
        if book is not None:
            ledger = CashLedgerService(self.session, self.clock)
            cash = ledger.cash_balance(book.id)
            reserved = ledger.reserved_cash(book.id)
            available = ledger.available_cash(book.id)
            equity = ledger.total_equity(book.id)
            positions = list(self.session.scalars(
                select(Position).where(Position.book_id == book.id)
            ).all())
            pos_rows = []
            for p in positions:
                if D(p.qty) <= 0:
                    continue
                mark = D(p.market_price) if p.market_price else (
                    D(p.avg_cost) if p.avg_cost else ZERO)
                pos_rows.append({"token_id": p.token_id, "market_id": p.market_id,
                                 "outcome": p.outcome, "qty": p.qty,
                                 "value": money_str(q8(D(p.qty) * mark))})
            day_start_utc = bg.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
            rts = list(self.session.scalars(
                select(RealizedTrade).where(RealizedTrade.book_id == book.id)
            ).all())
            realized_total = sum((D(r.realized_pnl) for r in rts), ZERO)
            realized_today = ZERO
            for r in rts:
                ca = parse_iso(r.closed_at)
                if ca is not None and ca >= day_start_utc:
                    realized_today += D(r.realized_pnl)
            open_orders = list(self.session.scalars(select(Order).where(
                Order.book_id == book.id, Order.status.in_(NON_TERMINAL_ORDER_STATUSES)
            )).all())
            conditional_active = len(self.session.scalars(select(ConditionalOrder).where(
                ConditionalOrder.book_id == book.id,
                ConditionalOrder.status.in_(("ACTIVE", "TRIGGERED")),
            )).all())
            summary["book"] = {
                "id": book.id, "name": book.name, "mode": book.mode,
                "cash_balance": money_str(cash), "reserved_cash": money_str(reserved),
                "available_cash": money_str(available), "total_equity": money_str(equity),
                "positions": pos_rows,
                "realized_pnl_today": money_str(q8(realized_today)),
                "realized_pnl_total": money_str(q8(realized_total)),
                "open_orders_count": len(open_orders),
                "active_conditional_orders": conditional_active,
            }
        pending_pred = len(self.session.scalars(select(Prediction).where(
            Prediction.status == "PENDING")).all())
        summary["pending_predictions"] = pending_pred
        summary["text"] = self._format_text(summary)
        return summary

    @staticmethod
    def _format_text(s: dict[str, Any]) -> str:
        def m2(v: Any) -> str:
            return f"{D(v):.2f}"

        def q2(v: Any) -> str:
            return f"{D(v).normalize():f}"

        lines = [f"日期（北京）：{s['date_beijing']}"]
        b = s.get("book")
        if b:
            lines.append(f"账本：{b['name']}（{b['mode']}）")
            lines.append(f"现金 {m2(b['cash_balance'])} / 挂单冻结 {m2(b['reserved_cash'])} / 可用 {m2(b['available_cash'])} / 总权益 {m2(b['total_equity'])}")
            lines.append(f"今日已实现盈亏 {m2(b['realized_pnl_today'])}；累计已实现 {m2(b['realized_pnl_total'])}")
            lines.append(f"持仓 {len(b['positions'])} 个；挂单 {b['open_orders_count']} 笔；活动条件单 {b['active_conditional_orders']} 个")
            for p in b["positions"][:10]:
                lines.append(f"  - {p['market_id'][:12]}… {p['outcome']} {q2(p['qty'])} 股（市值约 {m2(p['value'])}）")
        else:
            lines.append("当前无活跃账本")
        lines.append(f"待结算预测：{s['pending_predictions']} 条")
        return "\n".join(lines)

    def send_daily_summary(self, book_id: str | None = None) -> dict[str, Any]:
        summary = self.build_summary(book_id)
        key = f"daily-summary:{summary['date_beijing']}" + (f":{book_id}" if book_id else "")
        existing = self.session.scalar(select(Alert).where(Alert.dedupe_key == key))
        if existing is None:
            self.audit.alert("DAILY_SUMMARY", "INFO", f"每日摘要 {summary['date_beijing']}",
                             summary["text"], dedupe_key=key)
            created = True
        else:
            created = False
        return {"summary": summary, "alert_created": created, "dedupe_key": key}


class HeartbeatService:
    """调度任务运行记录（job_runs）与失败/心跳缺失告警。"""

    def __init__(self, session: Session, config: ConfigService, clock: Clock | None = None) -> None:
        self.session = session
        self.config = config
        self.clock = clock or SystemClock()
        self.audit = AuditService(session, self.clock)

    def record_job(self, job_name: str, fn: Callable[[], Any]) -> Any:
        ts = now_iso(self.clock)
        t0 = time.monotonic()
        row = JobRun(job_name=job_name, started_at=ts, status="RUNNING", created_at=ts)
        self.session.add(row)
        self.session.flush()
        try:
            result = fn()
            row.status = "SUCCESS"
            row.stats_json = json.dumps(result, ensure_ascii=False, default=str)[:4000] if result is not None else None
            self._ok = True
        except Exception as exc:  # noqa: BLE001
            row.status = "FAILED"
            row.error = f"{type(exc).__name__}: {exc}"[:1000]
            self._last_exc = exc
        row.finished_at = now_iso(self.clock)
        self.session.flush()
        if row.status == "FAILED":
            self._check_consecutive_failures(job_name)
            raise self._last_exc
        return result

    def _check_consecutive_failures(self, job_name: str) -> None:
        threshold = self.config.get_int("scheduler_failure_alert_threshold")
        recent = list(self.session.scalars(
            select(JobRun).where(JobRun.job_name == job_name, JobRun.status.in_(("SUCCESS", "FAILED")))
            .order_by(JobRun.started_at.desc()).limit(max(threshold, 1))
        ).all())
        streak = 0
        for r in recent:
            if r.status == "FAILED":
                streak += 1
            else:
                break
        if streak >= threshold:
            hour = self.clock.now().strftime("%Y%m%d%H")
            self.audit.alert(
                "SCHEDULER_FAILURE", "CRITICAL", f"调度任务连续失败：{job_name}",
                f"任务 {job_name} 已连续失败 {streak} 次（阈值 {threshold}），请检查程序与外部接口。",
                dedupe_key=f"job-failure:{job_name}:{hour}",
            )

    def check_heartbeat(self, last_heartbeat_at, now=None) -> bool:
        """心跳缺失超过阈值时告警；返回是否健康。"""
        now = now or self.clock.now()
        if last_heartbeat_at is None:
            return True
        gap = (now - last_heartbeat_at).total_seconds()
        limit = self.config.get_int("heartbeat_alert_sec")
        if gap > limit:
            key = f"heartbeat-missing:{now.strftime('%Y%m%d%H%M')}"
            self.audit.alert(
                "HEARTBEAT_MISSING", "CRITICAL", "调度心跳缺失",
                f"距上次心跳已 {gap:.0f} 秒（阈值 {limit} 秒），程序可能已停止或调度停摆。",
                dedupe_key=key,
            )
            return False
        return True
