"""数据维护：保留期清理与数据库备份（03 §2.8）。

本模块只删除日志与行情快照（`job_runs`、`market_snapshots`、`orderbook_snapshots`），
绝不触碰资金、订单、成交、审计与告警表。保留天数与备份份数全部来自 `app_config`，
不在逻辑中硬编码。
"""
from __future__ import annotations

import logging
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock, iso, parse_iso
from app.models import JobRun, MarketSnapshot, OrderbookSnapshot
from app.services.config_service import ConfigService

# 仅匹配本服务自己生成的备份文件名，避免轮转时误删手工备份
BACKUP_NAME_RE = re.compile(r"^polymarket-\d{8}T\d{6}Z\.db$")

logger = logging.getLogger(__name__)

def backup_filename(when: datetime) -> str:
    """UTC 时间戳命名，字典序即时间序，便于按文件名轮转。"""
    return f"polymarket-{when.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.db"


def prune_backups(directory: Path, *, keep: int) -> int:
    """只保留最新 keep 份本服务生成的备份；返回删除份数。

    仅匹配 `polymarket-<UTC时间戳>.db`，手工备份（`polymarket-before-*.db`）与
    其它文件一律不动。
    """
    if keep < 1 or not directory.is_dir():
        return 0
    own = sorted((p for p in directory.iterdir()
                  if p.is_file() and BACKUP_NAME_RE.match(p.name)),
                 key=lambda p: p.name)
    removed = 0
    for stale in own[:-keep]:
        try:
            stale.unlink()
            removed += 1
        except OSError:
            continue
        # 连同该备份的 -wal / -shm 附属文件一起清掉，避免留下孤儿文件
        for suffix in ("-wal", "-shm"):
            sidecar = stale.with_name(stale.name + suffix)
            try:
                sidecar.unlink(missing_ok=True)
            except OSError:
                continue
    return removed


def latest_backup_time(directory: Path) -> datetime | None:
    """备份目录中最新一份本服务生成备份的 UTC 时间（按文件名时间戳）；没有则 None。

    只认 `polymarket-<UTC时间戳>.db`，手工备份与其它文件不算。
    """
    if not directory.is_dir():
        return None
    latest: datetime | None = None
    for p in directory.iterdir():
        if not (p.is_file() and BACKUP_NAME_RE.match(p.name)):
            continue
        stamp = p.name[len("polymarket-"):-len(".db")]
        try:
            when = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if latest is None or when > latest:
            latest = when
    return latest


def last_due_slot(now: datetime, hour: int, minute: int) -> datetime:
    """不晚于 now 的最近一次每日 hour:minute（UTC）计划时刻。"""
    now_utc = now.astimezone(timezone.utc)
    slot = now_utc.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if slot > now_utc:
        slot -= timedelta(days=1)
    return slot


def backup_due(directory: Path, now: datetime, hour: int, minute: int) -> bool:
    """最近一次计划时刻（含）之后是否还没有成功备份文件。

    进程停机错过计划时刻时，下次检查会返回 True 从而补跑；已有则不重复。
    """
    latest = latest_backup_time(directory)
    return latest is None or latest < last_due_slot(now, hour, minute)


def retention_schedule(backup_hour: int, backup_minute: int) -> tuple[int, int]:
    """保留期清理的 (UTC 小时, 分钟)：总在备份之后 30 分钟，跨小时/跨日正确进位。"""
    total = (backup_hour * 60 + backup_minute + 30) % (24 * 60)
    return divmod(total, 60)


def retention_due(session: Session, now: datetime, hour: int, minute: int) -> bool:
    """最近一次计划时刻（含）之后是否还没有成功的 retention 运行记录。"""
    last = session.scalar(
        select(JobRun.started_at)
        .where(JobRun.job_name == "retention", JobRun.status == "SUCCESS")
        .order_by(JobRun.started_at.desc())
        .limit(1)
    )
    if last is None:
        return True
    when = parse_iso(last)
    return when is None or when < last_due_slot(now, hour, minute)

