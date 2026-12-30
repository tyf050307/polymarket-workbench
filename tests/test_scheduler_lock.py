import pytest

from app.clock import FixedClock
from app.services.scheduler_lock import LockHeldError, SchedulerLockService


def test_single_instance_lock_and_takeover(session, clock):
    a = SchedulerLockService(session, clock, ttl_sec=30, owner_id="A")
    b = SchedulerLockService(session, clock, ttl_sec=30, owner_id="B")
    assert a.acquire() is False
    with pytest.raises(LockHeldError):
        b.acquire()
    # 心跳新鲜期内仍拒绝
    clock.advance(10)
    a.heartbeat()
    with pytest.raises(LockHeldError):
        b.acquire()
    # 心跳过期 → 可接管
    clock.advance(31)
    assert b.acquire() is True
    with pytest.raises(LockHeldError):
        a.heartbeat()
    b.heartbeat()
    b.release()
    c = SchedulerLockService(session, clock, ttl_sec=30, owner_id="C")
    assert c.acquire() is False  # 锁已释放，重新获取
