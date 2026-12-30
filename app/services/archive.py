"""数据存档服务（DAT-01/02）：市场、盘口与行情快照落库。"""
from __future__ import annotations

import logging
import json
from typing import Any

from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock, now_iso
from app.config import Settings
from app.models import JobRun, MarketSnapshot
from app.money import money_str, q8
from app.services.config_service import ConfigService
from app.services.market import MarketService, parse_gamma_market

logger = logging.getLogger(__name__)

class ArchiveService:
    def __init__(self, session: Session, settings: Settings, markets: MarketService,
                 config: ConfigService, clock: Clock | None = None) -> None:
        self.session = session
        self.settings = settings
        self.markets = markets
        self.config = config
        self.clock = clock or SystemClock()

    def run_once(self, job_name: str = "archive_snapshots") -> dict[str, Any]:
        ts = now_iso(self.clock)
        job = JobRun(job_name=job_name, started_at=ts, status="RUNNING", created_at=ts)
        self.session.add(job)
        self.session.flush()
        try:
            stats = self._archive()
            job.status = "SUCCESS"
            job.stats_json = json.dumps(stats, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            logger.exception("archive job failed: %s", job_name)
            job.status = "FAILED"
            job.error = "ARCHIVE_FAILED"
            stats = {"error": "ARCHIVE_FAILED"}
        job.finished_at = now_iso(self.clock)
        self.session.flush()
        return stats

    def _archive(self) -> dict[str, Any]:
        if self.markets.public is None:
            raise RuntimeError("public client not configured")
        top_n = self.config.get_int("archive_top_markets")
        book_n = self.config.get_int("archive_book_tokens")
        raw_markets = self.markets.public.list_markets(closed=False, limit=top_n)
        stats = {"markets": 0, "tokens": 0, "market_snapshots": 0, "orderbook_snapshots": 0}
        booked = 0
        for raw in raw_markets:
            if not self.markets.passes_market_filter_raw(raw):
                continue
            parsed = parse_gamma_market(raw)
            if parsed is None:
                continue
            market = self.markets.upsert_raw(raw)
            stats["markets"] += 1
            tokens = parsed["tokens"]
            for tid, outcome, _idx in tokens:
                stats["tokens"] += 1
                book = None
                if booked < book_n:
                    try:
                        book = self.markets.public.get_book(tid)
                        self.markets.save_book_snapshot(book, now_iso(self.clock))
                        stats["orderbook_snapshots"] += 1
                        booked += 1
                    except Exception:  # noqa: BLE001
                        book = None
                best_bid = book.best_bid if book else None
                best_ask = book.best_ask if book else None
                midpoint = q8((best_bid + best_ask) / 2) if (best_bid is not None and best_ask is not None) else None
                spread = q8(best_ask - best_bid) if (best_bid is not None and best_ask is not None) else None
                row = MarketSnapshot(
                    market_id=market.id, token_id=tid, ts=now_iso(self.clock),
                    best_bid=money_str(best_bid) if best_bid is not None else None,
                    best_ask=money_str(best_ask) if best_ask is not None else None,
                    midpoint=money_str(midpoint) if midpoint is not None else None,
                    last_trade_price=str(raw.get("lastTradePrice")) if raw.get("lastTradePrice") is not None else None,
                    spread=money_str(spread) if spread is not None else None,
                    volume_24h=str(raw.get("volume24hr")) if raw.get("volume24hr") is not None else None,
                    liquidity=str(raw.get("liquidityNum")) if raw.get("liquidityNum") is not None else None,
                    raw_json=json.dumps(raw, ensure_ascii=False), created_at=now_iso(self.clock),
                )
                self.session.add(row)
                stats["market_snapshots"] += 1
        self.session.flush()
        return stats
