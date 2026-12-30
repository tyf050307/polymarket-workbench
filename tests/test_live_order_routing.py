"""Protocol V2 市场（Gamma version=v2）实盘下单路由与明确拒单处理。"""
from __future__ import annotations

import json
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from app.adapters.polymarket_clob import PolymarketClobAdapter, SignedOrderDTO
from app.config import Settings
from app.models import Market, MarketToken, Order, TradingBook
from app.money import D
from app.services.market import MarketService
from app.services.orders import OrderService, is_v2_market, v2_position_id

FUNDER = "0x1111111111111111111111111111111111111111"
KEY = "0x" + "11" * 32


class FakeLiveAdapter:
    def __init__(self, *, post_result=None, post_exc=None):
        self.create_calls: list[dict] = []
        self.hash_calls: list[dict] = []
        self.post_result = post_result
        self.post_exc = post_exc
        self.posted = 0

    def create_signed_order(self, **kwargs):
        self.create_calls.append(kwargs)
        version = 3 if kwargs.get("position_id") else 2
        return SimpleNamespace(raw={"tokenId": kwargs.get("position_id") or kwargs["token_id"]},
                               version=version)

    def compute_order_hash(self, raw, *, neg_risk, version=None):
        self.hash_calls.append({"raw": raw, "neg_risk": neg_risk, "version": version})
        return "0xlocalhash"

    def post_signed_order(self, signed, order_type="GTC"):
        self.posted += 1
        if self.post_exc is not None:
            raise self.post_exc
        return self.post_result


def _live_setup(session, settings, runtime, market, raw_json):
    market.raw_json = json.dumps(raw_json, ensure_ascii=False)
    book = TradingBook(mode="LIVE", name="真实", initial_capital=None, base_currency="USDC",
                       created_at=market.created_at, is_active=1)
    session.add(book)
    session.flush()
    token = session.get(MarketToken, "TOK-YES")
    runtime.mode = "LIVE"
    runtime.a09_verified = True
    st = settings.model_copy(update={
        "allow_live_trading": True, "a09_verified": True,
        "live_manual_approval": True, "poly_funder_address": FUNDER,
    })
    order = Order(
        client_order_id="live-v2-1", book_id=book.id, market_id=market.id, token_id=token.token_id,
        outcome="YES", side="BUY", order_type="FAK", price="0.39000000", size="5.00000000",
        filled_size="0.00000000", fee_paid="0.00000000", status="SUBMITTING", source="APP",
        simulated=0, created_at=market.created_at, updated_at=market.created_at,
    )
    session.add(order)
    session.flush()
    return st, order, token


def _svc(session, st, runtime, config, clock, fake_public, adapter):
    return OrderService(session, st, runtime, config, MarketService(session, fake_public, clock),
                        clock, clob_factory=lambda _s: adapter)


def test_v2_market_uses_position_id_and_v3_hash_and_4xx_rejection_is_rejected_not_unknown(
        session, clock, settings, runtime, config, fake_public, market):
    raw = {"version": "v2", "outcomes": ["Yes", "No"],
           "clobTokenIds": ["TOK-YES", "TOK-NO"], "positionIds": ["POS-YES", "POS-NO"]}
    st, order, token = _live_setup(session, settings, runtime, market, raw)
    assert is_v2_market(market) and v2_position_id(market, token) == "POS-YES"
    adapter = FakeLiveAdapter(post_result={
        "success": False, "http_status": 400,
        "errorMsg": "{'error': 'invalid POLY_1271 signature: signature does not match order hash'}",
    })
    svc = _svc(session, st, runtime, config, clock, fake_public, adapter)
    svc._submit_live(order, market, token, D("0.39"), D("5"), D("0.01"))
    assert adapter.create_calls[0]["position_id"] == "POS-YES"
    assert adapter.hash_calls[0]["version"] == 3
    assert order.status == "REJECTED"
    assert order.status != "UNKNOWN"
    assert "invalid POLY_1271 signature" in (order.last_error or "")
    assert adapter.posted == 1


