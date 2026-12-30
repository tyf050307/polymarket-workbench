"""手动运行一次存档任务（Phase 0 DAT-01 验证用，只读公开接口）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.adapters.polymarket_public import PolymarketPublicClient  # noqa: E402
from app.clock import SystemClock  # noqa: E402
from app.config import Settings  # noqa: E402
from app.context import bootstrap, run_alembic_upgrade  # noqa: E402
from app.services.archive import ArchiveService  # noqa: E402
from app.services.market import MarketService  # noqa: E402


def main() -> int:
    settings = Settings()
    run_alembic_upgrade(settings.db_path, ROOT)
    ctx = bootstrap(settings, clock=SystemClock(), run_migrations=False, project_root=ROOT)
    with ctx.new_session() as s:
        cfg = ctx.config(s)
        ms = MarketService(s, ctx.public if ctx.public is not None else PolymarketPublicClient(settings), ctx.clock)
        stats = ArchiveService(s, settings, ms, cfg, ctx.clock).run_once("archive_manual")
        s.commit()
    print(json.dumps(stats, ensure_ascii=False))
    return 0 if "error" not in stats else 1


if __name__ == "__main__":
    raise SystemExit(main())
