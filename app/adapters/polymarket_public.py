"""Polymarket 只读公共接口适配器：Gamma / CLOB 公共 / Data API v2。

不依赖 services / db；返回内部 DTO（Decimal 价格等）。
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import httpx

from app.config import Settings
from app.errors import ExchangeError
from app.money import D, ZERO, q8, to_dec_str

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


@dataclass
class BookLevel:
    price: Decimal
    size: Decimal


@dataclass
class OrderBookDTO:
    token_id: str
    ts_ms: int
    bids: list[BookLevel] = field(default_factory=list)
    asks: list[BookLevel] = field(default_factory=list)
    best_bid: Decimal | None = None
    best_ask: Decimal | None = None
    spread: Decimal | None = None
    raw: dict[str, Any] = field(default_factory=dict)
    source: str = "LIVE"


class PolymarketPublicClient:
    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None) -> None:
        self.settings = settings
        self._client = httpx.Client(
            proxy=settings.proxy_url,
            timeout=settings.external_timeout_sec,
            headers={"User-Agent": UA, "Accept": "application/json"},
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    # 传输层错误（经代理时偶发 SSL EOF / 连接重置等）自动重试；HTTP 4xx/5xx 属于确定性错误，不重试。
    GET_RETRIES = 2

    def _get(self, base: str, path: str, params: Any = None) -> Any:
        url = f"{base.rstrip('/')}{path}"
        attempts = max(self.GET_RETRIES, 0) + 1
        for attempt in range(attempts):
            try:
                r = self._client.get(url, params=params)
                if r.status_code >= 400:
                    raise ExchangeError(f"GET {path} HTTP {r.status_code}: {r.text[:200]}")
                return r.json()
            except ExchangeError:
                raise
            except (httpx.TransportError, OSError) as exc:
                if attempt >= attempts - 1:
                    raise ExchangeError(f"GET {path} failed: {type(exc).__name__}: {exc}") from exc
                time.sleep(min(0.5 * (attempt + 1), 2.0))
            except Exception as exc:  # noqa: BLE001
                raise ExchangeError(f"GET {path} failed: {type(exc).__name__}: {exc}") from exc

    # ---------- Gamma ----------
    def list_markets(self, *, closed: bool = False, limit: int = 50, offset: int = 0,
                     order: str | None = None, ascending: bool | None = None,
                     locale: str | None = None) -> list[dict]:
        params: dict[str, Any] = {"closed": str(closed).lower(), "limit": limit, "offset": offset}
        if order:
            params["order"] = order
        if ascending is not None:
            params["ascending"] = str(ascending).lower()
        if locale:
            # Gamma 官方本地化：locale=zh 时 question/groupItemTitle 等直接返回官方简体中文
            params["locale"] = locale
        data = self._get(self.settings.polymarket_gamma_url, "/markets", params)
        return data if isinstance(data, list) else []

    def list_events(self, *, closed: bool = False, limit: int = 20, offset: int = 0,
                    order: str | None = "volume24hr", ascending: bool | None = False,
                    locale: str | None = None) -> list[dict]:
        params: dict[str, Any] = {"closed": str(closed).lower(), "limit": limit, "offset": offset}
        if order:
            params["order"] = order
        if ascending is not None:
            params["ascending"] = str(ascending).lower()
        if locale:
            params["locale"] = locale
        data = self._get(self.settings.polymarket_gamma_url, "/events", params)
        return data if isinstance(data, list) else []

    def search(self, q: str, limit_per_type: int = 10) -> dict:
        return self._get(self.settings.polymarket_gamma_url, "/public-search",
                         {"q": q, "limit_per_type": limit_per_type})

    def get_event(self, event_id: str, *, locale: str | None = None) -> dict | None:
        """按事件 id 取单个事件（locale=zh 返回官方中文标题/选项标签）。"""
        params: dict[str, Any] = {"id": str(event_id), "limit": 1}
        if locale:
            params["locale"] = locale
        data = self._get(self.settings.polymarket_gamma_url, "/events", params)
        return data[0] if isinstance(data, list) and data else None

    def get_market_by_condition(self, condition_id: str, *, closed_only: bool = False) -> dict | None:
        # 实测坑：condition_ids 必须是重复参数，不能逗号拼接；查已结算必须带 closed=true
        params: list[tuple[str, str]] = [("condition_ids", condition_id), ("limit", "5")]
        if closed_only:
            params.append(("closed", "true"))
        data = self._get(self.settings.polymarket_gamma_url, "/markets", params)
        return data[0] if isinstance(data, list) and data else None

    # ---------- CLOB 公共 ----------
    def get_ok(self) -> str:
        return str(self._get(self.settings.polymarket_clob_url, "/ok"))

    def get_server_time(self) -> int:
        raw = self._get(self.settings.polymarket_clob_url, "/time")
        return int(str(raw).strip().strip('"'))

    def get_book(self, token_id: str) -> OrderBookDTO:
        raw = self._get(self.settings.polymarket_clob_url, "/book", {"token_id": token_id})
        return self.parse_book(token_id, raw)

    @staticmethod
    def parse_book(token_id: str, raw: dict[str, Any]) -> OrderBookDTO:
        def levels(items: Any) -> list[BookLevel]:
            out: list[BookLevel] = []
            for it in items or []:
                out.append(BookLevel(D(to_dec_str(it["price"])), D(to_dec_str(it["size"]))))
            return out

        bids = levels(raw.get("bids"))
        asks = levels(raw.get("asks"))
        best_bid = max((b.price for b in bids if b.size > 0), default=None)
        best_ask = min((a.price for a in asks if a.size > 0), default=None)
        spread = q8(best_ask - best_bid) if (best_bid is not None and best_ask is not None) else None
        return OrderBookDTO(
            token_id=token_id,
            ts_ms=int(raw.get("timestamp") or int(time.time() * 1000)),
            bids=bids, asks=asks, best_bid=best_bid, best_ask=best_ask,
            spread=spread, raw=raw,
        )

    def get_midpoint(self, token_id: str) -> Decimal | None:
        raw = self._get(self.settings.polymarket_clob_url, "/midpoint", {"token_id": token_id})
        val = raw.get("mid") if isinstance(raw, dict) else None
        return D(to_dec_str(val)) if val is not None else None

    def get_spread(self, token_id: str) -> Decimal | None:
        raw = self._get(self.settings.polymarket_clob_url, "/spread", {"token_id": token_id})
        val = raw.get("spread") if isinstance(raw, dict) else None
        return D(to_dec_str(val)) if val is not None else None

    def get_last_trade_price(self, token_id: str) -> Decimal | None:
        raw = self._get(self.settings.polymarket_clob_url, "/last-trade-price", {"token_id": token_id})
        val = raw.get("price") if isinstance(raw, dict) else None
        return D(to_dec_str(val)) if val is not None else None

    def get_tick_size(self, token_id: str) -> Decimal | None:
        raw = self._get(self.settings.polymarket_clob_url, "/tick-size", {"token_id": token_id})
        val = raw.get("minimum_tick_size") if isinstance(raw, dict) else raw
        return D(to_dec_str(val)) if val is not None else None

    def get_neg_risk(self, token_id: str) -> bool | None:
        raw = self._get(self.settings.polymarket_clob_url, "/neg-risk", {"token_id": token_id})
        return raw.get("neg_risk") if isinstance(raw, dict) else None

    def get_fee_rate_bps(self, token_id: str) -> int | None:
        raw = self._get(self.settings.polymarket_clob_url, "/fee-rate", {"token_id": token_id})
        val = raw.get("base_fee") if isinstance(raw, dict) else None
        return int(val) if val is not None else None

    def get_prices_history(self, token_id: str, *, interval: str = "1d", fidelity: int = 10) -> Any:
        # 价格历史走 Data API v2（CLOB 公共 /prices-history 已下线）
        return self._get(self.settings.polymarket_data_url, "/v2/prices-history",
                         {"token_id": token_id, "interval": interval, "fidelity": fidelity})

    # ---------- Data API v2 ----------
    def fetch_trades_page(self, *, user: str | None = None, condition: str | None = None,
                          limit: int = 100, cursor: str | None = None) -> dict:
        params: dict[str, Any] = {"limit": limit}
        if user:
            params["user"] = user
        if condition:
            params["condition"] = condition
        if cursor:
            params["cursor"] = cursor
        data = self._get(self.settings.polymarket_data_url, "/v2/trades", params)
        if isinstance(data, dict):
            return data
        return {"data": data if isinstance(data, list) else [], "pagination": {}}

    def get_holders(self, condition: str, limit: int = 100) -> list[dict]:
        data = self._get(self.settings.polymarket_data_url, "/v2/holders",
                         {"condition": condition, "limit": limit})
        if isinstance(data, dict):
            return data.get("data", []) or []
        return data if isinstance(data, list) else []

    def get_positions(self, user: str) -> list[dict]:
        data = self._get(self.settings.polymarket_data_url, "/v2/positions", {"user": user})
        return data.get("data", []) if isinstance(data, dict) else []

    def get_trades(self, user: str, limit: int = 100) -> list[dict]:
        data = self._get(self.settings.polymarket_data_url, "/v2/trades",
                         {"user": user, "limit": limit})
        return data.get("data", []) if isinstance(data, dict) else []

    def get_value(self, user: str) -> dict:
        data = self._get(self.settings.polymarket_data_url, "/v2/value", {"user": user})
        return data.get("data", {}) if isinstance(data, dict) else {}


# ---------- 解析工具（纯函数，便于测试） ----------
def parse_json_list_field(raw: dict[str, Any], key: str) -> list[Any]:
    val = raw.get(key)
    if val is None:
        return []
    if isinstance(val, list):
        return val
    try:
        parsed = json.loads(val)
        return parsed if isinstance(parsed, list) else []
    except Exception:  # noqa: BLE001
        return []


def parse_book_from_snapshot(raw: dict[str, Any], token_id: str) -> OrderBookDTO:
    return PolymarketPublicClient.parse_book(token_id, raw)
