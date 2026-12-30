import json
from decimal import Decimal
from pathlib import Path

import httpx

from app.adapters.polymarket_public import PolymarketPublicClient, parse_json_list_field
from app.config import Settings
from app.services.market import parse_gamma_market

FIX = Path(__file__).parent / "fixtures" / "polymarket"


def _load(name):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def test_gamma_market_fixture_parsing():
    raw = _load("gamma_market_sample.json")
    parsed = parse_gamma_market(raw)
    assert parsed is not None
    assert parsed["id"] == raw["conditionId"]
    assert parsed["tick_size"] == "0.001"
    assert parsed["min_order_size"] == "5"
    assert parsed["neg_risk"] == 0
    assert parsed["fees_enabled"] == 1
    assert parsed["fee_rate"] == "0.01000000"
    assert len(parsed["tokens"]) == 2
    assert parsed["tokens"][0][1] == "YES"
    assert parse_json_list_field(raw, "outcomePrices") == ["0.0025", "0.9975"]


def test_clob_book_fixture_parsing():
    raw = _load("clob_book_sample.json")
    book = PolymarketPublicClient.parse_book("3233", raw)
    assert book.best_bid == Decimal("0.002")
    assert len(book.bids) == 2 and len(book.asks) >= 2
    assert book.asks[0].price == Decimal("0.999")
    assert book.ts_ms == 1797681234765


def test_gamma_resolved_lookup_uses_repeated_params():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        return httpx.Response(200, json=[{"id": "m1", "conditionId": "0xabc"}])

    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", HTTP_PROXY="", HTTPS_PROXY="")
    client = PolymarketPublicClient(settings, transport=httpx.MockTransport(handler))
    res = client.get_market_by_condition("0xabc", closed_only=True)
    assert res["id"] == "m1"
    q = calls[0].params.multi_items()
    assert ("condition_ids", "0xabc") in q
    assert ("closed", "true") in q
    # 不能逗号拼接
    assert all("," not in v for _, v in q)


def test_public_client_parses_midpoint_and_fee_rate():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/midpoint":
            return httpx.Response(200, json={"mid": "0.55"})
        if request.url.path == "/fee-rate":
            return httpx.Response(200, json={"base_fee": 1000})
        if request.url.path == "/tick-size":
            return httpx.Response(200, json={"minimum_tick_size": 0.01})
        return httpx.Response(404, text="not found")

    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", HTTP_PROXY="", HTTPS_PROXY="")
    client = PolymarketPublicClient(settings, transport=httpx.MockTransport(handler))
    assert client.get_midpoint("tok") == Decimal("0.55")
    assert client.get_fee_rate_bps("tok") == 1000
    assert client.get_tick_size("tok") == Decimal("0.01")


def test_gamma_list_markets_passes_locale_param():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        return httpx.Response(200, json=[])

    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", HTTP_PROXY="", HTTPS_PROXY="")
    client = PolymarketPublicClient(settings, transport=httpx.MockTransport(handler))
    client.list_markets(closed=False, limit=10, offset=0, order="volume24hr",
                        ascending=False, locale="zh")
    assert calls and calls[0].params.get("locale") == "zh"


def test_public_client_retries_transient_transport_errors(monkeypatch):
    """经代理偶发 SSL EOF 等传输层错误应自动重试（存档任务曾 17 次因此失败）。"""
    calls = {"n": 0}
    sleeps = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ConnectError("[SSL: UNEXPECTED_EOF_WHILE_READING]")
        return httpx.Response(200, json=[{"id": "m1"}])

    monkeypatch.setattr("app.adapters.polymarket_public.time.sleep", lambda s: sleeps.append(s))
    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", HTTP_PROXY="", HTTPS_PROXY="")
    client = PolymarketPublicClient(settings, transport=httpx.MockTransport(handler))
    assert client.list_markets(closed=False, limit=1) == [{"id": "m1"}]
    assert calls["n"] == 3 and len(sleeps) == 2


def test_public_client_raises_after_retries_exhausted(monkeypatch):
    import pytest

    from app.errors import ExchangeError

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("[SSL: UNEXPECTED_EOF_WHILE_READING]")

    monkeypatch.setattr("app.adapters.polymarket_public.time.sleep", lambda s: None)
    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", HTTP_PROXY="", HTTPS_PROXY="")
    client = PolymarketPublicClient(settings, transport=httpx.MockTransport(handler))
    with pytest.raises(ExchangeError) as ei:
        client.get_ok()
    assert len(calls) == 3 and "ConnectError" in str(ei.value)


def test_public_client_does_not_retry_http_errors(monkeypatch):
    import pytest

    from app.errors import ExchangeError

    calls = []
    sleeps = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(500, text="server error")

    monkeypatch.setattr("app.adapters.polymarket_public.time.sleep", lambda s: sleeps.append(s))
    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", HTTP_PROXY="", HTTPS_PROXY="")
    client = PolymarketPublicClient(settings, transport=httpx.MockTransport(handler))
    with pytest.raises(ExchangeError):
        client.get_ok()
    assert len(calls) == 1 and sleeps == []


