"""应用上下文：装配设置、数据库、运行时状态、适配器与服务。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.adapters.polymarket_public import PolymarketPublicClient
from app.clock import Clock, SystemClock
from app.config import Settings
from app.db import init_schema, make_engine, make_session_factory
from app.runtime import RuntimeState
from app.services.account import AccountService
from app.services.config_service import ConfigService


@dataclass
class AppContext:
    settings: Settings
    clock: Clock
    engine: Engine
    session_factory: sessionmaker[Session]
    runtime: RuntimeState
    public: PolymarketPublicClient | None
    clob_factory: Callable[[Settings], Any] | None = None
    llm_factory: Callable[[str, str], Any] | None = None
    scheduler: Any = None
    lock_service: Any = None
    scheduler_lock_error: str | None = None
    settings_paths: dict[str, Any] = field(default_factory=dict)
    live_cache: dict[str, Any] = field(default_factory=dict)
    scan_cache: dict[str, Any] = field(default_factory=dict)

    def new_session(self) -> Session:
        return self.session_factory()

    def config(self, session: Session) -> ConfigService:
        svc = ConfigService(session, self.clock)
        svc.ensure_defaults()
        return svc


def run_alembic_upgrade(db_path: str, root: Path) -> None:
    from alembic import command
    from alembic.config import Config as AlembicConfig

    cfg = AlembicConfig(str(root / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{Path(db_path).as_posix()}")
    cfg.set_main_option("script_location", str(root / "alembic"))
    command.upgrade(cfg, "head")


def bootstrap(settings: Settings, *, clock: Clock | None = None, public: PolymarketPublicClient | None = None,
              clob_factory: Callable[[Settings], Any] | None = None,
              llm_factory: Callable[[str, str], Any] | None = None,
              run_migrations: bool = True, project_root: Path | None = None) -> AppContext:
    root = project_root or Path(__file__).resolve().parents[1]
    engine = make_engine(settings.db_path)
    if run_migrations:
        run_alembic_upgrade(settings.db_path, root)
    else:
        init_schema(engine)
    sf = make_session_factory(engine)
    clk = clock or SystemClock()
    runtime = RuntimeState(clock=clk, a09_verified=bool(settings.a09_verified))
    public_client = public if public is not None else PolymarketPublicClient(settings)
    ctx = AppContext(
        settings=settings, clock=clk, engine=engine, session_factory=sf, runtime=runtime,
        public=public_client, clob_factory=clob_factory, llm_factory=llm_factory,
    )
    with sf() as s:
        cfg = ConfigService(s, clk)
        cfg.ensure_defaults()
        acc = AccountService(s, settings, runtime, cfg, public_client, clk)
        book = acc.ensure_paper_book()
        runtime.paper_book_id = book.id
        s.commit()
    return ctx
