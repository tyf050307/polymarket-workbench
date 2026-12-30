"""FastAPI 应用入口：内部 API + 静态单页 + 调度/单实例锁。"""
from __future__ import annotations

import json
import logging
import uuid
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from threading import Lock
from typing import Any, Callable

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import delete as sa_delete, func, select, update
from sqlalchemy.orm import Session

from app.adapters.polymarket_public import OrderBookDTO, PolymarketPublicClient, parse_json_list_field
from app.clock import Clock, SystemClock, iso, now_iso, parse_iso
from app.config import Settings, get_settings
from app.context import AppContext, bootstrap
from app.errors import (
    AppError, Conflict, ExchangeError, InvalidOrder, LiveLockedError, NotFound,
    OrderIdentityUnverifiedError, RiskRejected, Unauthorized,
)
from app.models import (
    Alert, AuditLog, CashLedger, CostEntry, JobRun, LlmUsageLog, Market, MarketToken, Order,
    OrderbookSnapshot, Prediction, Position, RealizedTrade, Redemption, RiskEvent,
    SmartMoneySignal, Trade, TradingBook, WalletProfile,
)
from app.money import D, ZERO, money_str, to_dec_str
from app.runtime import RuntimeState
from app.services.account import AccountService
from app.services.archive import ArchiveService
from app.services.audit import AuditService
from app.services.cash_ledger import CashLedgerService
from app.services.config_service import ConfigService, DEFAULT_CONFIG
from app.services.market import MarketService, raw_content_category
from app.services.orders import OrderService
from app.services.positions import PositionService
from app.services.reconciliation import ReconciliationService
from app.services.scheduler_lock import LockHeldError, SchedulerLockService

logger = logging.getLogger("polymarket")

WEB_DIR = Path(__file__).resolve().parent / "web"


def history_limit(limit: int) -> int:
    return max(1, min(limit, 300))


def latest_prediction_models(session: Session, market_ids: set[str] | None = None):
    stmt = select(Prediction.id, func.row_number().over(
        partition_by=(Prediction.market_id, Prediction.provider, Prediction.model_name),
        order_by=(Prediction.created_at.desc(), Prediction.id.desc()),
    ).label("rank")).where(Prediction.probability_yes.is_not(None))
    if market_ids is not None:
        stmt = stmt.where(Prediction.market_id.in_(market_ids))
    ranked = stmt.subquery()
    return session.scalars(select(Prediction).join(ranked, ranked.c.id == Prediction.id)
                           .where(ranked.c.rank == 1)
                           .order_by(Prediction.created_at.desc(), Prediction.id.desc()))


def ok(data: Any) -> dict[str, Any]:
    return {"data": data}


def order_dict(o: Order) -> dict[str, Any]:
    return {
        "id": o.id, "client_order_id": o.client_order_id,
        "exchange_order_id": o.exchange_order_id, "local_order_hash": o.local_order_hash,
        "book_id": o.book_id,
        "market_id": o.market_id, "token_id": o.token_id, "outcome": o.outcome,
        "side": o.side, "order_type": o.order_type, "price": o.price, "size": o.size,
        "filled_size": o.filled_size, "avg_fill_price": o.avg_fill_price,
        "fee_paid": o.fee_paid, "expiration_utc": o.expiration_utc, "status": o.status,
        "source": o.source, "simulated": bool(o.simulated), "last_error": o.last_error,
        "market_order": bool(json.loads(o.raw_json or "{}").get("market_order")) if o.raw_json else False,
        "created_at": o.created_at, "updated_at": o.updated_at,
    }


def trade_dict(t: Trade) -> dict[str, Any]:
    return {
        "id": t.id, "exchange_trade_id": t.exchange_trade_id, "order_id": t.order_id,
        "book_id": t.book_id, "market_id": t.market_id, "token_id": t.token_id,
        "outcome": t.outcome, "side": t.side, "price": t.price, "size": t.size,
        "fee": t.fee, "fee_asset": t.fee_asset, "liquidity_role": t.liquidity_role,
        "source": t.source, "simulated": bool(t.simulated), "traded_at": t.traded_at,
    }


def market_context_fields(m: Market) -> dict[str, Any]:
    """从 Gamma raw_json 提取多选项事件上下文（选项标签、所属事件标题及官方中文）。"""
    option_label = None
    option_label_zh = None
    event_title = None
    event_title_zh = None
    if m.raw_json:
        try:
            raw = json.loads(m.raw_json)
            option_label = raw.get("groupItemTitle") or None
            option_label_zh = raw.get("_option_label_zh") or None
            events = raw.get("events") or []
            if events and isinstance(events[0], dict):
                event_title = events[0].get("title") or None
            event_title_zh = raw.get("_event_title_zh") or None
            return {"option_label": option_label, "option_label_zh": option_label_zh,
                    "event_title": event_title, "event_title_zh": event_title_zh}
        except Exception:  # noqa: BLE001
            pass
    return {"option_label": option_label, "option_label_zh": option_label_zh,
            "event_title": event_title, "event_title_zh": event_title_zh}


def market_price_fields(m: Market) -> dict[str, Any]:
    """按结果名称分别提取 Gamma 缓存参考价，不用单边价格推算另一边。"""
    fields = {"yes_price": None, "no_price": None, "price_change_24h": None}
    try:
        raw = json.loads(m.raw_json or "{}")
    except (TypeError, ValueError):
        return fields
    if not isinstance(raw, dict):
        return fields
    outcomes = [str(o).strip().upper() for o in parse_json_list_field(raw, "outcomes")]
    prices = parse_json_list_field(raw, "outcomePrices")
    for outcome, value in zip(outcomes, prices):
        if outcome not in {"YES", "NO"}:
            continue
        try:
            price = D(to_dec_str(value))
        except (TypeError, ValueError):
            continue
        if ZERO <= price <= 1:
            fields[f"{outcome.lower()}_price"] = money_str(price)
    try:
        fields["price_change_24h"] = money_str(D(to_dec_str(raw.get("oneDayPriceChange"))))
    except (TypeError, ValueError):
        pass
    return fields


def market_brief(m: Market | None, market_id: str,
                 tokens: list[MarketToken] | None = None) -> dict[str, Any]:
    if m is None:
        return {"id": market_id, "question": None, "question_zh": None,
                "option_label": None, "event_title": None, "tokens": []}
    ctx = market_context_fields(m)
    return {
        "id": market_id, "question": m.question, "question_zh": m.question_zh,
        "option_label": ctx["option_label"], "option_label_zh": ctx.get("option_label_zh"),
        "event_title": ctx["event_title"], "event_title_zh": ctx.get("event_title_zh"),
        "tokens": [{"token_id": t.token_id, "outcome": t.outcome} for t in (tokens or [])],
    }


def _display_category(m: Market) -> str | None:
    """优先显示事件 tags 的真实内容分类；没有则回退到原 category（手续费分类）。"""
    if m.raw_json:
        try:
            raw = json.loads(m.raw_json)
            if isinstance(raw, dict):
                content = raw_content_category(raw)
                if content:
                    return content
        except Exception:  # noqa: BLE001
            pass
    return m.category


def market_dict(m: Market, tokens: list[MarketToken] | None = None) -> dict[str, Any]:
    ctx = market_context_fields(m)
    price = market_price_fields(m)
    d = {
        "id": m.id, "event_id": m.event_id, "slug": m.slug, "question": m.question,
        "question_zh": m.question_zh,
        "option_label": ctx["option_label"],
        "option_label_zh": ctx.get("option_label_zh"),
        "event_title": ctx["event_title"],
        "event_title_zh": ctx.get("event_title_zh"),
        **price,
        "category": m.category, "display_category": _display_category(m),
        "neg_risk": bool(m.neg_risk), "tick_size": m.tick_size,
        "min_order_size": m.min_order_size, "end_date_utc": m.end_date_utc,
        "end_date_beijing": _beijing(m.end_date_utc),
        "rules_text": m.rules_text, "resolution_source": m.resolution_source,
        "fees_enabled": m.fees_enabled, "fee_rate": m.fee_rate, "fee_type": m.fee_type,
        "status": m.status, "resolved_outcome": m.resolved_outcome,
        "updated_at": m.updated_at,
    }
    if tokens is not None:
        d["tokens"] = [{"token_id": t.token_id, "outcome": t.outcome,
                        "outcome_index": t.outcome_index} for t in tokens]
    return d


def _beijing(value: str | None) -> str | None:
    if not value:
        return None
    try:
        dt = parse_iso(value)
        if dt is None:
            return None
        from datetime import timedelta

        bj = dt.astimezone(timezone.utc) + timedelta(hours=8)
        return bj.strftime("%Y-%m-%d %H:%M") + " 北京时间"
    except Exception:  # noqa: BLE001
        return value


# ---------------- 请求模型 ----------------
class PreviewReq(BaseModel):
    book_id: str | None = None
    live_sizing: bool = False
    market_id: str
    token_id: str
    side: str
    price: Any
    size: Any
    order_type: str = "GTC"
    model_probability: Any = None
    market_order: bool = False


class OrderReq(BaseModel):
    book_id: str | None = None
    market_id: str
    token_id: str
    side: str
    price: Any
    size: Any
    order_type: str = "GTC"
    client_order_id: str | None = None
    confirm: bool = False
    expiration_utc: str | None = None
    reconfirm_deviation: bool = False
    model_probability: Any = None
    market_order: bool = False


class ModeSwitchReq(BaseModel):
    mode: str


class UnlockLiveReq(BaseModel):
    scope: str = "MANUAL"
    confirm: bool = False


class KillSwitchReq(BaseModel):
    engaged: bool
    reason: str | None = None


class AlertsReadReq(BaseModel):
    pass


class PredictionReq(BaseModel):
    market_id: str
    roles: list[str] | None = None
    manual: bool = True


class RedemptionStatusReq(BaseModel):
    status: str
    tx_hash: str | None = None
    amount_received: Any = None
    fee: Any = "0"


class ReferenceRefreshReq(BaseModel):
    address: str | None = None


class SmartMoneyRefreshReq(BaseModel):
    wallets: list[str] | None = None
    condition_id: str | None = None
    discover_limit: int = 50
    refresh_found: bool = True
    max_refresh: int = 3


class FollowBacktestReq(BaseModel):
    follow_delay_sec: int | None = None


class ScanRunReq(BaseModel):
    top_n: int | None = None
    enrich_llm: bool = False
    manual: bool = True
    market_ids: list[str] | None = None


class AiAuthorizeReq(BaseModel):
    budget_cap: Any = "10"
    max_loss_cap: Any = "3"
    days: int = 7
    max_order_usd: Any | None = None
    max_market_usd: Any | None = None
    max_event_usd: Any | None = None
    min_target_edge: Any | None = None


class AiRunReq(BaseModel):
    market_ids: list[str] | None = None


class BacktestReq(BaseModel):
    strategy_id: str
    strategy_version: str | None = None
    params: dict[str, Any] | None = None


class ConditionalCreateReq(BaseModel):
    book_id: str | None = None
    market_id: str
    token_id: str
    type: str
    size: Any
    trigger_price: Any = None
    slippage_cap: Any = None


class ProtectiveOrderReq(BaseModel):
    book_id: str | None = None
    market_id: str
    token_id: str
    price: Any
    size: Any


class DailySummaryReq(BaseModel):
    book_id: str | None = None


# ---------------- 应用 ----------------
# 设置接口对这些键做类型/范围校验：越界的值（如 backup_hour_utc=24）会被存进库，
# 下次启动注册调度任务时直接抛异常导致服务起不来。
_SETTING_BOOL_KEYS = {"backup_enabled"}
_SETTING_INT_RANGES: dict[str, tuple[int, int | None]] = {
    "backup_hour_utc": (0, 23),
    "backup_minute_utc": (0, 59),
    "backup_keep_count": (1, None),
    "retention_days": (0, None),
    "job_runs_retention_days": (0, None),
    "job_runs_failed_retention_days": (0, None),
}


