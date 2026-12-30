from decimal import Decimal

from app.models import Market
from app.config import Settings
from app.services.live_wallet import LiveWalletService


class FakePublic:
    def __init__(self):
        self.calls = 0

    def get_positions(self, user):
        self.calls += 1
        return [
            {
                "condition_id": "0xcond1", "token_id": "T1", "title": "Will X happen?",
                "outcome": "Yes", "current_size": 11.3333, "avg_price": 0.8029,
                "current_price": 0.825, "current_value": 9.35, "unrealized_pnl": 0.25,
                "percent_pnl": 2.7472, "redeemable": False, "end_date": "2027-01-28",
            },
            {
                "condition_id": "0xcond2", "token_id": "T2", "title": "Other market",
                "outcome": "No", "current_size": 5, "avg_price": 0.963,
                "current_price": 0.947, "current_value": 4.735, "unrealized_pnl": -0.08,
                "percent_pnl": -1.66, "redeemable": False, "end_date": "2026-12-26",
            },
            {"condition_id": "0xzero", "token_id": "T3", "title": "Zero", "outcome": "Yes",
             "current_size": 0, "current_value": 0},
        ]

    def get_value(self, user):
        return {"value": 14.085}


class FakeAdapter:
    def get_balance_allowance_collateral(self):
        return {"balance": "10000000"}  # 10.00000 pUSD


class FailingAdapter:
    def get_balance_allowance_collateral(self):
        raise RuntimeError("clob down")


def _settings(funder="0xabc"):
    return Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", POLY_FUNDER_ADDRESS=funder,
                    POLY_SIGNATURE_TYPE=3, HTTP_PROXY="", HTTPS_PROXY="")


def test_snapshot_cash_positions_totals_and_zh_title(session, clock):
    ts = "2026-12-19T12:00:00.000Z"
    session.add(Market(id="0xcond1", question="Will X happen?", question_zh="中文标题X",
                       status="OPEN", neg_risk=0, is_archived=0, updated_at=ts, created_at=ts))
    session.flush()
    pub = FakePublic()
    cache = {}
    svc = LiveWalletService(session, _settings(), pub, lambda s: FakeAdapter(), clock, cache=cache)
    w = svc.snapshot(force=True)
    assert w["available"] is True
    assert w["cash_balance"] == "10.00000000"
    assert w["positions_value"] == "14.08500000"
    assert w["total_equity"] == "24.08500000"
    assert w["positions_count"] == 2  # 0 股持仓被过滤
    first = w["positions"][0]
    assert first["title_zh"] == "中文标题X" and first["title"] == "Will X happen?"
    assert first["current_value"] == "9.35000000"
    assert first["size"] == "11.33330000"
    assert w["errors"] == []
    # 缓存：第二次不调用 Data API
    calls = pub.calls
    w2 = svc.snapshot()
    assert pub.calls == calls
    assert w2["total_equity"] == "24.08500000"
    # force 刷新会重新调用
    svc.snapshot(force=True)
    assert pub.calls == calls + 1


def test_snapshot_clob_error_still_returns_positions(session, clock):
    pub = FakePublic()
    svc = LiveWalletService(session, _settings(), pub, lambda s: FailingAdapter(), clock, cache={})
    w = svc.snapshot(force=True)
    assert w["available"] is True
    assert w["cash_balance"] is None
    assert w["total_equity"] is None
    assert w["positions_count"] == 2
    assert any("pUSD 余额查询失败" in e for e in w["errors"])


def test_snapshot_falls_back_to_stale_cache_on_outage(session, clock):
    pub = FakePublic()
    svc = LiveWalletService(session, _settings(), pub, lambda s: FakeAdapter(), clock, cache={})
    good = svc.snapshot(force=True)
    assert good["cash_balance"] == "10.00000000" and good["positions_count"] == 2

    class DownPublic:
        def get_positions(self, user):
            raise RuntimeError("network down")

        def get_value(self, user):
            raise RuntimeError("network down")

    svc.public = DownPublic()
    svc.clob_factory = lambda s: FailingAdapter()
    stale = svc.snapshot(force=True)
    assert stale.get("stale") is True
    assert stale["cash_balance"] == "10.00000000"
    assert stale["positions_count"] == 2
    assert stale["errors"] and all("network down" not in e for e in stale["errors"])


def test_snapshot_no_funder(session, clock):
    svc = LiveWalletService(session, _settings(funder=""), FakePublic(), None, clock, cache={})
    w = svc.snapshot(force=True)
    assert w["available"] is False
    assert w["positions"] == []
