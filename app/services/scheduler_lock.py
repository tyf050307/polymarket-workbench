"""单实例调度锁（scheduler_lock）。见 02 §4、08 Phase 1 验收。"""
from __future__ import annotations

import uuid

from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock, iso, now_iso, parse_iso
from app.models import SchedulerLock

LOCK_NAME = "scheduler"


class LockHeldError(RuntimeError):
    """另一个存活实例持有调度锁，必须 fail fast 退出。"""


class SchedulerLockService:
    def __init__(self, session: Session, clock: Clock | None = None,
                 ttl_sec: int = 30, owner_id: str | None = None) -> None:
        self.session = session
        self.clock = clock or SystemClock()
        self.ttl_sec = ttl_sec
        self.owner_id = owner_id or str(uuid.uuid4())

    def get_row(self) -> SchedulerLock | None:
        return self.session.get(SchedulerLock, LOCK_NAME)

    def _is_expired(self, row: SchedulerLock) -> bool:
        hb = parse_iso(row.heartbeat_at)
        if hb is None:
            return True
        age = (self.clock.now() - hb).total_seconds()
        return age > self.ttl_sec

    def acquire(self) -> bool:
        """获取锁。失败抛 LockHeldError；心跳过期的锁可被接管。返回是否发生接管。"""
        row = self.get_row()
        ts = now_iso(self.clock)
        if row is None:
            self.session.add(SchedulerLock(lock_name=LOCK_NAME, owner_id=self.owner_id,
                                           acquired_at=ts, heartbeat_at=ts))
            self.session.flush()
            return False
        if row.owner_id == self.owner_id:
            row.heartbeat_at = ts
            self.session.flush()
            return False
        if not self._is_expired(row):
            raise LockHeldError(
                f"调度锁被实例 {row.owner_id} 持有（heartbeat={row.heartbeat_at}），本实例拒绝启动"
            )
        # 心跳过期 → 接管
        row.owner_id = self.owner_id
        row.acquired_at = ts
        row.heartbeat_at = ts
        self.session.flush()
        return True

    def heartbeat(self) -> None:
        row = self.get_row()
        if row is None or row.owner_id != self.owner_id:
            raise LockHeldError("本实例不持有调度锁")
        row.heartbeat_at = now_iso(self.clock)
        self.session.flush()

    def release(self) -> None:
        row = self.get_row()
        if row is not None and row.owner_id == self.owner_id:
            self.session.delete(row)
            self.session.flush()
