import json

import httpx
import pytest

from app.adapters.deepseek_search import DeepSeekSearchClient, DeepSeekSearchError


def _client(handler, **kwargs):
    sleeps = []
    c = DeepSeekSearchClient("test-key", transport=httpx.MockTransport(handler),
                             sleep=sleeps.append, **kwargs)
    return c, sleeps


def test_search_sends_single_request_normalizes_and_strips_url_fragment():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"results": [
            {"title": "NASA Artemis II", "url": "https://www.nasa.gov/artemis-ii#1",
             "snippet": "short", "summary": "long " * 150, "site_name": "NASA",
             "date": "2026-12-01T00:00:00+00:00", "authority": 4, "rerank_score": 2.7},
            {"title": "Dup", "url": "https://www.nasa.gov/artemis-ii#2", "summary": "dup"},
            {"title": "No url", "url": ""},
            {"title": "Second", "url": "https://example.com/b#3", "summary": "摘要"},
        ]})

    client, _ = _client(handler)
    results = client.search("Artemis II 发射日期", count=5, ori_question="Artemis II 何时发射？")

    assert len(calls) == 1
    req = calls[0]
    assert req.method == "POST" and req.url.path == "/v1/tools/search"
    assert req.headers["Authorization"] == "Bearer test-key"
    body = json.loads(req.content)
    assert body == {"query": "Artemis II 发射日期", "count": 5,
                    "ori_question": "Artemis II 何时发射？"}
    assert [r["index"] for r in results] == [1, 2]
    assert results[0]["url"] == "https://www.nasa.gov/artemis-ii"
    assert results[0]["site_name"] == "NASA" and results[0]["authority"] == 4
    assert len(results[0]["summary"]) == 400
    assert results[1]["url"] == "https://example.com/b"


def test_search_retries_429_once_then_succeeds():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, text="rate limit")
        return httpx.Response(200, json={"results": [{"title": "OK", "url": "https://example.com/ok"}]})

    client, sleeps = _client(handler)
    results = client.search("q", count=20)
    assert len(calls) == 2 and sleeps == [1.0]
    assert results[0]["title"] == "OK"
    assert json.loads(calls[0].content)["count"] == 10  # 上限截断


def test_search_does_not_retry_4xx_and_raises():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(402, json={"error": {"message": "insufficient balance"}})

    client, sleeps = _client(handler)
    with pytest.raises(DeepSeekSearchError) as ei:
        client.search("q")
    assert "402" in str(ei.value) and len(calls) == 1 and sleeps == []


def test_search_requires_key_and_empty_query_skips_network():
    with pytest.raises(DeepSeekSearchError):
        DeepSeekSearchClient("  ")
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"results": []})

    client, _ = _client(handler)
    assert client.search("   ") == [] and calls == []