class RetentionService:
    def __init__(self, session: Session, config: ConfigService, clock: Clock | None = None) -> None:
        self.session = session
        self.config = config
        self.clock = clock or SystemClock()

    def _cutoff(self, key: str) -> str | None:
        """保留天数对应的 UTC 截止时间（ISO）；0 或非正数表示不清理。"""
        days = self.config.get_int(key)
        if days <= 0:
            return None
        return iso(self.clock.now() - timedelta(days=days))

    def run_once(self) -> dict[str, int]:
        """删除超过保留期的日志与快照行；返回各表删除条数。

        截止时间用 ISO 字符串比较（库内时间戳均为定长 UTC ISO，字典序即时间序）。
        """
        stats = {"job_runs": 0, "market_snapshots": 0, "orderbook_snapshots": 0}

        snap_cut = self._cutoff("retention_days")
        if snap_cut is not None:
            r = self.session.execute(
                delete(MarketSnapshot).where(MarketSnapshot.ts < snap_cut)
            )
            stats["market_snapshots"] = r.rowcount or 0
            r = self.session.execute(
                delete(OrderbookSnapshot).where(OrderbookSnapshot.ts < snap_cut)
            )
            stats["orderbook_snapshots"] = r.rowcount or 0

        ok_cut = self._cutoff("job_runs_retention_days")
        fail_cut = self._cutoff("job_runs_failed_retention_days")
        if ok_cut is not None:
            r = self.session.execute(
                delete(JobRun).where(JobRun.started_at < ok_cut, JobRun.status != "FAILED")
            )
            stats["job_runs"] += r.rowcount or 0
        if fail_cut is not None:
            r = self.session.execute(
                delete(JobRun).where(JobRun.started_at < fail_cut, JobRun.status == "FAILED")
            )
            stats["job_runs"] += r.rowcount or 0

        self.session.flush()
        return stats


class BackupService:
    def __init__(self, db_path: Path | str, backup_dir: Path | str, *, keep: int,
                 clock: Clock | None = None, enabled: bool = True) -> None:
        self.db_path = Path(db_path)
        self.backup_dir = Path(backup_dir)
        self.keep = keep
        self.clock = clock or SystemClock()
        self.enabled = enabled

    def run_once(self) -> dict[str, Any]:
        """SQLite 在线备份（`sqlite3.backup`，不阻塞读写、不需停服务）。

        失败只返回 `ok=False` 与原因，不抛异常，避免拖垮调度任务。
        """
        if not self.enabled:
            return {"ok": False, "skipped": True, "error": "backup disabled"}
        # 配置错误必须响：备份目录不得是源库所在目录，否则可能误覆盖源库。
        # 这类参数错误直接抛，不归入下面的运维故障兜底。
        if self.backup_dir.resolve() == self.db_path.resolve().parent:
            raise ValueError("备份目录必须与源数据库目录分开")
        target: Path | None = None
        target_existed = False
        try:
            if not self.db_path.exists():
                raise FileNotFoundError(f"源数据库不存在: {self.db_path}")
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            target = self.backup_dir / backup_filename(self.clock.now())
            target_existed = target.exists()
            src = sqlite3.connect(f"file:{self.db_path.as_posix()}?mode=ro", uri=True)
            try:
                dst = sqlite3.connect(target.as_posix())
                try:
                    with dst:
                        src.backup(dst)
                finally:
                    dst.close()
            finally:
                src.close()
            # 备份必须可读且完整，否则等于没备份。
            # 用 immutable=1 打开：只读校验不得在备份目录生成 -wal / -shm 副作用文件。
            chk = sqlite3.connect(f"file:{target.as_posix()}?mode=ro&immutable=1", uri=True)
            try:
                verdict = chk.execute("pragma integrity_check").fetchone()[0]
            finally:
                chk.close()
            if verdict != "ok":
                raise RuntimeError(f"备份完整性校验失败: {verdict}")
            pruned = prune_backups(self.backup_dir, keep=self.keep)
            return {"ok": True, "path": str(target), "size_bytes": target.stat().st_size,
                    "pruned": pruned, "at": iso(self.clock.now())}
        except Exception as exc:  # noqa: BLE001
            # 半成品文件不能留在备份目录：文件名符合自身命名规则，轮转会把它当成有效备份。
            # 同名文件在本次写入前就存在时不动它（可能是之前一次成功备份）。
            if target is not None and not target_existed:
                for stale in (target, target.with_name(target.name + "-wal"),
                              target.with_name(target.name + "-shm")):
                    try:
                        stale.unlink(missing_ok=True)
                    except OSError:
                        pass
            logger.exception("backup failed")
            return {"ok": False, "error": "BACKUP_FAILED",
                    "at": iso(self.clock.now())}
