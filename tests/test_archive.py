import json
from pathlib import Path

from sqlalchemy import select

from app.models import JobRun, Market, MarketSnapshot, OrderbookSnapshot
from app.services.archive import ArchiveService
from app.services.market import MarketService
from tests.conftest import make_book


def test_archive_runs_two_cycles(session, clock, settings, config, fake_public):
    raw = json.loads((Path(__file__).parent / "fixtures" / "polymarket" / "gamma_market_sample.json").read_text(encoding="utf-8"))
    fake_public.gamma_markets = [raw]
    tokens = json.loads(raw["clobTokenIds"])
    fake_public.books[tokens[0]] = make_book(clock.now(), token_id=tokens[0],
                                             asks=[("0.003", "100")], bids=[("0.002", "100")])
    config.set("archive_top_markets", 1, "test")
    config.set("archive_book_tokens", 1, "test")
    ms = MarketService(session, fake_public, clock)
    svc = ArchiveService(session, settings, ms, config, clock)
    out1 = svc.run_once()
    out2 = svc.run_once()
    assert out1["markets"] == 1 and out1["market_snapshots"] == 2
    assert out1["orderbook_snapshots"] == 1
    assert out2["markets"] == 1
    jobs = list(session.scalars(select(JobRun)).all())
    assert len(jobs) == 2 and all(j.status == "SUCCESS" for j in jobs)
    assert len(session.scalars(select(MarketSnapshot)).all()) == 4
    assert len(session.scalars(select(OrderbookSnapshot)).all()) == 2
    assert session.scalar(select(Market)) is not None