def test_v2_market_without_position_ids_is_rejected_locally(
        session, clock, settings, runtime, config, fake_public, market):
    raw = {"version": "v2", "outcomes": ["Yes", "No"], "clobTokenIds": ["TOK-YES", "TOK-NO"]}
    st, order, token = _live_setup(session, settings, runtime, market, raw)
    adapter = FakeLiveAdapter(post_result={"success": True})
    svc = _svc(session, st, runtime, config, clock, fake_public, adapter)
    svc._submit_live(order, market, token, D("0.39"), D("5"), D("0.01"))
    assert order.status == "REJECTED"
    assert adapter.create_calls == [] and adapter.posted == 0


def test_legacy_market_still_uses_token_id_and_v2_hash(
        session, clock, settings, runtime, config, fake_public, market):
    raw = {"version": "v1", "outcomes": ["Yes", "No"], "clobTokenIds": ["TOK-YES", "TOK-NO"]}
    st, order, token = _live_setup(session, settings, runtime, market, raw)
    assert not is_v2_market(market) and v2_position_id(market, token) is None
    adapter = FakeLiveAdapter(post_result={"success": True, "orderID": "0xex1"})
    svc = _svc(session, st, runtime, config, clock, fake_public, adapter)
    svc._submit_live(order, market, token, D("0.39"), D("5"), D("0.01"))
    assert adapter.create_calls[0]["position_id"] is None
    assert adapter.hash_calls[0]["version"] == 2
    assert order.status == "OPEN" and order.exchange_order_id == "0xex1"


def test_unknown_still_used_for_timeout_or_transport_error(
        session, clock, settings, runtime, config, fake_public, market):
    st, order, token = _live_setup(session, settings, runtime, market, {"version": "v1"})
    adapter = FakeLiveAdapter(post_exc=TimeoutError("read timeout"))
    svc = _svc(session, st, runtime, config, clock, fake_public, adapter)
    svc._submit_live(order, market, token, D("0.39"), D("5"), D("0.01"))
    assert order.status == "UNKNOWN"


# ---------------- 适配器层 ----------------

class _StubSdkClient:
    def __init__(self):
        self.args = []
        self.options = []
        self.post_calls = 0

    def _ClobClient__resolve_version(self):
        return 2

    def create_order(self, args, options):
        self.args.append(args)
        self.options.append(options)
        return SimpleNamespace(raw=args)

    def post_order(self, raw, order_type=None, post_only=False):
        self.post_calls += 1
        raise self._exc


def _bare_adapter():
    a = PolymarketClobAdapter.__new__(PolymarketClobAdapter)
    a.settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", POLY_FUNDER_ADDRESS=FUNDER,
                          POLY_SIGNATURE_TYPE=3, POLY_PRIVATE_KEY=KEY)
    a._client = _StubSdkClient()
    a._creds_loaded = True
    return a


def test_adapter_create_signed_order_routes_position_id_to_v3():
    a = _bare_adapter()
    dto = a.create_signed_order(token_id="TOK-YES", side="BUY", price=Decimal("0.39"),
                                size=Decimal("5"), tick_size="0.01", neg_risk=True,
                                position_id="POS-YES")
    args = a._client.args[0]
    assert args.position_id == "POS-YES" and args.token_id is None
    assert dto.version == 3 and dto.position_id == "POS-YES"
    old = a.create_signed_order(token_id="TOK-YES", side="BUY", price=Decimal("0.39"),
                                size=Decimal("5"), tick_size="0.01", neg_risk=False)
    assert a._client.args[1].token_id == "TOK-YES" and a._client.args[1].position_id is None
    assert old.version == 2


def test_adapter_post_4xx_returns_rejected_dict_but_transport_error_raises():
    from py_clob_client_v2.exceptions import PolyApiException

    a = _bare_adapter()
    a._client._exc = PolyApiException(httpx.Response(
        400, json={"error": "invalid POLY_1271 signature: signature does not match order hash"}))
    dto = SignedOrderDTO(raw=object(), metadata=None, token_id="T", side="BUY",
                         price="0.39", size="5")
    resp = a.post_signed_order(dto, order_type="FAK")
    assert resp["success"] is False and resp["http_status"] == 400
    assert "invalid POLY_1271 signature" in resp["errorMsg"]

    a._client._exc = PolyApiException(error_msg="Request exception!")  # 传输层/超时：status=None
    with pytest.raises(PolyApiException):
        a.post_signed_order(dto, order_type="FAK")

    a._client._exc = PolyApiException(httpx.Response(500, text="server error"))
    with pytest.raises(PolyApiException):
        a.post_signed_order(dto, order_type="FAK")
