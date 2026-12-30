"""进程内运行时状态：交易模式、LIVE 解锁、总开关、对账状态。

重启后：默认 READ_ONLY，LIVE 必须重新解锁（00 §3.16 / 02 §2.3）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from app.clock import Clock, SystemClock


@dataclass
class RuntimeState:
    clock: Clock = field(default_factory=SystemClock)
    mode: str = "READ_ONLY"  # READ_ONLY / PAPER / LIVE
    live_scope: str | None = None  # MANUAL / AUTOMATED
    paper_book_id: str | None = None
    live_book_id: str | None = None
    kill_switch_engaged: bool = False
    recon_status: str = "UNKNOWN"  # OK / MISMATCH / UNKNOWN
    last_reconciled_at: datetime | None = None
    consecutive_failures: int = 0
    last_heartbeat_at: datetime | None = None
    scheduler_running: bool = False
    a09_verified: bool = False

    def reset_live(self) -> None:
        self.mode = "READ_ONLY"
        self.live_scope = None

    def record_reconcile(self, status: str) -> None:
        self.recon_status = status
        self.last_reconciled_at = self.clock.now()

    def recon_is_fresh(self, max_age_sec: int) -> bool:
        if self.last_reconciled_at is None:
            return False
        age = (self.clock.now() - self.last_reconciled_at).total_seconds()
        return 0 <= age <= max_age_sec
