"""数据保留期、数据库备份与条件单空跑保护。

- `RetentionService`：按 `app_config` 保留天数清理 `job_runs` 与行情/盘口快照（03 §2.8）。
- `BackupService`：SQLite 在线备份到 `data/backups/`，按保留份数轮转。
- 条件单任务：没有 ACTIVE/TRIGGERED 条件单时不写 `job_runs`。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from app.models import (
    Alert, ConditionalOrder, JobRun, MarketSnapshot, OrderbookSnapshot, Position, TradingBook,
)
from app.money import D
from app.services.positions import PositionService
from app.services.maintenance import (
    BackupService, RetentionService, backup_filename, prune_backups,
)


# ---------- 保留期清理 ----------

def _job(session, name, started_at, status="SUCCESS"):
    row = JobRun(job_name=name, started_at=started_at, finished_at=started_at, status=status,
                 created_at=started_at)
    session.add(row)
    session.flush()
    return row


def _market_snapshot(session, market, token_id, ts):
    row = MarketSnapshot(market_id=market.id, token_id=token_id, ts=ts, best_bid="0.40",
                         best_ask="0.42", midpoint="0.41", raw_json='{"big":"payload"}',
                         created_at=ts)
    session.add(row)
    session.flush()
    return row


def _orderbook_snapshot(session, token_id, ts):
    row = OrderbookSnapshot(token_id=token_id, ts=ts, bids_json="[]", asks_json="[]",
                            best_bid="0.40", best_ask="0.42", created_at=ts)
    session.add(row)
    session.flush()
    return row


def test_retention_deletes_only_rows_older_than_retention_days(session, clock, config, market):
    now = clock.now()
    old = (now - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    edge = (now - timedelta(days=29, hours=23)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    _job(session, "conditional_check", old)
    _job(session, "conditional_check", edge)
    _market_snapshot(session, market, "TOK-YES", old)
    _market_snapshot(session, market, "TOK-YES", edge)
    _orderbook_snapshot(session, "TOK-YES", old)
    _orderbook_snapshot(session, "TOK-YES", edge)

    stats = RetentionService(session, config, clock).run_once()

    assert stats["job_runs"] == 1
    assert stats["market_snapshots"] == 1
    assert stats["orderbook_snapshots"] == 1
    assert len(session.scalars(select(JobRun)).all()) == 1
    assert len(session.scalars(select(MarketSnapshot)).all()) == 1
    assert len(session.scalars(select(OrderbookSnapshot)).all()) == 1
    remaining = session.scalar(select(JobRun))
    assert remaining.started_at == edge


def test_retention_keeps_recent_rows_and_other_job_names(session, clock, config, market):
    recent = (clock.now() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    _job(session, "conditional_check", recent)
    _job(session, "archive_snapshots", recent)
    _market_snapshot(session, market, "TOK-YES", recent)
    _orderbook_snapshot(session, "TOK-YES", recent)

    stats = RetentionService(session, config, clock).run_once()

    assert stats == {"job_runs": 0, "market_snapshots": 0, "orderbook_snapshots": 0}
    assert len(session.scalars(select(JobRun)).all()) == 2


def test_retention_keeps_failed_job_runs_longer_than_successful(session, clock, config):
    """失败记录是排障依据，保留期比成功记录长。"""
    old = (clock.now() - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    very_old = (clock.now() - timedelta(days=91)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    _job(session, "archive_snapshots", old, status="SUCCESS")
    _job(session, "archive_snapshots", old, status="FAILED")
    _job(session, "archive_snapshots", very_old, status="FAILED")

    stats = RetentionService(session, config, clock).run_once()

    assert stats["job_runs"] == 2  # 31 天的 SUCCESS + 91 天的 FAILED
    kept = [j for j in session.scalars(select(JobRun)).all()]
    assert len(kept) == 1
    assert kept[0].status == "FAILED" and kept[0].started_at == old


def test_retention_disabled_by_zero_days_keeps_everything(session, clock, config, market):
    config.set("retention_days", 0, changed_by="test")
    config.set("job_runs_retention_days", 0, changed_by="test")
    old = (clock.now() - timedelta(days=400)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    _job(session, "conditional_check", old)
    _market_snapshot(session, market, "TOK-YES", old)
    _orderbook_snapshot(session, "TOK-YES", old)

    stats = RetentionService(session, config, clock).run_once()

    assert stats == {"job_runs": 0, "market_snapshots": 0, "orderbook_snapshots": 0}
    assert len(session.scalars(select(JobRun)).all()) == 1
    assert len(session.scalars(select(MarketSnapshot)).all()) == 1


def test_retention_never_touches_trades_orders_or_alerts(session, clock, config, market):
    """保留期只作用于日志/快照，绝不能碰资金与审计表。"""
    from app.models import Trade

    old = (clock.now() - timedelta(days=400)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    book = TradingBook(mode="PAPER", name="t", initial_capital="50", base_currency="USDC",
                       created_at=old, is_active=1)
    session.add(book)
    session.flush()
    t = Trade(book_id=book.id, market_id=market.id, token_id="TOK-YES", outcome="YES",
              side="BUY", price="0.40", size="10", fee="0", fee_asset="USDC",
              liquidity_role="MAKER", source="APP", simulated=1, traded_at=old, created_at=old)
    session.add(t)
    session.add(Alert(alert_type="X", level="INFO", title="t", body="b", dedupe_key="k1",
                     created_at=old))
    session.flush()
    PositionService(session, clock).apply_fill(t)
    _job(session, "conditional_check", old)

    RetentionService(session, config, clock).run_once()

    assert len(session.scalars(select(Trade)).all()) == 1
    assert len(session.scalars(select(Alert)).all()) == 1
    assert len(session.scalars(select(Position)).all()) == 1
    assert len(session.scalars(select(JobRun)).all()) == 0


def test_retention_is_idempotent(session, clock, config, market):
    old = (clock.now() - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    _job(session, "conditional_check", old)
    _market_snapshot(session, market, "TOK-YES", old)
    svc = RetentionService(session, config, clock)
    first = svc.run_once()
    second = svc.run_once()
    assert first["job_runs"] == 1 and first["market_snapshots"] == 1
    assert second == {"job_runs": 0, "market_snapshots": 0, "orderbook_snapshots": 0}


# ---------- 数据库备份 ----------

def _seed_db(db_path: Path) -> None:
    from app.db import init_schema, make_engine, make_session_factory
    from app.models import Market

    eng = make_engine(db_path)
    init_schema(eng)
    sf = make_session_factory(eng)
    with sf() as s:
        s.add(Market(id="0xm", event_id="e", slug="s", question="Q", category="politics",
                     neg_risk=0, tick_size="0.01", min_order_size="5",
                     end_date_utc="2027-01-01T00:00:00.000Z", rules_text="r",
                     status="OPEN", is_archived=0,
                     updated_at="2026-12-19T12:00:00.000Z", created_at="2026-12-19T12:00:00.000Z"))
        s.commit()
    eng.dispose()


def test_backup_filename_is_utc_timestamped():
    from datetime import datetime, timezone

    name = backup_filename(datetime(2026, 12, 21, 9, 31, 20, tzinfo=timezone.utc))
    assert name == "polymarket-20261221T093120Z.db"


def test_backup_creates_verifiable_copy(tmp_path, clock):
    src = tmp_path / "polymarket.db"
    _seed_db(src)
    svc = BackupService(src, tmp_path / "backups", keep=7, clock=clock)
    out = svc.run_once()

    assert out["ok"] is True
    path = Path(out["path"])
    assert path.exists() and path.parent == tmp_path / "backups"
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        assert con.execute("pragma integrity_check").fetchone()[0] == "ok"
        assert con.execute("select count(*) from markets").fetchone()[0] == 1
    finally:
        con.close()


def test_backup_refuses_to_write_into_source_directory(tmp_path, clock):
    """备份目录必须与源库分开，避免误覆盖源库。"""
    src = tmp_path / "polymarket.db"
    _seed_db(src)
    svc = BackupService(src, tmp_path, keep=7, clock=clock)
    with pytest.raises(ValueError):
        svc.run_once()
    assert src.exists()


def test_backup_prunes_to_keep_count(tmp_path, clock):
    src = tmp_path / "polymarket.db"
    _seed_db(src)
    backups = tmp_path / "backups"
    backups.mkdir()
    for i in range(9):
        (backups / f"polymarket-2026120{i}T000000Z.db").write_bytes(b"old")
    svc = BackupService(src, backups, keep=7, clock=clock)
    out = svc.run_once()

    assert out["ok"] is True
    files = sorted(p.name for p in backups.glob("polymarket-*.db"))
    assert len(files) == 7
    assert "polymarket-20261208T000000Z.db" in files  # 最新写入的被保留


def test_backup_prunes_only_own_named_files(tmp_path):
    """轮转只删本程序命名的备份，不碰目录里的其它文件。"""
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "polymarket-20261201T000000Z.db").write_bytes(b"a")
    (backups / "polymarket-20261202T000000Z.db").write_bytes(b"b")
    (backups / "polymarket-20261203T000000Z.db").write_bytes(b"c")
    (backups / "polymarket-before-workbench-20261220-172853-289332.db").write_bytes(b"manual")
    (backups / "notes.txt").write_text("keep me")

    removed = prune_backups(backups, keep=1)

    assert removed == 2
    names = sorted(p.name for p in backups.iterdir())
    assert names == ["notes.txt", "polymarket-20261203T000000Z.db",
                     "polymarket-before-workbench-20261220-172853-289332.db"]


def test_backup_reports_failure_without_raising(tmp_path, clock):
    """备份失败只记录，不让调度任务整体崩溃。"""
    svc = BackupService(tmp_path / "missing.db", tmp_path / "backups", keep=7, clock=clock)
    out = svc.run_once()
    assert out["ok"] is False and out["error"]


def test_backup_skips_when_disabled(tmp_path, clock):
    src = tmp_path / "polymarket.db"
    _seed_db(src)
    out = BackupService(src, tmp_path / "backups", keep=7, clock=clock, enabled=False).run_once()
    assert out["ok"] is False and out["skipped"] is True
    assert not (tmp_path / "backups").exists()


def test_backup_failure_leaves_no_partial_file(tmp_path, clock, monkeypatch):
    """备份写到一半失败时，不能留下符合命名规则的半成品文件被轮转当成有效备份。"""
    src = tmp_path / "polymarket.db"
    _seed_db(src)
    backups = tmp_path / "backups"
    real_connect = sqlite3.connect

    class BrokenDst:
        def __init__(self, path):
            Path(path).write_bytes(b"partial garbage")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def close(self):
            pass

    def fake_connect(target, *args, **kwargs):
        if str(target).startswith("file:"):
            return real_connect(target, *args, **kwargs)
        return BrokenDst(target)

    monkeypatch.setattr("app.services.maintenance.sqlite3.connect", fake_connect)
    out = BackupService(src, backups, keep=7, clock=clock).run_once()

    assert out["ok"] is False and out["error"]
    assert list(backups.iterdir()) == []


def test_latest_backup_time_ignores_manual_and_foreign_files(tmp_path):
    """只看本服务命名的备份；手工备份名（polymarket-before-*.db）不算。"""
    from datetime import datetime, timezone

    from app.services.maintenance import latest_backup_time

    d = tmp_path / "backups"
    d.mkdir()
    (d / "polymarket-before-opt-20261221T093120Z.db").write_bytes(b"manual")
    (d / "polymarket-20261220T190000Z.db").write_bytes(b"a")
    (d / "polymarket-20261221T030000Z.db").write_bytes(b"b")
    (d / "notes.txt").write_text("x")

    assert latest_backup_time(d) == datetime(2026, 12, 21, 3, 0, tzinfo=timezone.utc)
    assert latest_backup_time(tmp_path / "missing") is None


def test_last_due_slot_is_most_recent_schedule_boundary():
    from datetime import datetime, timezone

    from app.services.maintenance import last_due_slot

    tz = timezone.utc
    assert last_due_slot(datetime(2026, 12, 21, 18, 59, tzinfo=tz), 19, 0) == \
        datetime(2026, 12, 20, 19, 0, tzinfo=tz)
    assert last_due_slot(datetime(2026, 12, 21, 19, 0, tzinfo=tz), 19, 0) == \
        datetime(2026, 12, 21, 19, 0, tzinfo=tz)
    assert last_due_slot(datetime(2026, 12, 21, 19, 5, tzinfo=tz), 19, 0) == \
        datetime(2026, 12, 21, 19, 0, tzinfo=tz)


def test_backup_due_after_missed_slot_and_not_due_after_success(tmp_path):
    """计划时刻已过但还没有该时刻之后的备份 → 需要补跑；有则不重复。"""
    from datetime import datetime, timezone

    from app.services.maintenance import backup_due

    backups = tmp_path / "backups"
    now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)  # 最近计划时刻 = 12-20 19:00

    assert backup_due(backups, now, 19, 0) is True  # 目录还不存在

    backups.mkdir()
    (backups / "polymarket-20261220T180000Z.db").write_bytes(b"old")
    assert backup_due(backups, now, 19, 0) is True  # 上一次备份在计划时刻之前

    (backups / "polymarket-20261220T190000Z.db").write_bytes(b"slot")
    assert backup_due(backups, now, 19, 0) is False

    # 过了一天，同一次计划时刻又到了 → 再次需要备份
    next_day = datetime(2026, 12, 21, 19, 1, tzinfo=timezone.utc)
    assert backup_due(backups, next_day, 19, 0) is True


def test_retention_schedule_follows_backup_across_hour_and_day_boundary():
    from app.services.maintenance import retention_schedule

    assert retention_schedule(19, 0) == (19, 30)
    assert retention_schedule(19, 45) == (20, 15)  # 不能停在 19:15 抢在备份前面
    assert retention_schedule(23, 50) == (0, 20)
    assert retention_schedule(19, 30) == (20, 0)


def test_retention_due_after_missed_slot_and_not_due_after_success(session, clock):
    from datetime import datetime, timezone

    from app.services.maintenance import retention_due

    now = clock.now()  # 2026-12-19 12:00 UTC → 最近计划时刻 12-18 19:30
    assert retention_due(session, now, 19, 30) is True
    _job(session, "retention", "2026-12-18T19:29:59.000Z", status="SUCCESS")
    assert retention_due(session, now, 19, 30) is True  # 计划时刻之前不算
    _job(session, "retention", "2026-12-18T19:30:00.000Z", status="SUCCESS")
    assert retention_due(session, now, 19, 30) is False
    _job(session, "retention", "2026-12-19T11:00:00.000Z", status="FAILED")
    assert retention_due(session, now, 19, 30) is False
    assert retention_due(session, datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc), 19, 30) is True


def test_backup_failure_keeps_preexisting_file_with_same_name(tmp_path, clock, monkeypatch):
    """同名有效备份先存在时，一次失败的写入不得把它删掉。"""
    src = tmp_path / "polymarket.db"
    _seed_db(src)
    backups = tmp_path / "backups"
    backups.mkdir()
    existing = backups / backup_filename(clock.now())
    existing.write_bytes(b"pre-existing valid backup")
    real_connect = sqlite3.connect

    def fake_connect(target, *args, **kwargs):
        if str(target).startswith("file:"):
            return real_connect(target, *args, **kwargs)
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr("app.services.maintenance.sqlite3.connect", fake_connect)
    out = BackupService(src, backups, keep=7, clock=clock).run_once()

    assert out["ok"] is False
    assert existing.read_bytes() == b"pre-existing valid backup"


# ---------- 条件单空跑保护 ----------

def _make_position(session, clock, book, market, qty="10"):
    from app.models import Trade

    ts = "2026-12-19T11:00:00.000Z"
    t = Trade(book_id=book.id, market_id=market.id, token_id="TOK-YES", outcome="YES",
              side="BUY", price="0.40", size=qty, fee="0", fee_asset="USDC",
              liquidity_role="MAKER", source="APP", simulated=1, traded_at=ts, created_at=ts)
    session.add(t)
    session.flush()
    PositionService(session, clock).apply_fill(t)


def _conditional_service(session, clock, settings, runtime, config, market):
    from app.services.conditional import ConditionalOrderService
    from app.services.market import MarketService
    from app.services.orders import OrderService

    ms = MarketService(session, None, clock)
    orders = OrderService(session, settings, runtime, config, ms, clock)
    return ConditionalOrderService(session, settings, runtime, config, ms, clock,
                                   order_service=orders)


def test_has_active_conditional_orders_false_when_empty(session, clock, settings, runtime, config):
    from app.services.conditional import has_active_conditional_orders

    assert has_active_conditional_orders(session) is False


def test_has_active_conditional_orders_true_for_active(
        session, clock, settings, runtime, config, market, paper_book):
    from app.services.conditional import has_active_conditional_orders

    _make_position(session, clock, paper_book, market)
    svc = _conditional_service(session, clock, settings, runtime, config, market)
    svc.create(book_id=paper_book.id, market_id=market.id, token_id="TOK-YES",
               type="TAKE_PROFIT", size="5", trigger_price="0.80")
    assert has_active_conditional_orders(session) is True


def test_has_active_conditional_orders_false_for_terminal_only(
        session, clock, settings, runtime, config, market, paper_book):
    """已取消/已完成的条件单不算活跃，不应让任务继续每 5 秒空跑。"""
    from app.services.conditional import has_active_conditional_orders

    _make_position(session, clock, paper_book, market)
    svc = _conditional_service(session, clock, settings, runtime, config, market)
    co = svc.create(book_id=paper_book.id, market_id=market.id, token_id="TOK-YES",
                    type="TAKE_PROFIT", size="5", trigger_price="0.80")
    svc.cancel(co.id)
    assert has_active_conditional_orders(session) is False


def test_conditional_job_skips_job_run_when_nothing_active(
        session, clock, settings, runtime, config):
    """空跑时不落 job_runs，避免每天约 1.7 万行无用日志。

    HeartbeatService.record_job 会先插入 RUNNING 行再执行函数，所以判断必须在
    调用 record_job 之前完成——run_conditional_cycle 负责这一点。
    """
    from app.services.conditional import run_conditional_cycle

    svc = _conditional_service(session, clock, settings, runtime, config, None)
    out = run_conditional_cycle(session, config, clock, svc)

    assert out is None
    assert session.scalars(select(JobRun)).all() == []


def test_process_when_active_returns_none_without_writing_anything(
        session, clock, settings, runtime, config):
    """被直接调用时也不产生副作用（不落 job_runs、不改业务表）。"""
    svc = _conditional_service(session, clock, settings, runtime, config, None)
    assert svc.process_when_active() is None
    assert session.scalars(select(JobRun)).all() == []


def test_conditional_job_records_job_run_when_active(
        session, clock, settings, runtime, config, market, paper_book):
    from app.services.conditional import run_conditional_cycle

    _make_position(session, clock, paper_book, market)
    svc = _conditional_service(session, clock, settings, runtime, config, market)
    svc.create(book_id=paper_book.id, market_id=market.id, token_id="TOK-YES",
               type="TAKE_PROFIT", size="5", trigger_price="0.80")

    out = run_conditional_cycle(session, config, clock, svc)

    assert out is not None
    jobs = session.scalars(select(JobRun)).all()
    assert len(jobs) == 1 and jobs[0].job_name == "conditional_check"
    assert jobs[0].status == "SUCCESS"


def test_backup_leaves_no_sidecar_files(tmp_path, clock):
    """备份与校验不得在备份目录留下 -wal / -shm 副作用文件。"""
    src = tmp_path / "polymarket.db"
    _seed_db(src)
    backups = tmp_path / "backups"
    out = BackupService(src, backups, keep=7, clock=clock).run_once()
    assert out["ok"] is True
    names = sorted(p.name for p in backups.iterdir())
    assert names == [Path(out["path"]).name], names


def test_prune_backups_removes_sidecar_files_of_pruned_backups(tmp_path):
    """轮转时连同被删备份的 -wal / -shm 一起清掉。"""
    backups = tmp_path / "backups"
    backups.mkdir()
    for name in ("polymarket-20261201T000000Z.db", "polymarket-20261202T000000Z.db"):
        (backups / name).write_bytes(b"x")
        (backups / (name + "-wal")).write_bytes(b"")
        (backups / (name + "-shm")).write_bytes(b"")
    (backups / "polymarket-before-manual.db-wal").write_bytes(b"")

    removed = prune_backups(backups, keep=1)

    assert removed == 1
    names = sorted(p.name for p in backups.iterdir())
    assert names == ["polymarket-20261202T000000Z.db",
                     "polymarket-20261202T000000Z.db-shm",
                     "polymarket-20261202T000000Z.db-wal",
                     "polymarket-before-manual.db-wal"]
