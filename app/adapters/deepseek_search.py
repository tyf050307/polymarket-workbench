"""DeepSeek Search API 适配器（POST /v1/tools/search）。

由程序显式调用并强制硬上限（每次 AI 交易判断最多 1 次搜索），结果注入模型 prompt 作为唯一外部信息源，
模型只能从提供的 search_results 中按 index 引用；来源可核对、可追溯。
费用：按成功请求计费（官方定价 $0.75 / 1000 次，约 0.0054 元/次），与模型 token 费用分开。
"""
from __future__ import annotations

import time
from typing import Any, Callable

import httpx

SEARCH_PATH = "/v1/tools/search"
MAX_COUNT = 10
DEFAULT_TIMEOUT = 20.0
RETRY_WAIT_SEC = 1.0
SUMMARY_LIMIT = 400
SNIPPET_LIMIT = 200


class DeepSeekSearchError(Exception):
    pass


def _clean_url(url: Any) -> str:
    """去掉搜索接口在 URL 末尾附带的 '#<序号>' 标记（不影响页面定位）。"""
    text = str(url or "").strip()
    if "#" in text:
        head, tail = text.rsplit("#", 1)
        if tail.isdigit() and head:
            return head
    return text


def _normalize_item(item: Any, index: int) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    url = _clean_url(item.get("url"))
    if not url:
        return None
    entry: dict[str, Any] = {
        "index": index,
        "title": str(item.get("title") or url).strip(),
        "url": url,
        "summary": str(item.get("summary") or item.get("snippet") or "").strip()[:SUMMARY_LIMIT],
        "snippet": str(item.get("snippet") or "").strip()[:SNIPPET_LIMIT],
    }
    for src_key, dst_key in (("site_name", "site_name"), ("date", "published_at")):
        val = item.get(src_key)
        if val:
            entry[dst_key] = str(val)
    for src_key in ("authority", "rerank_score"):
        val = item.get(src_key)
        if isinstance(val, (int, float)):
            entry[src_key] = val
    return entry


class DeepSeekSearchClient:
    """DeepSeek Search API 客户端；每次调用只发出 1 个搜索请求（失败可重试 1 次）。"""

    def __init__(self, api_key: str, *, base_url: str = "https://api.deepseek.com",
                 timeout: float = DEFAULT_TIMEOUT,
                 transport: httpx.BaseTransport | None = None,
                 proxy_url: str | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        if not (api_key or "").strip():
            raise DeepSeekSearchError("DEEPSEEK_API_KEY 未配置")
        self._api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self._sleep = sleep
        self._client = httpx.Client(
            timeout=timeout,
            headers={"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"},
            proxy=proxy_url,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def search(self, query: str, *, count: int = 5, ori_question: str | None = None,
               retries: int = 1) -> list[dict[str, Any]]:
        q = (query or "").strip()
        if not q:
            return []
        try:
            limit = max(1, min(MAX_COUNT, int(count)))
        except (TypeError, ValueError):
            limit = 5
        body: dict[str, Any] = {"query": q, "count": limit}
        if (ori_question or "").strip():
            body["ori_question"] = ori_question.strip()
        attempts = max(0, int(retries)) + 1
        last_err: str | None = None
        for attempt in range(attempts):
            try:
                r = self._client.post(self.base_url + SEARCH_PATH, json=body)
            except Exception as exc:  # noqa: BLE001
                last_err = f"Search API 请求失败: {type(exc).__name__}: {exc}"
                if attempt < attempts - 1:
                    self._sleep(RETRY_WAIT_SEC)
                    continue
                raise DeepSeekSearchError(last_err[:300]) from exc
            if r.status_code in (408, 429) or r.status_code >= 500:
                last_err = f"Search API HTTP {r.status_code}: {r.text[:160]}"
                if attempt < attempts - 1:
                    self._sleep(RETRY_WAIT_SEC)
                    continue
                raise DeepSeekSearchError(last_err)
            if r.status_code >= 400:
                raise DeepSeekSearchError(f"Search API HTTP {r.status_code}: {r.text[:160]}")
            try:
                payload = r.json()
            except Exception as exc:  # noqa: BLE001
                raise DeepSeekSearchError(f"Search API 返回非 JSON: {r.text[:160]}") from exc
            raw_results = payload.get("results") if isinstance(payload, dict) else None
            out: list[dict[str, Any]] = []
            seen: set[str] = set()
            for item in raw_results or []:
                norm = _normalize_item(item, len(out) + 1)
                if norm is None or norm["url"] in seen:
                    continue
                seen.add(norm["url"])
                out.append(norm)
                if len(out) >= limit:
                    break
            return out
        raise DeepSeekSearchError(last_err or "Search API 请求失败")