def create_app(settings: Settings | None = None, *, clock: Clock | None = None,
               public: PolymarketPublicClient | None = None,
               clob_factory: Callable[[Settings], Any] | None = None,
               llm_factory: Callable[[str, str], Any] | None = None,
               run_migrations: bool = True, enable_scheduler: bool | None = None,
               project_root: Path | None = None) -> FastAPI:
    settings = settings or get_settings()
    if clob_factory is None:
        from app.adapters.polymarket_clob import PolymarketClobAdapter

        clob_factory = PolymarketClobAdapter
    ctx = bootstrap(settings, clock=clock, public=public, clob_factory=clob_factory,
                    llm_factory=llm_factory, run_migrations=run_migrations,
                    project_root=project_root)
    scheduler_on = settings.scheduler_enabled if enable_scheduler is None else enable_scheduler
    ai_write_lock = Lock()
    scan_write_lock = Lock()

    @contextmanager
    def ai_write(session: Session):
        if not ai_write_lock.acquire(blocking=False):
            raise Conflict("AI 模拟盘已有操作在运行，请稍后再试")
        try:
            yield
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            ai_write_lock.release()

    def exchange_positions_for_reconcile() -> list:
        from app.services.reconciliation import exchange_positions_from_public

        funder = (ctx.settings.poly_funder_address or "").strip()
        if ctx.public is None or not funder:
            return []
        try:
            raw = ctx.public.get_positions(funder)
        except Exception as exc:  # noqa: BLE001
            raise ExchangeError(f"读取真实持仓失败: {exc}") from exc
        return exchange_positions_from_public(raw)

    def _start_scheduler() -> None:
        if not scheduler_on:
            return
        from apscheduler.schedulers.background import BackgroundScheduler

        # 获取单实例锁：失败 fast fail
        with ctx.new_session() as s:
            lock_svc = SchedulerLockService(s, ctx.clock, ttl_sec=settings.scheduler_lock_ttl_sec)
            try:
                lock_svc.acquire()
            except LockHeldError as exc:
                ctx.scheduler_lock_error = str(exc)
                raise RuntimeError(str(exc)) from exc
            ctx.lock_service = lock_svc
            s.commit()
        ctx.runtime.scheduler_running = True
        ctx.runtime.last_heartbeat_at = ctx.clock.now()
        sched = BackgroundScheduler(timezone="UTC")
        ctx.scheduler = sched

        def heartbeat_job() -> None:
            with ctx.new_session() as s:
                try:
                    cfg = ctx.config(s)
                    from app.services.reports import HeartbeatService

                    HeartbeatService(s, cfg, ctx.clock).check_heartbeat(
                        ctx.runtime.last_heartbeat_at, ctx.clock.now())
                    SchedulerLockService(s, ctx.clock, ttl_sec=settings.scheduler_lock_ttl_sec,
                                         owner_id=ctx.lock_service.owner_id).heartbeat()
                    ctx.runtime.last_heartbeat_at = ctx.clock.now()
                    s.commit()
                except Exception as exc:  # noqa: BLE001
                    logger.error("heartbeat failed: %s", exc)

        def conditional_job() -> None:
            with ctx.new_session() as s:
                try:
                    cfg = ctx.config(s)
                    ms = MarketService(s, ctx.public, ctx.clock)
                    orders = OrderService(s, settings, ctx.runtime, cfg, ms, ctx.clock, ctx.clob_factory)
                    from app.services.conditional import (
                        ConditionalOrderService, run_conditional_cycle,
                    )

                    svc = ConditionalOrderService(s, settings, ctx.runtime, cfg, ms, ctx.clock,
                                                  order_service=orders)
                    # 没有活跃条件单时不写 job_runs（判断在 record_job 之前）
                    run_conditional_cycle(s, cfg, ctx.clock, svc)
                    s.commit()
                except Exception as exc:  # noqa: BLE001
                    s.commit()  # 保留 job_runs 失败记录与告警
                    logger.warning("conditional job failed: %s", exc)

        def retention_job() -> None:
            """按保留天数清理 job_runs 与行情/盘口快照（03 §2.8）。不触碰资金与审计表。

            调度每 30 分钟检查一次：最近一次计划时刻（备份后 30 分钟）之后还没有
            成功运行记录就执行；进程停机错过的计划会在下次检查时补跑。
            """
            from app.services.maintenance import RetentionService, retention_due, retention_schedule
            from app.services.reports import HeartbeatService

            with ctx.new_session() as s:
                try:
                    cfg = ctx.config(s)
                    hour, minute = retention_schedule(cfg.get_int("backup_hour_utc"),
                                                      cfg.get_int("backup_minute_utc"))
                    if not retention_due(s, ctx.clock.now(), hour, minute):
                        return

                    def _run() -> dict[str, int]:
                        stats = RetentionService(s, cfg, ctx.clock).run_once()
                        if any(stats.values()):
                            logger.info("retention pruned: %s", stats)
                        return stats

                    HeartbeatService(s, cfg, ctx.clock).record_job("retention", _run)
                    s.commit()
                except Exception as exc:  # noqa: BLE001
                    s.commit()  # 保留 job_runs 失败记录
                    logger.warning("retention job failed: %s", exc)

        def backup_job() -> None:
            """每日 SQLite 在线备份到 /data/backups，按保留份数轮转。失败只告警。

            调度每 30 分钟检查一次：最近一次计划时刻之后还没有备份文件就执行（并补跑
            停机期间错过的计划），已有则跳过。
            """
            from app.services.maintenance import BackupService, backup_due
            from app.services.audit import AuditService

            with ctx.new_session() as s:
                try:
                    cfg = ctx.config(s)
                    enabled = cfg.get_bool("backup_enabled")
                    hour = cfg.get_int("backup_hour_utc")
                    minute = cfg.get_int("backup_minute_utc")
                    db_path = Path(settings.db_path)
                    # 容器内 DB_PATH=/data/polymarket.db → 备份到 /data/backups
                    backup_dir = db_path.parent / "backups"
                    if not enabled or not backup_due(backup_dir, ctx.clock.now(), hour, minute):
                        return
                    keep = cfg.get_int("backup_keep_count")
                    svc = BackupService(db_path, backup_dir,
                                        keep=keep, clock=ctx.clock, enabled=enabled)
                    out = svc.run_once()
                    if out.get("ok"):
                        logger.info("backup ok: %s (%s bytes, pruned %s)",
                                    out["path"], out["size_bytes"], out["pruned"])
                    elif not out.get("skipped"):
                        AuditService(s, ctx.clock).alert(
                            "BACKUP_FAILED", "CRITICAL", "数据库备份失败",
                            f"备份未成功：{out.get('error')}。请检查 data/backups 目录与磁盘空间。",
                            dedupe_key=f"backup-failed:{ctx.clock.now().strftime('%Y%m%d')}",
                        )
                        logger.error("backup failed: %s", out.get("error"))
                    s.commit()
                except Exception as exc:  # noqa: BLE001
                    s.rollback()
                    logger.error("backup job failed: %s", exc)
                    # 配置错误等异常也必须落告警，不能只写日志
                    try:
                        AuditService(s, ctx.clock).alert(
                            "BACKUP_FAILED", "CRITICAL", "数据库备份失败",
                            f"备份任务异常：{type(exc).__name__}: {exc}。请检查备份配置与磁盘空间。",
                            dedupe_key=f"backup-failed:{ctx.clock.now().strftime('%Y%m%d')}",
                        )
                        s.commit()
                    except Exception as alert_exc:  # noqa: BLE001
                        s.rollback()
                        logger.error("backup failure alert not saved: %s", alert_exc)

        def daily_summary_job() -> None:
            with ctx.new_session() as s:
                try:
                    cfg = ctx.config(s)
                    from app.services.reports import DailySummaryService, HeartbeatService

                    svc = DailySummaryService(s, cfg, ctx.clock)
                    HeartbeatService(s, cfg, ctx.clock).record_job("daily_summary", svc.send_daily_summary)
                    s.commit()
                except Exception as exc:  # noqa: BLE001
                    s.commit()
                    logger.warning("daily summary job failed: %s", exc)

        def paper_tick_job() -> None:
            with ctx.new_session() as s:
                try:
                    cfg = ctx.config(s)
                    ms = MarketService(s, ctx.public, ctx.clock)
                    svc = OrderService(s, settings, ctx.runtime, cfg, ms, ctx.clock, ctx.clob_factory)
                    svc.process_resting()
                    s.commit()
                except Exception as exc:  # noqa: BLE001
                    s.rollback()
                    logger.exception("paper tick failed: %s", exc)

        def reconcile_job() -> None:
            if ctx.runtime.mode != "LIVE":
                return
            with ctx.new_session() as s:
                try:
                    cfg = ctx.config(s)
                    ms = MarketService(s, ctx.public, ctx.clock)
                    svc = ReconciliationService(s, settings, ctx.runtime, cfg, ctx.clock)
                    adapter = ctx.clob_factory(settings) if ctx.clob_factory else None
                    if adapter is None:
                        return
                    svc.resolve_unknown_via_hash(adapter, book_id=ctx.runtime.live_book_id or "")
                    positions = exchange_positions_for_reconcile()
                    state = svc.build_state_from_adapter(adapter, ctx.runtime.live_book_id or "",
                                                         positions=positions)
                    svc.reconcile_exchange(state, book_id=ctx.runtime.live_book_id or "")
                    s.commit()
                except Exception as exc:  # noqa: BLE001
                    s.rollback()
                    logger.exception("reconcile failed: %s", exc)

        def archive_job() -> None:
            if not settings.archive_enabled:
                return
            with ctx.new_session() as s:
                try:
                    cfg = ctx.config(s)
                    ms = MarketService(s, ctx.public, ctx.clock)
                    ArchiveService(s, settings, ms, cfg, ctx.clock).run_once()
                    s.commit()
                except Exception as exc:  # noqa: BLE001
                    s.rollback()
                    logger.exception("archive failed: %s", exc)

        def translate_job() -> None:
            if not settings.deepseek_api_key:
                return
            with ctx.new_session() as s:
                try:
                    cfg = ctx.config(s)
                    if not cfg.get_bool("auto_translate_enabled"):
                        return
                    from app.services.market import MarketService
                    from app.services.translation import TranslationService

                    # 官方中文事件标题/选项标签补抓（不消耗 LLM）
                    MarketService(s, ctx.public, ctx.clock).backfill_official_zh(limit_events=30)
                    n = cfg.get_int("translate_batch_size")
                    TranslationService(s, settings, ctx.clock, config=cfg).translate_pending(
                        limit=n, batch_size=n)
                    s.commit()
                except Exception as exc:  # noqa: BLE001
                    s.rollback()
                    logger.warning("translate job failed: %s", exc)

        def ai_exit_watch_job() -> None:
            from app.services.reports import HeartbeatService

            if not ai_write_lock.acquire(blocking=False):
                return  # 已有手动操作；下一轮再查，不占用请求线程
            try:
                with ctx.new_session() as s:
                    cfg = ctx.config(s)
                    if not cfg.get_bool("ai_exit_watch_enabled"):
                        return

                    def check(books) -> dict[str, Any]:
                        # 出错时撤回本轮账本变更，但保留失败记录。
                        with s.begin_nested():
                            actions = ai_trading_svc(s, ctx).process_all_exits(books)
                            waits = Counter(a["reason"] for a in actions if a["action"] == "WAIT")
                        return {"wait_reasons": dict(waits), "exit_count": len(actions) - sum(waits.values())}

                    # 外部盘口可能很慢，必须在写入 RUNNING 记录之前取完。
                    try:
                        books = ai_trading_svc(s, ctx).prepare_exit_books()
                    except Exception as exc:
                        def run_check(error=exc):
                            raise error
                    else:
                        def run_check():
                            return check(books)

                    try:
                        HeartbeatService(s, cfg, ctx.clock).record_job("ai_exit_watch", run_check)
                    except Exception:
                        logger.exception("AI PAPER exit check failed")
                    s.commit()
            finally:
                ai_write_lock.release()

        def settlement_job() -> None:
            # 基础结算也会关闭 AI PAPER 仓位，与 AI 退出共用写锁。
            if not ai_write_lock.acquire(blocking=False):
                return
            try:
                settle_positions()
            finally:
                ai_write_lock.release()

        def settle_positions() -> None:
            with ctx.new_session() as s:
                try:
                    cfg = ctx.config(s)
                    ms = MarketService(s, ctx.public, ctx.clock)
                    from app.services.calendar_service import CalendarService
                    from app.services.settlement import SettlementService

                    # 已过 end_date 的 OPEN 市场标记为 EXPIRED，避免过期不可交易的盘口继续出现在列表里
                    ms.expire_ended_markets()
                    SettlementService(s, settings, ctx.runtime, cfg, ms, ctx.clock).run_settlements()
                    CalendarService(s, cfg, ctx.clock).generate_expiry_alerts()
                    s.commit()
                except Exception as exc:  # noqa: BLE001
                    s.rollback()
                    logger.warning("settlement job failed: %s", exc)

        def prediction_score_job() -> None:
            with ctx.new_session() as s:
                try:
                    from app.services.calibration import CalibrationService
                    from app.services.settlement import SettlementService

                    cfg = ctx.config(s)
                    ms = MarketService(s, ctx.public, ctx.clock)
                    # 先补查仍待结算预测对应市场的结算结果，再评分
                    try:
                        SettlementService(s, settings, ctx.runtime, cfg, ms, ctx.clock).refresh_prediction_markets()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("prediction resolution refresh failed: %s", exc)
                    CalibrationService(s, cfg, ctx.clock).score_predictions()
                    s.commit()
                except Exception as exc:  # noqa: BLE001
                    s.rollback()
                    logger.warning("prediction score job failed: %s", exc)

        with ctx.new_session() as s:
            _cfg0 = ctx.config(s)
            cond_interval = _cfg0.get_int("conditional_check_interval_sec")
            ds_hour = _cfg0.get_int("daily_summary_hour_utc")
            ds_minute = _cfg0.get_int("daily_summary_minute_utc")
            _ai_watch_interval = _cfg0.get_int("ai_exit_watch_interval_sec")
        sched.add_job(heartbeat_job, "interval", seconds=settings.scheduler_heartbeat_sec,
                      id="heartbeat", max_instances=1)
        sched.add_job(conditional_job, "interval", seconds=max(cond_interval, 1),
                      id="conditional", max_instances=1)
        sched.add_job(daily_summary_job, "cron", hour=ds_hour, minute=ds_minute,
                      id="daily_summary", max_instances=1)
        sched.add_job(translate_job, "interval", seconds=120, id="translate", max_instances=1)
        sched.add_job(settlement_job, "interval", seconds=300, id="settlement", max_instances=1)
        sched.add_job(prediction_score_job, "interval", seconds=3600, id="prediction_score",
                      max_instances=1)
        sched.add_job(paper_tick_job, "interval", seconds=5, id="paper_tick", max_instances=1)
        sched.add_job(ai_exit_watch_job, "interval", seconds=max(_ai_watch_interval, 1),
                      id="ai_exit_watch", max_instances=1, coalesce=True)
        sched.add_job(reconcile_job, "interval", seconds=_reconcile_interval(ctx), id="reconcile",
                      max_instances=1)
        sched.add_job(archive_job, "interval", seconds=300, id="archive", max_instances=1)
        # 备份/保留期清理用“周期检查 + 到期判断”而不是一次性 cron：内存 JobStore
        # 的 cron 在进程停机时会静默错过计划且不会补跑；周期检查每 30 分钟看一次
        # 最近计划时刻是否已有成功记录，没有就执行，因此启动后会立即补跑错过的计划。
        sched.add_job(retention_job, "interval", seconds=1800, id="retention",
                      max_instances=1, next_run_time=ctx.clock.now())
        sched.add_job(backup_job, "interval", seconds=1800, id="backup",
                      max_instances=1, next_run_time=ctx.clock.now())
        sched.start()

    def _stop_scheduler() -> None:
        if ctx.scheduler is not None:
            try:
                ctx.scheduler.shutdown(wait=False)
            except Exception:  # noqa: BLE001
                pass
        ctx.runtime.scheduler_running = False
        if ctx.lock_service is not None:
            try:
                with ctx.new_session() as s:
                    SchedulerLockService(s, ctx.clock, owner_id=ctx.lock_service.owner_id).release()
                    s.commit()
            except Exception:  # noqa: BLE001
                pass

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _start_scheduler()
        try:
            yield
        finally:
            _stop_scheduler()

    app = FastAPI(title="Polymarket 交易预测程序", version="0.1.0", lifespan=lifespan)
    app.state.ctx = ctx
    app.state.scheduler_enabled = scheduler_on

    @app.exception_handler(AppError)
    async def app_error_handler(_request: Request, exc: AppError):
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
        )

    @app.exception_handler(Exception)
    async def unhandled_handler(_request: Request, exc: Exception):
        logger.exception("unhandled error: %s", exc)
        return JSONResponse(
            status_code=500,
            content={"error": {"code": "INTERNAL_ERROR", "message": type(exc).__name__, "details": {}}},
        )

    def get_ctx(request: Request) -> AppContext:
        return request.app.state.ctx

    def db(ctx: AppContext = Depends(get_ctx)):
        s = ctx.new_session()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    def require_token(request: Request, ctx: AppContext = Depends(get_ctx)) -> None:
        expected = ctx.settings.ui_access_token
        got = request.headers.get("X-Access-Token", "")
        if not expected or got != expected:
            raise Unauthorized("缺少或错误的 X-Access-Token")

    def svc(session: Session, ctx: AppContext):
        cfg = ctx.config(session)
        markets = MarketService(session, ctx.public, ctx.clock)
        orders = OrderService(session, ctx.settings, ctx.runtime, cfg, markets, ctx.clock,
                              ctx.clob_factory)
        account = AccountService(session, ctx.settings, ctx.runtime, cfg, ctx.public, ctx.clock)
        ledger = CashLedgerService(session, ctx.clock)
        positions = PositionService(session, ctx.clock)
        audit = AuditService(session, ctx.clock)
        return cfg, markets, orders, account, ledger, positions, audit

    def default_book(ctx: AppContext, session: Session, book_id: str | None) -> str:
        if book_id:
            return book_id
        if ctx.runtime.mode == "PAPER" and ctx.runtime.paper_book_id:
            return ctx.runtime.paper_book_id
        if ctx.runtime.mode == "LIVE" and ctx.runtime.live_book_id:
            return ctx.runtime.live_book_id
        if ctx.runtime.paper_book_id:
            return ctx.runtime.paper_book_id
        cfg, _m, _o, account, *_ = svc(session, ctx)
        return account.ensure_paper_book().id

    # ---------------- 健康 / 账户 ----------------
    @app.get("/api/health")
    def health(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        lock = ctx.lock_service
        now = ctx.clock.now()
        hb = ctx.runtime.last_heartbeat_at
        return ok({
            "status": "ok" if (not ctx.runtime.kill_switch_engaged) else "frozen",
            "time_utc": iso(now),
            "trading_mode": ctx.runtime.mode,
            "live_scope": ctx.runtime.live_scope,
            "kill_switch_engaged": ctx.runtime.kill_switch_engaged,
            "allow_live_trading": ctx.settings.allow_live_trading,
            "a09_verified": bool(ctx.settings.a09_verified and ctx.runtime.a09_verified),
            "recon_status": ctx.runtime.recon_status,
            "last_reconciled_at": iso(ctx.runtime.last_reconciled_at),
            "scheduler_running": bool(ctx.runtime.scheduler_running),
            "heartbeat_age_sec": (now - hb).total_seconds() if hb else None,
            "paper_book_id": ctx.runtime.paper_book_id,
            "live_book_id": ctx.runtime.live_book_id,
        })

    def live_wallet(ctx: AppContext, session: Session, *, force: bool = False) -> dict[str, Any]:
        from app.adapters.polymarket_clob import PolymarketClobAdapter
        from app.services.live_wallet import LiveWalletService

        cfg = ctx.config(session)
        ttl = cfg.get_int("live_account_cache_sec")
        factory = ctx.clob_factory or PolymarketClobAdapter
        return LiveWalletService(session, ctx.settings, ctx.public, factory, ctx.clock,
                                 cache=ctx.live_cache, cache_ttl_sec=ttl).snapshot(force=force)

    @app.get("/api/account")
    def account_overview(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                         book_id: str | None = None):
        _cfg, _m, _o, account, *_ = svc(session, ctx)
        bid = default_book(ctx, session, book_id)
        data = account.overview(bid)
        data["live_wallet"] = live_wallet(ctx, session)
        return ok(data)

    @app.get("/api/account/live")
    def account_live(refresh: bool = False, ctx: AppContext = Depends(get_ctx),
                     session: Session = Depends(db)):
        return ok(live_wallet(ctx, session, force=refresh))

    @app.get("/api/account/live/position-check")
    def position_check(token_id: str | None = None, ctx: AppContext = Depends(get_ctx),
                       session: Session = Depends(db), _: None = Depends(require_token)):
        from concurrent.futures import ThreadPoolExecutor

        from app.models import ConditionalOrder
        from app.services.position_check import check_position

        funder = ctx.settings.poly_funder_address
        if not funder or ctx.public is None:
            return ok({"positions": [], "available": False})
        try:
            positions = ctx.public.get_positions(funder)
        except Exception as exc:
            raise ExchangeError("无法获取最新持仓，请稍后重试") from exc
        if token_id is not None:
            positions = [p for p in positions if str(p.get("token_id")) == token_id]
        cfg = ctx.config(session)
        markets = MarketService(session, clock=ctx.clock)
        rows = []
        targets = session.execute(
            select(ConditionalOrder.token_id, ConditionalOrder.trigger_price)
            .join(TradingBook, TradingBook.id == ConditionalOrder.book_id)
            .where(TradingBook.mode == "LIVE", TradingBook.is_active == 1,
                   ConditionalOrder.type == "TAKE_PROFIT",
                   ConditionalOrder.status.in_(("ACTIVE", "TRIGGERED")))
        )
        take_profits = {}
        for tok, raw in targets:
            if raw is not None:
                price = D(raw)
                take_profits[tok] = min(take_profits.get(tok, price), price)

        def get_book(tok):
            # 经过代理并发拉盘口偶发失败/过期：重试几次并在最后返回最近一次结果，避免把一次网络抖动误报为「暂不能判断」
            last = None
            for _attempt in range(3):
                try:
                    last = ctx.public.get_book(tok)
                    if last is not None and str(getattr(last, "source", "LIVE") or "LIVE").upper() == "LIVE":
                        return last, ctx.clock.now()
                except Exception:  # noqa: BLE001
                    pass
            return last, ctx.clock.now()

        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = {}
            for p in positions:
                tok = str(p.get("token_id") or "")
                if tok and tok not in pending and p.get("redeemable") is not True:
                    pending[tok] = pool.submit(get_book, tok)
            for p in positions:
                tok = str(p.get("token_id") or "")
                market = markets.get(str(p.get("condition_id") or ""))
                book, checked_at = pending[tok].result() if tok in pending else (None, ctx.clock.now())
                row = check_position(p, book, cfg, checked_at,
                                     fee_rate=market.fee_rate if market else None,
                                     min_size=market.min_order_size if market else None,
                                     take_profit=take_profits.get(tok))
                if market and market.question_zh:
                    row["title"] = market.question_zh
                rows.append(row)
        priority = {"STOP_LOSS": 0, "PROFIT_REVIEW": 1, "UNAVAILABLE": 2, "REDEEMABLE": 3}
        rows.sort(key=lambda r: priority.get(r["status"], 4))
        return ok({"available": True, "positions": rows})

    @app.get("/api/cash")
    def cash_summary(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                     book_id: str | None = None):
        bid = default_book(ctx, session, book_id)
        ledger = CashLedgerService(session, ctx.clock)
        return ok({
            "book_id": bid,
            "cash_balance": money_str(ledger.cash_balance(bid)),
            "reserved_cash": money_str(ledger.reserved_cash(bid)),
            "available_cash": money_str(ledger.available_cash(bid)),
            "total_equity": money_str(ledger.total_equity(bid)),
        })

    @app.get("/api/cash/ledger")
    def cash_ledger(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                    book_id: str | None = None, limit: int = 500):
        bid = default_book(ctx, session, book_id)
        rows = CashLedgerService(session, ctx.clock).ledger_rows(bid, limit)
        return ok([
            {"seq": r.seq, "id": r.id, "entry_type": r.entry_type, "amount": r.amount,
             "balance_after": r.balance_after, "ref_type": r.ref_type, "ref_id": r.ref_id,
             "note": r.note, "created_at": r.created_at}
            for r in rows
        ])

    # ---------------- AI 自动交易（Phase 6 首版：PAPER） ----------------
    def ai_trading_svc(session: Session, ctx: AppContext):
        from app.services.ai_trading import AiTradingService

        cfg = ctx.config(session)
        markets = MarketService(session, ctx.public, ctx.clock)
        return AiTradingService(session, ctx.settings, cfg, markets, ctx.clock,
                                llm_factory=ctx.llm_factory)

    def ai_overview(svc, ctx: AppContext) -> dict[str, Any]:
        out = svc.overview()
        enabled = svc.config.get_bool("ai_exit_watch_enabled")
        job = ctx.scheduler.get_job("ai_exit_watch") if ctx.scheduler else None
        last = svc.session.scalar(select(JobRun).where(JobRun.job_name == "ai_exit_watch")
                                  .order_by(JobRun.started_at.desc(), JobRun.id.desc()).limit(1))
        stats = json.loads(last.stats_json) if last and last.stats_json else {}
        out["exit_watch"] = {
            "status": "DISABLED" if not enabled else (
                "ENABLED" if job and ctx.runtime.scheduler_running and ctx.scheduler.state == 1
                else "UNAVAILABLE"),
            "interval_sec": int(job.trigger.interval.total_seconds()) if job else None,
            "last_run": {"finished_at": last.finished_at, "status": last.status,
                         "error": "退出检查出错，本轮变更已撤回" if last.status == "FAILED" else None,
                         "wait_reasons": stats.get("wait_reasons", {})} if last else None,
        }
        return out

    @app.get("/api/ai-trading")
    def ai_trading_overview(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        return ok(ai_overview(ai_trading_svc(session, ctx), ctx))

    @app.delete("/api/ai-trading/judgments")
    @app.delete("/api/ai-trading/judgments/{market_id}")
    def clear_ai_judgments(market_id: str | None = None, ctx: AppContext = Depends(get_ctx),
                           session: Session = Depends(db), _: None = Depends(require_token)):
        with ai_write(session):
            svc = ai_trading_svc(session, ctx)
            count = svc.clear_history("judgments", market_id)
            return ok({**ai_overview(svc, ctx), "deleted": count})

    @app.delete("/api/ai-trading/decisions")
    def clear_ai_decisions(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                          _: None = Depends(require_token)):
        with ai_write(session):
            svc = ai_trading_svc(session, ctx)
            count = svc.clear_history("decisions")
            return ok({**ai_overview(svc, ctx), "deleted": count})

    @app.post("/api/ai-trading/authorize")
    def ai_trading_authorize(req: AiAuthorizeReq, ctx: AppContext = Depends(get_ctx),
                             session: Session = Depends(db), _: None = Depends(require_token)):
        svc = ai_trading_svc(session, ctx)
        overrides = {k: getattr(req, k) for k in
                     ("max_order_usd", "max_market_usd", "max_event_usd", "min_target_edge")
                     if getattr(req, k) is not None}
        with ai_write(session):
            svc.authorize(budget_cap=req.budget_cap, max_loss_cap=req.max_loss_cap,
                          days=req.days, overrides=overrides)
            return ok(ai_overview(svc, ctx))

    @app.post("/api/ai-trading/pause")
    def ai_trading_pause(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                         _: None = Depends(require_token)):
        svc = ai_trading_svc(session, ctx)
        with ai_write(session):
            svc.pause()
            return ok(ai_overview(svc, ctx))

    @app.post("/api/ai-trading/resume")
    def ai_trading_resume(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                          _: None = Depends(require_token)):
        svc = ai_trading_svc(session, ctx)
        with ai_write(session):
            svc.resume()
            return ok(ai_overview(svc, ctx))

    @app.post("/api/ai-trading/exits")
    def ai_trading_exits(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                         _: None = Depends(require_token)):
        svc = ai_trading_svc(session, ctx)
        with ai_write(session):
            exits = svc.process_all_exits()
            out = ai_overview(svc, ctx)
            out["exits"] = exits
            return ok(out)

    @app.post("/api/ai-trading/run")
    def ai_trading_run(req: AiRunReq | None = None, ctx: AppContext = Depends(get_ctx),
                       session: Session = Depends(db), _: None = Depends(require_token)):
        req = req or AiRunReq()
        svc = ai_trading_svc(session, ctx)
        with ai_write(session):
            summary = svc.run_cycle(market_ids=req.market_ids)
            out = ai_overview(svc, ctx)
            out["last_cycle"] = summary
            return ok(out)

    # ---------------- 市场 ----------------
    @app.get("/api/markets")
    def list_markets(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                     q: str | None = None, status: str | None = "OPEN", limit: int = 100,
                     refresh: bool = False, refresh_limit: int | None = None,
                     view: str | None = None):
        cfg, markets, *_ = svc(session, ctx)
        max_list = cfg.get_int("market_list_limit")
        limit = max(min(limit, max_list), 1)
        new_only = (view or "").strip().lower() == "new"
        if refresh:
            try:
                if new_only:
                    markets.refresh_new_from_public(limit=refresh_limit)
                else:
                    n = refresh_limit if refresh_limit is not None else cfg.get_int("market_refresh_default_limit")
                    markets.refresh_from_public(limit=max(min(n, max_list), 1), sort_by_volume=True)
            except Exception as exc:  # noqa: BLE001
                raise ExchangeError(f"刷新市场失败: {exc}") from exc
        rows = markets.list_markets(query=q, status=status or None, limit=limit, new_only=new_only)
        return ok([market_dict(m) for m in rows])

    @app.get("/api/market-groups")
    def list_market_groups(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                           q: str | None = None, status: str | None = "OPEN", limit: int = 50,
                           refresh: bool = False, refresh_limit: int | None = None,
                           view: str | None = None):
        cfg, markets, *_ = svc(session, ctx)
        limit = max(min(limit, max(cfg.get_int("market_list_limit"), 1)), 1)
        new_only = (view or "").strip().lower() == "new"
        if refresh:
            try:
                if new_only:
                    markets.refresh_new_from_public(limit=refresh_limit)
                else:
                    n = refresh_limit if refresh_limit is not None else cfg.get_int("market_refresh_default_limit")
                    markets.refresh_from_public(limit=max(min(n, cfg.get_int("market_list_limit")), 1),
                                                sort_by_volume=True)
            except Exception as exc:  # noqa: BLE001
                raise ExchangeError(f"刷新市场失败: {exc}") from exc
        groups = markets.list_market_groups(query=q, status=status or None, limit=limit,
                                            new_only=new_only)
        return ok(groups)

    @app.get("/api/markets/search_remote")
    def search_remote_markets(q: str, limit: int = 20, ctx: AppContext = Depends(get_ctx),
                              session: Session = Depends(db)):
        _cfg, markets, *_ = svc(session, ctx)
        try:
            found = markets.search_remote(q, limit=max(min(limit, 50), 1))
        except Exception as exc:  # noqa: BLE001
            raise ExchangeError(f"在线搜索失败: {exc}") from exc
        out = []
        for m in found:
            d = market_dict(m)
            d["tokens"] = [{"token_id": t.token_id, "outcome": t.outcome} for t in markets.tokens(m.id)]
            out.append(d)
        return ok({"upserted": len(out), "markets": out})

    @app.post("/api/markets/translate")
    def translate_markets(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                          _: None = Depends(require_token), limit: int | None = None):
        from app.services.translation import TranslationService

        cfg = ctx.config(session)
        # 先用 Gamma 官方中文版补齐事件标题/选项标签（不消耗 LLM token），再用 LLM 兜底翻问题标题
        _cfg2, markets, *_ = svc(session, ctx)
        zh_stats = markets.backfill_official_zh(limit_events=30)
        session.commit()
        translation = TranslationService(session, ctx.settings, ctx.clock, config=cfg)
        n = limit if limit is not None else cfg.get_int("translate_batch_size")
        stats = translation.translate_pending(limit=n, batch_size=n)
        stats["official_zh"] = zh_stats
        return ok(stats)

    @app.get("/api/markets/{market_id}")
    def get_market(market_id: str, ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        _cfg, markets, *_ = svc(session, ctx)
        m = markets.get(market_id)
        if m is None:
            raise NotFound(f"market 不存在: {market_id}")
        return ok(market_dict(m, markets.tokens(m.id)))

    @app.get("/api/markets/{market_id}/book")
    def get_market_book(market_id: str, token_id: str | None = None,
                        ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        _cfg, markets, *_ = svc(session, ctx)
        m = markets.get(market_id)
        if m is None:
            raise NotFound(f"market 不存在: {market_id}")
        tokens = markets.tokens(m.id)
        if not tokens:
            raise NotFound("市场无 token")
        tid = token_id or tokens[0].token_id
        book = markets.book(tid)
        if book is None:
            raise ExchangeError("盘口不可用")
        return ok({
            "token_id": tid, "ts_ms": book.ts_ms, "source": book.source,
            "bids": [{"price": money_str(b.price), "size": money_str(b.size)} for b in book.bids],
            "asks": [{"price": money_str(a.price), "size": money_str(a.size)} for a in book.asks],
            "best_bid": money_str(book.best_bid) if book.best_bid is not None else None,
            "best_ask": money_str(book.best_ask) if book.best_ask is not None else None,
            "spread": money_str(book.spread) if book.spread is not None else None,
        })

    @app.get("/api/markets/{market_id}/history")
    def get_market_history(market_id: str, token_id: str | None = None, interval: str = "1d",
                           fidelity: int = 10, ctx: AppContext = Depends(get_ctx),
                           session: Session = Depends(db)):
        _cfg, markets, *_ = svc(session, ctx)
        m = markets.get(market_id)
        if m is None:
            raise NotFound(f"market 不存在: {market_id}")
        tokens = markets.tokens(m.id)
        if not tokens:
            raise NotFound("市场无 token")
        tid = token_id or tokens[0].token_id
        if ctx.public is None:
            raise ExchangeError("公共客户端未配置")
        return ok(ctx.public.get_prices_history(tid, interval=interval, fidelity=fidelity))

    # ---------------- 订单 ----------------
    @app.post("/api/orders/preview")
    def preview_order(req: PreviewReq, ctx: AppContext = Depends(get_ctx),
                      session: Session = Depends(db)):
        _cfg, _markets, orders, *_ = svc(session, ctx)
        if req.live_sizing:
            if ctx.runtime.mode != "LIVE" or not ctx.runtime.live_book_id:
                raise Conflict("真实交易未解锁，不能使用模拟账本替代真实余额")
            bid = ctx.runtime.live_book_id
        else:
            bid = default_book(ctx, session, req.book_id)
        return ok(orders.preview(
            book_id=bid, market_id=req.market_id, token_id=req.token_id, side=req.side,
            price=req.price, size=req.size, order_type=req.order_type,
            model_probability=req.model_probability, market_order=req.market_order,
        ))

    @app.post("/api/orders")
    def create_order(req: OrderReq, ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                     _: None = Depends(require_token)):
        _cfg, _markets, orders, *_ = svc(session, ctx)
        bid = default_book(ctx, session, req.book_id)
        order = orders.submit(
            book_id=bid, market_id=req.market_id, token_id=req.token_id, side=req.side,
            price=req.price, size=req.size, order_type=req.order_type,
            client_order_id=req.client_order_id, confirm=req.confirm,
            expiration_utc=req.expiration_utc, reconfirm_deviation=req.reconfirm_deviation,
            model_probability=req.model_probability, market_order=req.market_order,
        )
        return ok(order_dict(order))

    @app.get("/api/orders")
    def list_orders(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                    book_id: str | None = None, status: str | None = None, limit: int = 200):
        stmt = select(Order).order_by(Order.created_at.desc()).limit(history_limit(limit))
        if book_id:
            stmt = stmt.where(Order.book_id == book_id)
        if status:
            stmt = stmt.where(Order.status == status)
        rows = session.scalars(stmt).all()
        return ok([order_dict(o) for o in rows])

    @app.delete("/api/orders/{order_id}")
    def cancel_order(order_id: str, ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                     _: None = Depends(require_token)):
        _cfg, _m, orders, *_ = svc(session, ctx)
        return ok(order_dict(orders.cancel(order_id, actor="ui")))

    @app.delete("/api/orders")
    def cancel_all_orders(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                          book_id: str | None = None, _: None = Depends(require_token)):
        _cfg, _m, orders, *_ = svc(session, ctx)
        bid = default_book(ctx, session, book_id)
        out = orders.cancel_all(book_id=bid, actor="ui")
        return ok([order_dict(o) for o in out])

    @app.get("/api/orders/{order_id}/events")
    def order_events(order_id: str, ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        from app.models import OrderEvent

        rows = session.scalars(
            select(OrderEvent).where(OrderEvent.order_id == order_id).order_by(OrderEvent.created_at)
        ).all()
        return ok([{"id": e.id, "from_status": e.from_status, "to_status": e.to_status,
                    "reason": e.reason, "created_at": e.created_at} for e in rows])

    # ---------------- 成交 / 持仓 / 赎回 ----------------
    @app.get("/api/trades")
    def list_trades(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                    book_id: str | None = None, limit: int = 200):
        stmt = select(Trade).order_by(Trade.traded_at.desc()).limit(history_limit(limit))
        if book_id:
            stmt = stmt.where(Trade.book_id == book_id)
        return ok([trade_dict(t) for t in session.scalars(stmt).all()])

    @app.get("/api/positions")
    def list_positions(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                       book_id: str | None = None):
        bid = default_book(ctx, session, book_id)
        rows = session.scalars(select(Position).where(Position.book_id == bid)).all()
        return ok([{
            "book_id": p.book_id, "token_id": p.token_id, "market_id": p.market_id,
            "outcome": p.outcome, "qty": p.qty, "avg_cost": p.avg_cost,
            "cost_basis_total": p.cost_basis_total, "market_price": p.market_price,
            "unrealized_pnl": p.unrealized_pnl, "updated_at": p.updated_at,
        } for p in rows if D(p.qty) > 0])

    @app.get("/api/redemptions")
    def list_redemptions(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        rows = session.scalars(select(Redemption).order_by(Redemption.detected_at.desc())).all()
        return ok([{
            "id": r.id, "market_id": r.market_id, "token_id": r.token_id, "qty": r.qty,
            "status": r.status, "tx_hash": r.tx_hash, "amount_received": r.amount_received,
            "detected_at": r.detected_at, "updated_at": r.updated_at,
        } for r in rows])

    # ---------------- 模式 / 解锁 / 总开关 ----------------
    @app.post("/api/mode/switch")
    def switch_mode(req: ModeSwitchReq, ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                    _: None = Depends(require_token)):
        if req.mode not in ("PAPER", "READ_ONLY"):
            raise InvalidOrder("mode 只允许 PAPER 或 READ_ONLY（LIVE 请用 unlock-live）")
        cfg, markets, orders, account, *_led, audit = svc(session, ctx)
        if req.mode == "PAPER":
            book = account.ensure_paper_book()
            ctx.runtime.paper_book_id = book.id
            ctx.runtime.mode = "PAPER"
            ctx.runtime.live_scope = None
            audit.log("MODE_SWITCH", actor="ui", details={"mode": "PAPER", "book_id": book.id})
        else:
            prev = ctx.runtime.mode
            ctx.runtime.reset_live()
            audit.log("MODE_SWITCH", actor="ui", details={"mode": "READ_ONLY", "previous": prev})
        return ok({"trading_mode": ctx.runtime.mode})

    @app.post("/api/mode/unlock-live")
    def unlock_live(req: UnlockLiveReq, ctx: AppContext = Depends(get_ctx),
                    session: Session = Depends(db), _: None = Depends(require_token)):
        cfg, markets, orders, account, *_rest, audit = svc(session, ctx)
        if not req.confirm:
            raise LiveLockedError("需要 confirm=true")
        if req.scope not in ("MANUAL", "AUTOMATED"):
            raise InvalidOrder("scope 只能是 MANUAL 或 AUTOMATED")
        if not ctx.settings.allow_live_trading:
            raise LiveLockedError("ALLOW_LIVE_TRADING 未开启")
        if not (ctx.settings.a09_verified and ctx.runtime.a09_verified):
            raise OrderIdentityUnverifiedError("A-09 订单唯一识别未验证，LIVE 禁用")
        if not ctx.settings.live_manual_approval:
            raise LiveLockedError("Phase 0/1 验收与用户批准未确认（LIVE_MANUAL_APPROVAL=false）")
        if req.scope == "AUTOMATED" and not ctx.settings.live_automated_approval:
            raise LiveLockedError("自动化 LIVE 需 Phase 4/5 门槛与人工审核（LIVE_AUTOMATED_APPROVAL=false）")
        book = account.ensure_live_book()
        from app.adapters.polymarket_clob import PolymarketClobAdapter
        from app.services.live_sync import LiveBootstrapService
        from app.services.reconciliation import ReconciliationService

        factory = ctx.clob_factory or PolymarketClobAdapter
        try:
            adapter = factory(ctx.settings)
            LiveBootstrapService(session, ctx.settings, ctx.runtime, cfg, ctx.public,
                                 ctx.clock).bootstrap(book.id, adapter=adapter)
            rec = ReconciliationService(session, ctx.settings, ctx.runtime, cfg, ctx.clock)
            positions = exchange_positions_for_reconcile()
            state = rec.build_state_from_adapter(adapter, book.id, positions=positions)
            report = rec.reconcile_exchange(state, book_id=book.id, actor="ui")
        except Exception as exc:  # noqa: BLE001
            ctx.runtime.reset_live()
            ctx.runtime.recon_status = "UNKNOWN"
            raise ExchangeError(f"真实账户初始化或对账失败：{exc}") from exc
        if report.get("status") != "OK":
            ctx.runtime.reset_live()
            ctx.runtime.recon_status = "UNKNOWN"
            mm = report.get("mismatches") or []
            brief = "、".join(str(m.get("type")) for m in mm[:4]) or "未知不一致"
            raise LiveLockedError(f"真实账户对账不一致，已取消解锁：{brief}")
        ctx.runtime.mode = "LIVE"
        ctx.runtime.live_scope = req.scope
        ctx.runtime.live_book_id = book.id
        audit.log("LIVE_UNLOCKED", actor="ui", details={"scope": req.scope, "book_id": book.id})
        return ok({"trading_mode": "LIVE", "scope": req.scope, "book_id": book.id,
                   "reconcile": report})

    @app.post("/api/mode/lock")
    def lock_mode(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                  _: None = Depends(require_token)):
        cfg, *_r, audit = svc(session, ctx)
        prev = ctx.runtime.mode
        ctx.runtime.reset_live()
        audit.log("LIVE_LOCKED_MANUAL", actor="ui", details={"previous": prev})
        return ok({"trading_mode": ctx.runtime.mode})

    @app.post("/api/kill-switch")
    def kill_switch(req: KillSwitchReq, ctx: AppContext = Depends(get_ctx),
                    session: Session = Depends(db), _: None = Depends(require_token)):
        cfg, *_r, audit = svc(session, ctx)
        engaged = bool(req.engaged)
        # 重复提交相同状态（双击/重试）视为幂等：不重复写审计与风控事件
        if engaged == bool(ctx.runtime.kill_switch_engaged):
            return ok({"kill_switch_engaged": ctx.runtime.kill_switch_engaged, "unchanged": True})
        ctx.runtime.kill_switch_engaged = engaged
        audit.log("KILL_SWITCH_ENGAGED" if engaged else "KILL_SWITCH_RELEASED",
                  actor="ui", details={"reason": req.reason})
        if engaged:
            audit.risk_event("KILL_SWITCH", "CRITICAL", req.reason or "总开关冻结", details={})
        return ok({"kill_switch_engaged": ctx.runtime.kill_switch_engaged})

    # ---------------- 对账 ----------------
    @app.get("/api/reconcile/status")
    def reconcile_status(ctx: AppContext = Depends(get_ctx)):
        return ok({
            "recon_status": ctx.runtime.recon_status,
            "last_reconciled_at": iso(ctx.runtime.last_reconciled_at),
            "consecutive_failures": ctx.runtime.consecutive_failures,
        })

    @app.post("/api/reconcile/run")
    def reconcile_run(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                      _: None = Depends(require_token)):
        if ctx.runtime.mode != "LIVE" or not ctx.runtime.live_book_id:
            raise Conflict("仅 LIVE 模式可执行交易所对账")
        if ctx.clob_factory is None:
            raise ExchangeError("CLOB 适配器未配置")
        cfg, *_ = svc(session, ctx)
        rec = ReconciliationService(session, ctx.settings, ctx.runtime, cfg, ctx.clock)
        adapter = ctx.clob_factory(ctx.settings)
        positions = exchange_positions_for_reconcile()
        resolved = rec.resolve_unknown_via_hash(adapter, book_id=ctx.runtime.live_book_id, actor="ui")
        state = rec.build_state_from_adapter(adapter, ctx.runtime.live_book_id, positions=positions)
        report = rec.reconcile_exchange(state, book_id=ctx.runtime.live_book_id, actor="ui")
        report["unknown_resolved"] = resolved
        return ok(report)

    @app.post("/api/reconcile/confirm")
    def reconcile_confirm(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                          _: None = Depends(require_token)):
        cfg = ctx.config(session)
        rec = ReconciliationService(session, ctx.settings, ctx.runtime, cfg, ctx.clock)
        return ok(rec.confirm_clear_mismatch(actor="ui"))

    # ---------------- 提醒 / 成本 / 配置 ----------------
    @app.get("/api/alerts")
    def list_alerts(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                    limit: int = 100):
        rows = session.scalars(select(Alert).where(Alert.hidden_at.is_(None))
                               .order_by(Alert.created_at.desc(), Alert.id.desc()).limit(history_limit(limit))).all()
        return ok([{"id": a.id, "alert_type": a.alert_type, "level": a.level, "title": a.title,
                    "body": a.body, "dedupe_key": a.dedupe_key, "created_at": a.created_at,
                    "read_at": a.read_at} for a in rows])

    @app.post("/api/alerts/{alert_id}/read")
    def read_alert(alert_id: str, ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                   _: None = Depends(require_token)):
        a = session.get(Alert, alert_id)
        if a is None:
            raise NotFound("alert 不存在")
        a.read_at = now_iso(ctx.clock)
        return ok({"id": a.id, "read_at": a.read_at})

    @app.delete("/api/alerts/read")
    def clear_read_alerts(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                          _: None = Depends(require_token)):
        result = session.execute(update(Alert).where(Alert.level == "INFO", Alert.read_at.is_not(None),
                                                     Alert.hidden_at.is_(None))
                                 .values(hidden_at=now_iso(ctx.clock)))
        count = result.rowcount or 0
        AuditService(session, ctx.clock).log("READ_ALERTS_CLEARED", actor="ui", details={"count": count})
        return ok({"deleted": count})

    @app.get("/api/risk-events")
    def list_risk_events(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                         limit: int = 100):
        rows = session.scalars(select(RiskEvent).order_by(RiskEvent.created_at.desc()).limit(history_limit(limit))).all()
        return ok([{"id": r.id, "event_type": r.event_type, "severity": r.severity,
                    "market_id": r.market_id, "message": r.message, "created_at": r.created_at}
                   for r in rows])

    @app.get("/api/costs/summary")
    def costs_summary(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        from app.services.cost_budget import CostBudgetService

        month_prefix = ctx.clock.now().strftime("%Y-%m")
        trade_fee = ZERO
        for amt in session.scalars(
            select(CostEntry.amount).where(CostEntry.category == "TRADE_FEE",
                                           CostEntry.ts.like(f"{month_prefix}%"))
        ).all():
            trade_fee += D(amt)
        cfg = ctx.config(session)
        budget = CostBudgetService(session, cfg, ctx.clock)
        return ok({"month": month_prefix, "trade_fee_usd": money_str(trade_fee),
                   "llm_budget": budget.budget_state()})

    @app.get("/api/costs/usage")
    def costs_usage(limit: int = 100, ctx: AppContext = Depends(get_ctx),
                    session: Session = Depends(db)):
        from app.services.cost_budget import CostBudgetService

        cfg = ctx.config(session)
        budget = CostBudgetService(session, cfg, ctx.clock)
        rows = session.scalars(
            select(LlmUsageLog).order_by(LlmUsageLog.ts.desc()).limit(history_limit(limit))
        ).all()
        return ok({
            "budget": budget.budget_state(),
            "usage": [{
                "id": r.id, "ts": r.ts, "provider": r.provider, "model_name": r.model_name,
                "role": r.role, "purpose": r.purpose, "market_id": r.market_id,
                "input_tokens": r.input_tokens, "output_tokens": r.output_tokens,
                "estimated_cost": r.estimated_cost, "currency": r.currency,
                "cost_source": r.cost_source, "pricing_version": r.pricing_version,
                "status": r.status, "error": r.error,
            } for r in rows],
        })

    # ---------------- 到期日历 / 赎回 ----------------
    @app.get("/api/calendar")
    def calendar_upcoming(days: int | None = None, book_id: str | None = None,
                          ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        from app.services.calendar_service import CalendarService

        cfg = ctx.config(session)
        return ok(CalendarService(session, cfg, ctx.clock).upcoming(book_id=book_id, days=days))

    @app.post("/api/settlement/run")
    def settlement_run(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                       _: None = Depends(require_token)):
        from app.services.calendar_service import CalendarService
        from app.services.settlement import SettlementService

        with ai_write(session):
            cfg, markets, *_ = svc(session, ctx)
            stats = SettlementService(session, ctx.settings, ctx.runtime, cfg, markets,
                                      ctx.clock).run_settlements()
            stats["expiry_alerts"] = CalendarService(session, cfg, ctx.clock).generate_expiry_alerts()
            return ok(stats)

    @app.post("/api/redemptions/{redemption_id}/status")
    def redemption_status(redemption_id: str, req: RedemptionStatusReq,
                          ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                          _: None = Depends(require_token)):
        from app.services.settlement import SettlementService

        cfg, markets, *_ = svc(session, ctx)
        r = SettlementService(session, ctx.settings, ctx.runtime, cfg, markets,
                              ctx.clock).update_redemption(
            redemption_id, req.status, tx_hash=req.tx_hash,
            amount_received=req.amount_received, fee=req.fee, actor="ui",
        )
        return ok({"id": r.id, "status": r.status, "tx_hash": r.tx_hash,
                   "amount_received": r.amount_received, "updated_at": r.updated_at})

    # ---------------- AI 预测 / 记分板（Phase 2） ----------------
    @app.post("/api/predictions")
    def create_prediction(req: PredictionReq, ctx: AppContext = Depends(get_ctx),
                          session: Session = Depends(db), _: None = Depends(require_token)):
        from app.services.predictions import PredictionService

        cfg = ctx.config(session)
        markets = MarketService(session, ctx.public, ctx.clock)
        svc = PredictionService(session, ctx.settings, cfg, markets, ctx.clock,
                                llm_factory=ctx.llm_factory)
        return ok(svc.predict_market(req.market_id, roles=req.roles, manual=req.manual))

    @app.get("/api/predictions")
    def list_predictions(market_id: str | None = None, limit: int = 100,
                         ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        from app.models import PredictionScore
        from app.services.predictions import PredictionService, compute_recommendation

        stmt = select(Prediction).order_by(Prediction.created_at.desc()).limit(history_limit(limit))
        if market_id:
            stmt = stmt.where(Prediction.market_id == market_id)
        preds = list(session.scalars(stmt).all())
        scores = {s.prediction_id: s for s in session.scalars(select(PredictionScore).where(
            PredictionScore.prediction_id.in_([p.id for p in preds])))}
        market_ids = {p.market_id for p in preds}
        markets_info = {m.id: m for m in session.scalars(select(Market).where(Market.id.in_(market_ids))).all()} if market_ids else {}
        tokens_by_market: dict[str, list[MarketToken]] = {}
        if market_ids:
            for t in session.scalars(select(MarketToken).where(MarketToken.market_id.in_(market_ids))).all():
                tokens_by_market.setdefault(t.market_id, []).append(t)
        probs_by_market: dict[str, list[str]] = {}
        models_by_market: dict[str, list[str]] = {}
        if market_ids:
            for latest in latest_prediction_models(session, market_ids):
                probs_by_market.setdefault(latest.market_id, []).append(latest.probability_yes)
                models_by_market.setdefault(latest.market_id, []).append(f"{latest.provider}/{latest.model_name}")
        out = []
        for p in preds:
            d = PredictionService.prediction_to_dict(p)
            m = markets_info.get(p.market_id)
            d["market"] = market_brief(m, p.market_id, tokens_by_market.get(p.market_id))
            sc = scores.get(p.id)
            d["score"] = ({"resolved_outcome": sc.resolved_outcome, "brier": sc.brier,
                           "log_loss": sc.log_loss, "scored_at": sc.scored_at}
                          if sc is not None else None)
            clarity = (d.get("payload") or {}).get("rules_clarity")
            d["recommendation"] = compute_recommendation(
                probability_yes=p.probability_yes, confidence=p.confidence,
                market_price=p.market_price_at_prediction, rules_clarity=clarity,
                consensus_probs=probs_by_market.get(p.market_id),
                consensus_models=models_by_market.get(p.market_id),
            ) if p.probability_yes else None
            out.append(d)
        return ok(out)

    def lock_scan_mutation():
        if not scan_write_lock.acquire(blocking=False):
            raise Conflict("扫描正在运行，请结束后再清理预测")
        try:
            yield
        finally:
            scan_write_lock.release()

    @app.delete("/api/predictions/{prediction_id}", dependencies=[Depends(require_token), Depends(lock_scan_mutation)])
    def delete_prediction(prediction_id: str, ctx: AppContext = Depends(get_ctx),
                          session: Session = Depends(db)):
        from app.models import PredictionScore

        pred = session.get(Prediction, prediction_id)
        if pred is None:
            raise NotFound(f"prediction 不存在: {prediction_id}")
        score = session.get(PredictionScore, prediction_id)
        if score is not None:
            session.delete(score)
            session.flush()
        session.delete(pred)
        AuditService(session, ctx.clock).log(
            "PREDICTION_DELETED", actor="ui", entity_type="prediction", entity_id=prediction_id, details={})
        session.commit()
        ctx.scan_cache = {}  # 缓存可能引用已删除的预测
        return ok({"deleted": prediction_id})

    @app.delete("/api/predictions", dependencies=[Depends(require_token), Depends(lock_scan_mutation)])
    def clear_predictions(market_id: str | None = None, ctx: AppContext = Depends(get_ctx),
                          session: Session = Depends(db)):
        from app.models import PredictionScore

        stmt = select(Prediction.id)
        if market_id:
            stmt = stmt.where(Prediction.market_id == market_id)
        ids = list(session.scalars(stmt).all())
        if ids:
            session.execute(sa_delete(PredictionScore).where(PredictionScore.prediction_id.in_(ids))
                            .execution_options(synchronize_session=False))
            session.execute(sa_delete(Prediction).where(Prediction.id.in_(ids))
                            .execution_options(synchronize_session=False))
        AuditService(session, ctx.clock).log(
            "PREDICTIONS_CLEARED", actor="ui", entity_type="prediction",
            details={"count": len(ids), "market_id": market_id})
        session.commit()
        if ids:
            ctx.scan_cache = {}
        return ok({"deleted": len(ids)})

    @app.get("/api/predictions/credibility-guide")
    def credibility_guide(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        from app.services.fees import category_rate  # noqa: F401

        cfg = ctx.config(session)
        raw_tiers = cfg.get_raw("credibility_action_table_json") or []
        default_trades = {"高": 3, "中": 1, "低": 0}
        tiers = []
        for t in raw_tiers:
            if not isinstance(t, dict):
                continue
            tt = dict(t)
            if tt.get("max_trades") is None:
                tt["max_trades"] = default_trades.get(str(tt.get("level") or ""), 0)
            tiers.append(tt)
        return ok({
            "tiers": tiers,
            "max_single_order_usd": str(cfg.get_decimal("max_single_order_usd")),
            "max_single_order_note": "交易笔数 = 该可信度档位建议的最多下单笔数（配置项 credibility_action_table_json 的 max_trades）；实际下单仍受最小下单股数、单笔额度、总敞口、单市场/相关性簇与日亏损风控限制",
            "disclaimer": "本表仅用于资金管理与操作纪律参考，不构成投资建议；交易有亏损风险。",
        })

    @app.get("/api/predictions/recommendations")
    def prediction_recommendations(limit: int = 5, ctx: AppContext = Depends(get_ctx),
                                   session: Session = Depends(db)):
        """每个市场取最新一条预测，按推荐选项（YES/NO）概率从高到低排序，返回前 N 个。"""
        from app.services.predictions import compute_recommendation

        preds = latest_prediction_models(session)
        latest: dict[str, Prediction] = {}
        probs_by_market: dict[str, list[str]] = {}
        models_by_market: dict[str, list[str]] = {}
        for p in preds:
            probs_by_market.setdefault(p.market_id, []).append(p.probability_yes)
            models_by_market.setdefault(p.market_id, []).append(f"{p.provider}/{p.model_name}")
            latest.setdefault(p.market_id, p)
        markets_info = {m.id: m for m in session.scalars(
            select(Market).where(Market.id.in_(list(latest.keys())))).all()} if latest else {}
        tokens_by_market: dict[str, list[MarketToken]] = {}
        if latest:
            for t in session.scalars(select(MarketToken).where(
                    MarketToken.market_id.in_(list(latest.keys())))).all():
                tokens_by_market.setdefault(t.market_id, []).append(t)
        items = []
        for mid, p in latest.items():
            payload = json.loads(p.payload_json or "{}")
            rec = compute_recommendation(
                probability_yes=p.probability_yes, confidence=p.confidence,
                market_price=p.market_price_at_prediction,
                rules_clarity=payload.get("rules_clarity"),
                consensus_probs=probs_by_market.get(mid),
                consensus_models=models_by_market.get(mid),
            )
            m = markets_info.get(mid)
            items.append({
                "market_id": mid,
                "market": market_brief(m, mid, tokens_by_market.get(mid)),
                "provider": p.provider, "model_name": p.model_name, "role": p.role,
                "created_at": p.created_at,
                "probability_yes": p.probability_yes,
                "recommendation": rec,
            })
        items.sort(key=lambda x: Decimal(x["recommendation"]["probability"]), reverse=True)
        return ok(items[:history_limit(limit)])

    @app.post("/api/scoreboard/score")
    def scoreboard_score(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                         _: None = Depends(require_token)):
        from app.services.calibration import CalibrationService
        from app.services.settlement import SettlementService

        cfg = ctx.config(session)
        ms = MarketService(session, ctx.public, ctx.clock)
        refreshed = SettlementService(session, ctx.settings, ctx.runtime, cfg, ms,
                                      ctx.clock).refresh_prediction_markets()
        scored = CalibrationService(session, cfg, ctx.clock).score_predictions()
        return ok({"refreshed": refreshed, **scored})

    @app.get("/api/scoreboard")
    def scoreboard(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        from app.services.calibration import CalibrationService

        svc = CalibrationService(session, ctx.config(session), ctx.clock)
        scored = svc.score_predictions()
        board = svc.scoreboard()
        board["scoring_run"] = scored
        return ok(board)

    # ---------------- 聪明钱研究（Phase 3） ----------------
    def smart_money_svc(session: Session, ctx: AppContext):
        from app.services.smart_money import SmartMoneyService

        cfg = ctx.config(session)
        markets = MarketService(session, ctx.public, ctx.clock)
        return SmartMoneyService(session, ctx.settings, cfg, ctx.public, markets, ctx.clock)

    @app.get("/api/smart-money/wallets")
    def smart_money_wallets(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        from app.models import Wallet
        from app.services.smart_money import SmartMoneyService

        svc = smart_money_svc(session, ctx)
        rows = session.execute(
            select(WalletProfile, Wallet).join(Wallet, Wallet.address == WalletProfile.address)
        ).all()
        out = []
        for prof, w in rows:
            metrics = json.loads(prof.metrics_json or "{}")
            out.append({
                "address": prof.address, "source": w.source,
                "is_candidate": bool(w.is_candidate), "sample_status": prof.sample_status,
                "computed_at": prof.computed_at, "params_hash": prof.params_hash,
                "freshness": svc.watchlist_freshness(prof.address),
                "metrics": {k: metrics.get(k) for k in (
                    "closed_trade_count", "open_position_count", "ev_usd_per_trade",
                    "ev_roi_per_trade", "roi_total", "win_rate", "profit_factor",
                    "max_drawdown_abs", "max_drawdown_pct", "single_trade_concentration",
                    "category_breakdown", "data_completeness", "filter_results",
                )},
            })
        out.sort(key=lambda x: (not x["is_candidate"], x["sample_status"] != "OK",
                                -(float(x["metrics"].get("ev_roi_per_trade") or 0))))
        return ok(out)

    @app.get("/api/smart-money/reference")
    def smart_money_reference(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        from app.services.smart_money_reference import build_reference_overview

        svc = smart_money_svc(session, ctx)
        return ok(build_reference_overview(session, ctx.clock, svc.watchlist_freshness))

    @app.post("/api/smart-money/reference/refresh")
    def smart_money_reference_refresh(req: ReferenceRefreshReq | None = None,
                                      ctx: AppContext = Depends(get_ctx),
                                      session: Session = Depends(db), _: None = Depends(require_token)):
        from app.models import Wallet
        from app.services.smart_money_reference import REFERENCE_WALLETS

        req = req or ReferenceRefreshReq()
        targets = list(REFERENCE_WALLETS)
        if req.address:
            wanted = req.address.strip().lower()
            targets = [r for r in targets if r["address"].lower() == wanted]
            if not targets:
                raise NotFound(f"不在参考观察名单中的钱包: {wanted}")
        svc = smart_money_svc(session, ctx)
        ts = now_iso(ctx.clock)
        refreshed, errors = [], []
        for ref in targets:
            addr = ref["address"].lower()
            try:
                if session.get(Wallet, addr) is None:
                    session.add(Wallet(address=addr, first_seen_at=ts, last_seen_at=ts,
                                       source="REFERENCE_WATCHLIST", is_candidate=0,
                                       updated_at=ts, created_at=ts))
                    session.flush()
                res = svc.refresh_wallet(addr)
                # 每个钱包独立提交，尽快释放 SQLite 写锁，避免挡住后台翻译/调度任务
                session.commit()
                refreshed.append({
                    "name": ref["name"], "address": addr,
                    "sample_status": res["sample_status"], "is_candidate": res["is_candidate"],
                    "closed_trade_count": res["metrics"].get("closed_trade_count"),
                    "open_position_count": res["metrics"].get("open_position_count"),
                })
            except Exception:  # noqa: BLE001
                logger.exception("reference wallet refresh failed: %s", addr)
                session.rollback()
                errors.append({"name": ref["name"], "address": addr,
                               "error": "刷新失败（详情见服务端日志）"})
        AuditService(session, ctx.clock).log(
            "SMART_MONEY_REFERENCE_REFRESHED", actor="ui", entity_type="watchlist",
            details={"refreshed": len(refreshed), "errors": len(errors),
                     "address": req.address})
        return ok({"refreshed": refreshed, "errors": errors})

    @app.get("/api/smart-money/{address}")
    def smart_money_wallet(address: str, ctx: AppContext = Depends(get_ctx),
                           session: Session = Depends(db)):
        from app.models import WalletPosition
        from app.services.smart_money import SmartMoneyService

        address = address.strip().lower()
        prof = session.get(WalletProfile, address)
        if prof is None:
            raise NotFound(f"钱包画像不存在: {address}（请先刷新）")
        svc = smart_money_svc(session, ctx)
        positions = list(session.scalars(
            select(WalletPosition).where(WalletPosition.wallet_address == address)
        ).all())
        signals = list(session.scalars(
            select(SmartMoneySignal).where(SmartMoneySignal.wallet_address == address)
            .order_by(SmartMoneySignal.detected_at.desc()).limit(50)
        ).all())
        return ok({
            "address": address, "sample_status": prof.sample_status, "computed_at": prof.computed_at,
            "params_hash": prof.params_hash, "freshness": svc.watchlist_freshness(address),
            "metrics": json.loads(prof.metrics_json or "{}"),
            "data_completeness": json.loads(prof.data_completeness_json or "{}"),
            "positions": [{"token_id": p.token_id, "market_id": p.market_id, "qty": p.qty,
                           "avg_cost": p.avg_cost, "status": p.status, "snapshot_at": p.snapshot_at}
                          for p in positions],
            "signals": [{"id": s.id, "signal_type": s.signal_type, "market_id": s.market_id,
                         "event_id": s.event_id, "token_id": s.token_id, "side": s.side,
                         "detected_at": s.detected_at, "details": json.loads(s.details_json or "{}")}
                        for s in signals],
        })

    @app.delete("/api/smart-money/{address}")
    def delete_smart_money_wallet(address: str, ctx: AppContext = Depends(get_ctx),
                                  session: Session = Depends(db), _: None = Depends(require_token)):
        from app.models import SmartMoneySignal, Wallet, WalletPosition, WalletProfile, WalletTrade

        addr = address.strip().lower()
        wallet = session.get(Wallet, addr)
        prof = session.get(WalletProfile, addr)
        if wallet is None and prof is None:
            raise NotFound(f"钱包不存在: {addr}")
        sig_res = session.execute(
            sa_delete(SmartMoneySignal).where(SmartMoneySignal.wallet_address == addr)
            .execution_options(synchronize_session=False))
        trade_res = session.execute(
            sa_delete(WalletTrade).where(WalletTrade.wallet_address == addr)
            .execution_options(synchronize_session=False))
        pos_res = session.execute(
            sa_delete(WalletPosition).where(WalletPosition.wallet_address == addr)
            .execution_options(synchronize_session=False))
        if prof is not None:
            session.delete(prof)
            session.flush()
        if wallet is not None:
            session.delete(wallet)
        AuditService(session, ctx.clock).log(
            "SMART_MONEY_WALLET_DELETED", actor="ui", entity_type="wallet", entity_id=addr,
            details={"signals": sig_res.rowcount or 0, "trades": trade_res.rowcount or 0,
                     "positions": pos_res.rowcount or 0})
        return ok({"deleted": addr, "signals": sig_res.rowcount or 0,
                   "trades": trade_res.rowcount or 0, "positions": pos_res.rowcount or 0})

    @app.delete("/api/smart-money")
    def clear_smart_money(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                          _: None = Depends(require_token)):
        from app.models import SmartMoneySignal, Wallet, WalletPosition, WalletProfile, WalletTrade

        counts = {}
        for name, model in (
            ("signals", SmartMoneySignal), ("trades", WalletTrade),
            ("positions", WalletPosition), ("profiles", WalletProfile), ("wallets", Wallet),
        ):
            res = session.execute(sa_delete(model).execution_options(synchronize_session=False))
            counts[name] = res.rowcount or 0
        AuditService(session, ctx.clock).log(
            "SMART_MONEY_CLEARED", actor="ui", entity_type="wallet", details=counts)
        return ok(counts)

    @app.post("/api/smart-money/refresh")
    def smart_money_refresh(req: SmartMoneyRefreshReq, ctx: AppContext = Depends(get_ctx),
                            session: Session = Depends(db), _: None = Depends(require_token)):
        from app.models import Wallet

        svc = smart_money_svc(session, ctx)
        discovered: list[str] = []
        targets: list[str] = []
        if req.condition_id:
            discovered = svc.discover_wallets_from_market(req.condition_id, limit=req.discover_limit)
            if req.refresh_found:
                targets.extend(discovered[:max(req.max_refresh, 0)])
        if req.wallets:
            targets.extend(w.strip().lower() for w in req.wallets if w.strip())
        if not targets and not req.condition_id:
            targets = [a for a in session.scalars(select(Wallet.address)).all()]
        targets = list(dict.fromkeys(targets))
        results, errors = [], []
        for addr in targets[:20]:
            try:
                results.append(svc.refresh_wallet(addr))
            except Exception:  # noqa: BLE001
                logger.exception("wallet refresh failed: %s", addr)
                errors.append({"address": addr, "error": "刷新失败（详情见服务端日志）"})
        return ok({"discovered": discovered, "refreshed": results, "errors": errors})

    @app.post("/api/smart-money/{address}/follow-backtest")
    def smart_money_follow_backtest(address: str, req: FollowBacktestReq,
                                    ctx: AppContext = Depends(get_ctx),
                                    session: Session = Depends(db),
                                    _: None = Depends(require_token)):
        svc = smart_money_svc(session, ctx)
        return ok(svc.follow_backtest_from_archive(address, delay_sec=req.follow_delay_sec))

    @app.post("/api/smart-money/consensus/run")
    def smart_money_consensus(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                              _: None = Depends(require_token)):
        svc = smart_money_svc(session, ctx)
        return ok(svc.compute_consensus())

    # ---------------- 全市场扫描 / 策略实验室（Phase 4） ----------------
    @app.get("/api/scan")
    def scan_get(ctx: AppContext = Depends(get_ctx)):
        return ok(ctx.scan_cache or None)

    @app.delete("/api/scan")
    def scan_clear(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                   _: None = Depends(require_token)):
        if not scan_write_lock.acquire(blocking=False):
            raise Conflict("扫描正在运行，请结束后再清理")
        try:
            count = int(bool(ctx.scan_cache))
            AuditService(session, ctx.clock).log("SCAN_CACHE_CLEARED", actor="ui", details={"count": count})
            session.commit()
            ctx.scan_cache = {}
            return ok({"deleted": count})
        finally:
            scan_write_lock.release()

    @app.post("/api/scan/run")
    def scan_run(req: ScanRunReq, ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                 _: None = Depends(require_token)):
        from app.services.predictions import PredictionService
        from app.services.scan import ScanService

        cfg = ctx.config(session)
        markets = MarketService(session, ctx.public, ctx.clock)
        pred_svc = PredictionService(session, ctx.settings, cfg, markets, ctx.clock,
                                     llm_factory=ctx.llm_factory)
        svc = ScanService(session, ctx.settings, cfg, markets, ctx.clock, prediction_service=pred_svc)
        if not scan_write_lock.acquire(blocking=False):
            raise Conflict("已有扫描操作正在运行")
        try:
            result = svc.run_scan(top_n=req.top_n, enrich_llm=req.enrich_llm, manual=req.manual,
                                  market_ids=req.market_ids)
            session.commit()
            ctx.scan_cache = result
            return ok(result)
        finally:
            scan_write_lock.release()

    @app.get("/api/strategies")
    def list_strategies(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        from app.models import StrategySignal
        from app.services.strategies import StrategyService

        svc = StrategyService(session, ctx.config(session), ctx.clock)
        out = []
        for s in svc.list_strategies():
            n = len(session.scalars(select(StrategySignal).where(
                StrategySignal.strategy_id == s["strategy_id"])).all())
            out.append({**s, "signal_count": n})
        return ok(out)

    @app.post("/api/strategies/{strategy_id}/generate")
    def generate_strategy_signals(strategy_id: str, ctx: AppContext = Depends(get_ctx),
                                  session: Session = Depends(db),
                                  _: None = Depends(require_token)):
        from app.services.strategies import StrategyService

        svc = StrategyService(session, ctx.config(session), ctx.clock)
        try:
            return ok(svc.generate(strategy_id))
        except KeyError as exc:
            raise NotFound("策略不存在") from exc

    @app.get("/api/strategies/signals")
    def list_strategy_signals(strategy_id: str | None = None, limit: int = 100,
                              ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        from app.models import StrategySignal

        stmt = select(StrategySignal).order_by(StrategySignal.signal_time.desc()).limit(history_limit(limit))
        if strategy_id:
            stmt = stmt.where(StrategySignal.strategy_id == strategy_id)
        rows = list(session.scalars(stmt).all())
        return ok([{
            "id": r.id, "strategy_id": r.strategy_id, "strategy_version": r.strategy_version,
            "market_id": r.market_id, "token_id": r.token_id, "side": r.side,
            "signal_time": r.signal_time, "ref_price": r.ref_price,
            "model_probability": r.model_probability, "net_edge": r.net_edge,
            "factors": json.loads(r.factors_json or "{}"), "confidence": r.confidence,
            "status": r.status, "created_at": r.created_at,
        } for r in rows])

    @app.delete("/api/strategies/signals/{signal_id}")
    def delete_strategy_signal(signal_id: str, ctx: AppContext = Depends(get_ctx),
                               session: Session = Depends(db), _: None = Depends(require_token)):
        from app.models import StrategySignal

        row = session.get(StrategySignal, signal_id)
        if row is None:
            raise NotFound(f"策略信号不存在: {signal_id}")
        session.delete(row)
        AuditService(session, ctx.clock).log(
            "STRATEGY_SIGNAL_DELETED", actor="ui", entity_type="strategy_signal", entity_id=signal_id, details={})
        return ok({"deleted": signal_id})

    @app.delete("/api/strategies/signals")
    def clear_strategy_signals(strategy_id: str | None = None,
                               ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                               _: None = Depends(require_token)):
        from app.models import StrategySignal

        stmt = sa_delete(StrategySignal)
        if strategy_id:
            stmt = stmt.where(StrategySignal.strategy_id == strategy_id)
        res = session.execute(stmt.execution_options(synchronize_session=False))
        count = res.rowcount or 0
        AuditService(session, ctx.clock).log(
            "STRATEGY_SIGNALS_CLEARED", actor="ui", entity_type="strategy_signal",
            details={"count": count, "strategy_id": strategy_id})
        return ok({"deleted": count})

    @app.get("/api/backtests")
    def list_backtests(limit: int = 20, ctx: AppContext = Depends(get_ctx),
                       session: Session = Depends(db)):
        from app.models import BacktestRun

        rows = list(session.scalars(
            select(BacktestRun).order_by(BacktestRun.created_at.desc()).limit(max(min(limit, 100), 1))
        ).all())
        out = []
        for r in rows:
            try:
                m = json.loads(r.metrics_json or "{}")
            except Exception:  # noqa: BLE001
                m = {}
            try:
                a = json.loads(r.assumptions_json or "{}")
            except Exception:  # noqa: BLE001
                a = {}
            dc = m.get("data_coverage") or a.get("data_coverage") or {}
            out.append({
                "id": r.id, "strategy_id": r.strategy_id, "strategy_version": r.strategy_version,
                "status": r.status, "created_at": r.created_at,
                "samples": m.get("samples"), "sample_status": m.get("sample_status"),
                "net_pnl": m.get("net_pnl"),
                "strict_entries": dc.get("strict_entries"),
                "ref_price_fallbacks": dc.get("ref_price_fallbacks"),
            })
        return ok(out)

    @app.delete("/api/backtests/{run_id}")
    def delete_backtest(run_id: str, ctx: AppContext = Depends(get_ctx),
                        session: Session = Depends(db), _: None = Depends(require_token)):
        from app.models import BacktestRun

        row = session.get(BacktestRun, run_id)
        if row is None:
            raise NotFound(f"backtest 不存在: {run_id}")
        session.delete(row)
        AuditService(session, ctx.clock).log(
            "BACKTEST_RUN_DELETED", actor="ui", entity_type="backtest_run", entity_id=run_id, details={})
        return ok({"deleted": run_id})

    @app.delete("/api/backtests")
    def clear_backtests(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                        _: None = Depends(require_token)):
        from app.models import BacktestRun

        res = session.execute(sa_delete(BacktestRun).execution_options(synchronize_session=False))
        count = res.rowcount or 0
        AuditService(session, ctx.clock).log(
            "BACKTEST_RUNS_CLEARED", actor="ui", entity_type="backtest_run", details={"count": count})
        return ok({"deleted": count})

    @app.post("/api/backtests")
    def run_backtest(req: BacktestReq, ctx: AppContext = Depends(get_ctx),
                     session: Session = Depends(db), _: None = Depends(require_token)):
        from app.services.backtest import BacktestService

        svc = BacktestService(session, ctx.settings, ctx.config(session), ctx.clock)
        return ok(svc.run(req.strategy_id, params=req.params, strategy_version=req.strategy_version))

    @app.get("/api/backtests/{run_id}")
    def get_backtest(run_id: str, ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        from app.services.backtest import BacktestService

        svc = BacktestService(session, ctx.settings, ctx.config(session), ctx.clock)
        return ok(svc.get(run_id))

    # ---------------- 条件单 / 保护性挂单 / 每日摘要（Phase 5） ----------------
    def conditional_svc(session: Session, ctx: AppContext):
        from app.services.conditional import ConditionalOrderService

        cfg, markets, orders, *_ = svc(session, ctx)
        return ConditionalOrderService(session, ctx.settings, ctx.runtime, cfg, markets,
                                       ctx.clock, order_service=orders)

    @app.get("/api/conditional-orders")
    def list_conditional_orders(book_id: str | None = None, status: str | None = None,
                                ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        svc_co = conditional_svc(session, ctx)
        return ok([svc_co.to_dict(c) for c in svc_co.list(book_id=book_id, status=status)])

    @app.post("/api/conditional-orders")
    def create_conditional_order(req: ConditionalCreateReq, ctx: AppContext = Depends(get_ctx),
                                 session: Session = Depends(db), _: None = Depends(require_token)):
        svc_co = conditional_svc(session, ctx)
        bid = default_book(ctx, session, req.book_id)
        co = svc_co.create(book_id=bid, market_id=req.market_id, token_id=req.token_id,
                           type=req.type, size=req.size, trigger_price=req.trigger_price,
                           slippage_cap=req.slippage_cap, actor="ui")
        return ok(svc_co.to_dict(co))

    @app.delete("/api/conditional-orders/{co_id}")
    def cancel_conditional_order(co_id: str, ctx: AppContext = Depends(get_ctx),
                                 session: Session = Depends(db), _: None = Depends(require_token)):
        svc_co = conditional_svc(session, ctx)
        co = svc_co.cancel(co_id, actor="ui")
        return ok(svc_co.to_dict(co))

    @app.post("/api/conditional-orders/run")
    def run_conditional_orders(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                               _: None = Depends(require_token)):
        svc_co = conditional_svc(session, ctx)
        return ok(svc_co.process())

    @app.post("/api/protective-orders")
    def submit_protective_order(req: ProtectiveOrderReq, ctx: AppContext = Depends(get_ctx),
                                session: Session = Depends(db), _: None = Depends(require_token)):
        svc_co = conditional_svc(session, ctx)
        bid = default_book(ctx, session, req.book_id)
        order = svc_co.submit_protective_order(book_id=bid, market_id=req.market_id,
                                               token_id=req.token_id, price=req.price,
                                               size=req.size, actor="ui")
        return ok(order_dict(order))

    @app.post("/api/alerts/daily-summary")
    def run_daily_summary(req: DailySummaryReq | None = None, ctx: AppContext = Depends(get_ctx),
                          session: Session = Depends(db), _: None = Depends(require_token)):
        from app.services.reports import DailySummaryService

        cfg = ctx.config(session)
        svc_ds = DailySummaryService(session, cfg, ctx.clock)
        book_id = req.book_id if req else None
        return ok(svc_ds.send_daily_summary(book_id))

    @app.get("/api/settings")
    def get_settings_route(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db)):
        cfg = ctx.config(session)
        return ok(cfg.all_public())

    @app.put("/api/settings")
    def put_settings(body: dict[str, Any], ctx: AppContext = Depends(get_ctx),
                     session: Session = Depends(db), _: None = Depends(require_token)):
        cfg = ctx.config(session)
        audit = AuditService(session, ctx.clock)
        for key, value in body.items():
            if key not in DEFAULT_CONFIG:
                raise InvalidOrder(f"未知配置项: {key}")
            if key == "ai_exit_watch_enabled" and not isinstance(value, bool):
                raise AppError("后台退出检查开关必须为布尔值", code="INVALID_INPUT", http_status=422)
            if key == "ai_exit_watch_interval_sec" and (type(value) is not int or value < 1):
                raise AppError("退出检查间隔必须为正整数秒", code="INVALID_INPUT", http_status=422)
            if key in _SETTING_BOOL_KEYS and not isinstance(value, bool):
                raise AppError(f"{key} 必须为布尔值", code="INVALID_INPUT", http_status=422)
            if key in _SETTING_INT_RANGES:
                lo, hi = _SETTING_INT_RANGES[key]
                if type(value) is not int or value < lo or (hi is not None and value > hi):
                    bound = f"{lo}~{hi}" if hi is not None else f">= {lo}"
                    raise AppError(f"{key} 必须为整数（{bound}）",
                                   code="INVALID_INPUT", http_status=422)
            cfg.set(key, value, changed_by="ui")
            audit.log("CONFIG_CHANGED", actor="ui", entity_type="app_config", entity_id=key,
                      details={"value": value})
        return ok(cfg.all_public())

    @app.post("/api/archive/run")
    def archive_run(ctx: AppContext = Depends(get_ctx), session: Session = Depends(db),
                    _: None = Depends(require_token)):
        cfg, markets, *_ = svc(session, ctx)
        stats = ArchiveService(session, ctx.settings, markets, cfg, ctx.clock).run_once("archive_manual")
        if "error" in stats:
            raise ExchangeError(f"存档失败: {stats['error']}")
        return ok(stats)

    # ---------------- 静态前端 ----------------
    if WEB_DIR.exists():
        @app.get("/")
        def index():
            return FileResponse(str(WEB_DIR / "index.html"))

        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    return app


def _reconcile_interval(ctx: AppContext) -> int:
    try:
        with ctx.new_session() as s:
            return ConfigService(s, ctx.clock).get_int("reconcile_interval_sec")
    except Exception:  # noqa: BLE001
        return 30


def get_app() -> FastAPI:
    """uvicorn 工厂入口：uvicorn app.main:create_app --factory"""
    return create_app()