def test_llm_client_error_includes_finish_reason_on_unparseable_json():
    import pytest

    from app.adapters.llm import LLMError, OpenAICompatClient

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{
            "message": {"content": "{not valid json"},
            "finish_reason": "stop",
        }], "usage": {}})

    client = OpenAICompatClient(base_url="https://example.invalid", api_key="k", model="m",
                                provider="deepseek", transport=httpx.MockTransport(handler))
    with pytest.raises(LLMError) as ei:
        client.chat_json("sys", "user")
    assert "finish_reason=stop" in str(ei.value) and "无法解析为 JSON" in str(ei.value)


def test_llm_client_error_includes_finish_reason_on_truncation():
    import pytest

    from app.adapters.llm import LLMError, OpenAICompatClient

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{
            "message": {"content": '{"a": 1'},
            "finish_reason": "length",
        }], "usage": {}})

    client = OpenAICompatClient(base_url="https://example.invalid", api_key="k", model="m",
                                provider="deepseek", transport=httpx.MockTransport(handler))
    with pytest.raises(LLMError) as ei:
        client.chat_json("sys", "user")
    assert "输出被截断" in str(ei.value) and "finish_reason=length" in str(ei.value)


def test_llm_client_web_search_declares_deepseek_tool_without_json_mode():
    """DeepSeek 服务端联网搜索：response_format=json_object 不被支持，必须切纯文本并做容错解析。"""
    from app.adapters.llm import OpenAICompatClient

    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "choices": [{
                "message": {
                    "content": '好的，结果如下：\n```json\n{"action": "NONE", "reason": "no edge"}\n```',
                    "server_tool_calls": [{"index": 0, "calls": [{
                        "index": 0, "type": "deepseek_web_search", "kind": "search",
                        "status": "completed",
                        "sources": [
                            {"type": "url", "url": "https://example.com/a", "title": "A",
                             "snippet": "s" * 500, "site_name": "Ex",
                             "published_at": "2026-12-20T00:00:00+00:00"},
                            {"type": "url", "url": "https://example.com/a", "title": "A dup"},
                        ],
                    }]}],
                    "annotations": [
                        {"type": "url_citation", "url": "https://example.com/b", "title": "B"},
                    ],
                },
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                      "server_tool_use": {"tool_search": 2, "tool_fetch": 1}},
        })

    client = OpenAICompatClient(base_url="https://example.invalid", api_key="k", model="m",
                                provider="deepseek", transport=httpx.MockTransport(handler))
    parsed, usage = client.chat_json("sys", "user", thinking="disabled", web_search=True)

    body = captured["body"]
    assert body["tools"] == [{"type": "deepseek_web_search"}]
    assert "response_format" not in body
    assert body["thinking"] == {"type": "disabled"}
    assert parsed == {"action": "NONE", "reason": "no edge"}
    assert [s["url"] for s in usage["web_sources"]] == ["https://example.com/a", "https://example.com/b"]
    assert usage["web_search_requests"] == 2
    assert len(usage["web_sources"][0]["snippet"]) <= 240


def test_llm_client_without_web_search_keeps_json_object_mode():
    from app.adapters.llm import OpenAICompatClient

    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{
            "message": {"content": '{"a": 1}'}, "finish_reason": "stop"}], "usage": {}})

    client = OpenAICompatClient(base_url="https://example.invalid", api_key="k", model="m",
                                provider="deepseek", transport=httpx.MockTransport(handler))
    parsed, usage = client.chat_json("sys", "user")
    assert captured["body"]["response_format"] == {"type": "json_object"}
    assert "tools" not in captured["body"]
    assert parsed == {"a": 1} and usage.get("web_search_requests", 0) == 0


def test_llm_client_web_search_not_injected_for_non_deepseek_provider():
    """其他 OpenAI 兼容 provider 不认 DeepSeek 专有工具，仍走 json_object。"""
    from app.adapters.llm import OpenAICompatClient

    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{
            "message": {"content": '{"a": 1}'}, "finish_reason": "stop"}], "usage": {}})

    client = OpenAICompatClient(base_url="https://example.invalid", api_key="k", model="m",
                                provider="openai", transport=httpx.MockTransport(handler))
    client.chat_json("sys", "user", web_search=True)
    assert "tools" not in captured["body"]
    assert captured["body"]["response_format"] == {"type": "json_object"}


def test_clob_adapter_get_trades_defaults_maker_address():
    from app.adapters.polymarket_clob import PolymarketClobAdapter

    captured = {}

    class FakeClient:
        def get_trades(self, params):
            captured["params"] = params
            return []

    class FakeSettings:
        poly_funder_address = "0xfunder"

    adapter = PolymarketClobAdapter.__new__(PolymarketClobAdapter)
    adapter.settings = FakeSettings()
    adapter._client = FakeClient()
    adapter._creds_loaded = True
    assert adapter.get_trades() == []
    assert captured["params"].maker_address == "0xfunder"
