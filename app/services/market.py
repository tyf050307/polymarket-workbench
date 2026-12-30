"""市场元数据与盘口服务。"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.polymarket_public import (
    OrderBookDTO, PolymarketPublicClient, parse_json_list_field,
)
from app.clock import Clock, SystemClock, now_iso, parse_iso
from app.models import Market, MarketToken, OrderbookSnapshot
from app.money import D, ZERO, money_str, q8, to_dec_str
from app.services.fees import category_rate
from app.services.config_service import ConfigService


def is_excluded_category(category: str | None, excluded: list[str] | None) -> bool:
    if not category or not excluded:
        return False
    c = str(category).lower()
    for kw in excluded:
        k = str(kw or "").strip().lower()
        if k and k in c:
            return True
    return False


CONTENT_TAG_CATEGORY: dict[str, str] = {
    "politics": "politics", "elections": "elections", "us-politics": "politics",
    "us-elections": "elections", "global-elections": "elections", "geopolitics": "geopolitics",
    "world": "geopolitics", "economics": "economics", "economy": "economics", "fed": "economics",
    "inflation": "economics", "finance": "finance", "stocks": "finance", "commodities": "finance",
    "culture": "culture", "pop-culture": "culture", "movies": "culture", "music": "culture",
    "entertainment": "culture", "weather": "weather", "climate": "weather",
    "crypto": "crypto", "bitcoin": "crypto", "ethereum": "crypto", "crypto-prices": "crypto",
    "tech": "tech", "technology": "tech", "ai": "tech", "science": "tech",
    "sports": "sports", "combos": "combos",
}


def raw_content_category(raw: dict[str, Any]) -> str | None:
    """从事件 tags 提取真实内容分类（只返回已知分类键；未命中返回 None）。"""
    events = raw.get("events") or []
    if not events or not isinstance(events[0], dict):
        return None
    for tag in (events[0].get("tags") or []):
        slug = ""
        if isinstance(tag, dict):
            slug = str(tag.get("slug") or "").strip().lower()
        elif isinstance(tag, str):
            slug = tag.strip().lower()
        if slug in CONTENT_TAG_CATEGORY:
            return CONTENT_TAG_CATEGORY[slug]
    return None


def raw_outcome_prices(raw: dict[str, Any]) -> dict[str, Decimal]:
    """从 Gamma raw 分别提取 YES / NO 缓存参考价（0~1）；缺失或非法的边不返回。

    YES、NO 是各自的缓存参考价，不强制合计 100%，因此两边要分别判断。
    """
    out: dict[str, Decimal] = {}
    try:
        outcomes = [str(o).strip().upper() for o in parse_json_list_field(raw, "outcomes")]
        prices = parse_json_list_field(raw, "outcomePrices")
    except Exception:  # noqa: BLE001
        return out
    for outcome, value in zip(outcomes, prices):
        if outcome not in ("YES", "NO") or value in (None, ""):
            continue
        try:
            p = D(to_dec_str(value) if isinstance(value, float) else str(value))
        except Exception:  # noqa: BLE001
            continue
        if ZERO <= p <= Decimal("1"):
            out[outcome] = p
    return out


def raw_yes_price(raw: dict[str, Any]) -> Decimal | None:
    """从 Gamma raw 提取 YES 当前价（0~1）；缺失返回 None。"""
    return raw_outcome_prices(raw).get("YES")


def prices_within_probability_range(prices: dict[str, Decimal], min_p: Decimal, max_p: Decimal) -> bool:
    """所有已给出的参考价都要落在 [min_p, max_p] 内；缺价格的边不参与判断。

    例：YES=15%、NO=96% 时 NO 超出上限（>92%）→ 不展示，避免只看 YES 放过极端一边。
    """
    return all(min_p <= p <= max_p for p in prices.values())


def raw_market_liquidity_volume(raw: dict[str, Any]) -> tuple[Decimal, Decimal]:
    """从 Gamma raw market 提取 (流动性 USD, 24h 成交量 USD)。"""
    def _f(v: Any) -> Decimal:
        if v is None or isinstance(v, bool):
            return ZERO
        try:
            return D(to_dec_str(v) if isinstance(v, float) else str(v))
        except Exception:  # noqa: BLE001
            return ZERO
    liq = _f(raw.get("liquidityNum") if raw.get("liquidityNum") is not None else raw.get("liquidity"))
    vol = _f(raw.get("volume24hr") if raw.get("volume24hr") is not None else raw.get("volumeNum"))
    return liq, vol


def _category(raw: dict[str, Any]) -> str | None:
    if raw.get("category"):
        return str(raw["category"])
    fee_type = raw.get("feeType")
    if isinstance(fee_type, str) and fee_type:
        return fee_type.replace("_fees", "") or None
    events = raw.get("events") or []
    if events and isinstance(events[0], dict):
        tags = events[0].get("tags") or []
        if tags and isinstance(tags[0], dict) and tags[0].get("slug"):
            return str(tags[0]["slug"])
    return None


def _fee_rate(raw: dict[str, Any]) -> Decimal | None:
    if raw.get("feesEnabled") is False:
        return ZERO
    sched = raw.get("feeSchedule")
    if isinstance(sched, dict) and sched.get("rate") is not None:
        return D(to_dec_str(sched["rate"]))
    if raw.get("takerBaseFee") is not None:
        return q8(D(to_dec_str(raw["takerBaseFee"])) / Decimal("10000"))
    return None


def _status_and_resolution(raw: dict[str, Any]) -> tuple[str, str | None]:
    outcomes = [str(o).upper() for o in parse_json_list_field(raw, "outcomes")]
    prices_raw = parse_json_list_field(raw, "outcomePrices")
    winner: str | None = None
    try:
        prices = [D(to_dec_str(p)) for p in prices_raw]
        if len(prices) == 2 and ((prices[0] == 1 and prices[1] == 0) or (prices[0] == 0 and prices[1] == 1)):
            winner = outcomes[0] if prices[0] == 1 else outcomes[1]
    except Exception:  # noqa: BLE001
        winner = None
    closed = bool(raw.get("closed"))
    uma = raw.get("umaResolutionStatus")
    if closed and (winner in ("YES", "NO") or uma == "resolved"):
        return "RESOLVED", winner
    if closed:
        return "CLOSED", None
    if bool(raw.get("active", True)):
        return "OPEN", None
    return "UNKNOWN", None


def parse_gamma_market(raw: dict[str, Any]) -> dict[str, Any] | None:
    condition_id = raw.get("conditionId") or raw.get("condition_id")
    if not condition_id:
        return None
    outcomes = [str(o).upper() for o in parse_json_list_field(raw, "outcomes")]
    token_ids = [str(t) for t in parse_json_list_field(raw, "clobTokenIds")]
    tokens: list[tuple[str, str, int]] = []
    for idx, (oc, tid) in enumerate(zip(outcomes, token_ids)):
        if oc in ("YES", "NO"):
            tokens.append((tid, oc, idx))
    events = raw.get("events") or []
    event_id = str(events[0]["id"]) if events and isinstance(events[0], dict) and events[0].get("id") else None
    status, resolved = _status_and_resolution(raw)
    return {
        "id": str(condition_id),
        "event_id": event_id,
        "slug": raw.get("slug"),
        "question": raw.get("question"),
        "category": _category(raw),
        "neg_risk": 1 if raw.get("negRisk") else 0,
        "tick_size": to_dec_str(raw.get("orderPriceMinTickSize")) if raw.get("orderPriceMinTickSize") is not None else None,
        "min_order_size": to_dec_str(raw.get("orderMinSize")) if raw.get("orderMinSize") is not None else None,
        "end_date_utc": raw.get("endDate") or raw.get("endDateIso"),
        "rules_text": raw.get("description") or raw.get("rules"),
        "resolution_source": raw.get("resolutionSource"),
        "fees_enabled": (1 if raw.get("feesEnabled") else 0) if raw.get("feesEnabled") is not None else None,
        "fee_rate": money_str(_fee_rate(raw)) if _fee_rate(raw) is not None else None,
        "fee_type": raw.get("feeType"),
        "fee_schedule_json": json.dumps(raw.get("feeSchedule"), ensure_ascii=False) if raw.get("feeSchedule") is not None else None,
        "status": status,
        "resolved_outcome": resolved,
        "raw_json": json.dumps(raw, ensure_ascii=False),
        "tokens": tokens,
    }


_MONTH_NUM = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_MONTH_RE = re.compile(
    r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    r"\.?\s+(\d{1,2})?(?:,\s*)?(\d{4})?\b",
    re.IGNORECASE,
)
_NUM_RE = re.compile(
    r"([-+]?)(\d[\d,]*(?:\.\d+)?)(mn|million|m|k|thousand|bn|billion|b|%)?(?![A-Za-z])",
    re.IGNORECASE,
)
_MULT = {"m": 1_000_000, "mn": 1_000_000, "million": 1_000_000,
         "k": 1_000, "thousand": 1_000,
         "b": 1_000_000_000, "bn": 1_000_000_000, "billion": 1_000_000_000, "%": 1}
_DECREASE_WORDS = ("decrease", "decreases", "cut", "cuts", "lower", "dip", "drop", "降", "跌", "下调")
_INCREASE_WORDS = ("increase", "increases", "hike", "hikes", "raise", "raises", "higher", "rise", "加", "涨", "上调")
_NO_CHANGE_WORDS = ("no change", "unchanged", "no rate change", "holds", "hold", "不变", "持平")


def option_sort_value(label: str | None, default_year: int = 2026) -> Decimal | None:
    """把多选项事件的选项标签转成可排序数值。

    支持：纯数字/区间/上下限（1、12+、340m-360m、90-114）、
    带方向词的美联储决议（50+ bps decrease → -50，No change → 0，25 bps increase → 25）、
    日期（December 31、March 31, 2027、January 2027 Meeting）。
    无法解析时返回 None（由调用方退回按成交量排序）。
    """
    if not label:
        return None
    text = str(label).strip()
    if not text:
        return None
    low = text.lower()
    if any(w in low for w in _NO_CHANGE_WORDS):
        return Decimal(0)
    dm = _MONTH_RE.search(low)
    if dm:
        month = _MONTH_NUM[dm.group(1)[:3].lower()]
        day = int(dm.group(2)) if dm.group(2) else 0
        year = int(dm.group(3)) if dm.group(3) else default_year
        return Decimal(year * 10000 + month * 100 + day)
    nm = _NUM_RE.search(text)
    if not nm:
        return None
    sign = -1 if nm.group(1) == "-" else 1
    num = Decimal(nm.group(2).replace(",", "")) * _MULT.get((nm.group(3) or "").lower(), 1)
    if any(w in low for w in _DECREASE_WORDS):
        sign = -1
    elif any(w in low for w in _INCREASE_WORDS):
        sign = 1
    return sign * num


def _label_and_vol(m: Market) -> tuple[str | None, Decimal, Decimal]:
    raw: dict[str, Any] = {}
    if m.raw_json:
        try:
            raw = json.loads(m.raw_json)
        except Exception:  # noqa: BLE001
            raw = {}
    liq, vol = raw_market_liquidity_volume(raw)
    label = raw.get("groupItemTitle")
    return (str(label) if label not in (None, "") else None), vol, liq


def raw_created_at(raw: dict[str, Any]) -> datetime | None:
    """Gamma 市场/事件的上架时间（createdAt）；缺失或格式非法返回 None。"""
    for key in ("createdAt", "created_at"):
        val = raw.get(key)
        if val:
            try:
                return parse_iso(str(val))
            except Exception:  # noqa: BLE001
                return None
    return None


def _event_group_key(m: Market, raw: dict[str, Any]) -> str:
    if m.event_id:
        return f"event:{m.event_id}"
    events = raw.get("events") or []
    if events and isinstance(events[0], dict) and events[0].get("title"):
        return f"title:{events[0]['title']}"
    return f"market:{m.id}"


class MarketService:
    def __init__(self, session: Session, public: PolymarketPublicClient | None = None,
                 clock: Clock | None = None) -> None:
        self.session = session
        self.public = public
        self.clock = clock or SystemClock()

    def upsert_raw(self, raw: dict[str, Any]) -> Market | None:
        parsed = parse_gamma_market(raw)
        if parsed is None:
            return None
        ts = now_iso(self.clock)
        tokens = parsed.pop("tokens")
        market = self.session.get(Market, parsed["id"])
        if market is None:
            market = Market(id=parsed["id"], updated_at=ts, created_at=ts, status="UNKNOWN")
            self.session.add(market)
        for k, v in parsed.items():
            setattr(market, k, v)
        # 已过 end_date 但 Gamma 仍标 active 的市场：本地标记为 CLOSED（已关闭、不可交易、不再展示），
        # 后续仍由结算/预测评分任务按 closed=true 补查最终结算结果（查到赢家后变 RESOLVED）。
        if market.status == "OPEN" and market.end_date_utc:
            try:
                end_dt = parse_iso(str(market.end_date_utc))
            except Exception:  # noqa: BLE001
                end_dt = None
            if end_dt is not None and end_dt <= self.clock.now():
                market.status = "CLOSED"
        market.updated_at = ts
        for idx, (tid, oc, oi) in enumerate(tokens):
            tok = self.session.get(MarketToken, tid)
            if tok is None:
                self.session.add(MarketToken(token_id=tid, market_id=market.id, outcome=oc,
                                             outcome_index=oi, created_at=ts))
            else:
                tok.market_id = market.id
                tok.outcome = oc
                tok.outcome_index = oi
        self.session.flush()
        return market

    def _filter_thresholds(self) -> tuple[Decimal, Decimal]:
        try:
            cfg = ConfigService(self.session, self.clock)
            return (cfg.get_decimal("market_filter_min_liquidity_usd"),
                    cfg.get_decimal("market_filter_min_volume_24h_usd"))
        except Exception:  # noqa: BLE001
            return (Decimal("5000"), Decimal("5000"))

    def _excluded_categories(self) -> list[str]:
        try:
            cfg = ConfigService(self.session, self.clock)
            raw = cfg.get_raw("market_excluded_categories")
            return [str(x) for x in raw] if isinstance(raw, list) else []
        except Exception:  # noqa: BLE001
            return []

    def passes_market_filter_raw(self, raw: dict[str, Any]) -> bool:
        if is_excluded_category(_category(raw), self._excluded_categories()):
            return False
        min_liq, min_vol = self._filter_thresholds()
        liq, vol = raw_market_liquidity_volume(raw)
        return liq >= min_liq and vol >= min_vol

    def market_metrics(self, m: Market) -> tuple[Decimal, Decimal]:
        if not m.raw_json:
            return ZERO, ZERO
        try:
            return raw_market_liquidity_volume(json.loads(m.raw_json))
        except Exception:  # noqa: BLE001
            return ZERO, ZERO

    def _new_market_settings(self) -> tuple[int, Decimal, int]:
        """新盘口视图参数：(近 N 天, 最低流动性 USD, 刷新拉取事件数上限)。"""
        try:
            cfg = ConfigService(self.session, self.clock)
            days = max(1, int(cfg.get_int("market_new_days")))
            min_liq = cfg.get_decimal("market_new_min_liquidity_usd")
            limit = max(1, int(cfg.get_int("market_new_refresh_limit")))
            return days, min_liq, limit
        except Exception:  # noqa: BLE001
            return 7, Decimal("500"), 60

    def refresh_new_from_public(self, *, limit: int | None = None) -> int:
        """按 Gamma createdAt 倒序拉取最近上架的事件并入库（新盘口视图专用）。

        新盘口成交量通常很低，所以不按成交量过滤，只要求：上架时间在 market_new_days 天内、
        事件级流动性 >= market_new_min_liquidity_usd、类别未被排除。失败静默返回 0。
        """
        if self.public is None or not hasattr(self.public, "list_events"):
            return 0
        days, min_liq, default_limit = self._new_market_settings()
        limit = max(1, int(limit if limit is not None else default_limit))
        cutoff = self.clock.now() - timedelta(days=days)
        excluded = self._excluded_categories()
        count = 0
        offset = 0
        page = 30
        scanned = 0
        max_scan = max(limit * 4, 120)

        def _num(v: Any) -> Decimal:
            if v is None or isinstance(v, bool):
                return ZERO
            try:
                return D(to_dec_str(v) if isinstance(v, float) else str(v))
            except Exception:  # noqa: BLE001
                return ZERO

        while count < limit and scanned < max_scan:
            try:
                try:
                    events = self.public.list_events(
                        closed=False, limit=page, offset=offset,
                        order="createdAt", ascending=False,
                    )
                except TypeError:
                    events = self.public.list_events(closed=False, limit=page, offset=offset)
            except Exception:  # noqa: BLE001
                break
            if not events:
                break
            zh_by_id: dict[str, dict[str, Any]] = {}
            try:
                try:
                    zh_events = self.public.list_events(
                        closed=False, limit=page, offset=offset,
                        order="createdAt", ascending=False, locale="zh",
                    )
                except TypeError:
                    zh_events = []
                zh_by_id = {str(z.get("id")): z for z in (zh_events or [])
                            if isinstance(z, dict) and z.get("id") is not None}
            except Exception:  # noqa: BLE001
                zh_by_id = {}
            for ev in events:
                scanned += 1
                if not isinstance(ev, dict):
                    continue
                created = raw_created_at(ev)
                if created is None or created < cutoff:
                    continue
                ev_liq = _num(ev.get("liquidity") if ev.get("liquidity") is not None
                              else ev.get("liquidityNum"))
                if ev_liq < min_liq:
                    continue
                if self._event_excluded(ev, excluded):
                    continue
                zh_ev = zh_by_id.get(str(ev.get("id"))) or {}
                zh_title = str(zh_ev.get("title") or "").strip()
                zh_markets = {
                    str(zm.get("conditionId") or zm.get("condition_id")): zm
                    for zm in (zh_ev.get("markets") or []) if isinstance(zm, dict)
                }
                ev_id = str(ev.get("id")) if ev.get("id") is not None else None
                ev_title = str(ev.get("title") or "")
                ev_tags = ev.get("tags") if isinstance(ev.get("tags"), list) else []
                ev_created_raw = ev.get("createdAt") or ev.get("created_at")
                for raw in (ev.get("markets") or []):
                    if not isinstance(raw, dict) or raw.get("closed") is True:
                        continue
                    if is_excluded_category(_category(raw), excluded):
                        continue
                    raw2 = dict(raw)
                    if not raw2.get("events"):
                        raw2["events"] = [{"id": ev_id, "title": ev_title, "tags": ev_tags}]
                    # 子市场 raw 可能不带 createdAt，继承事件上架时间，供新盘口视图筛选/排序
                    if not raw_created_at(raw2) and ev_created_raw:
                        raw2["createdAt"] = ev_created_raw
                    cid = str(raw.get("conditionId") or raw.get("condition_id") or "")
                    zm = zh_markets.get(cid) or {}
                    m = self.upsert_raw(raw2)
                    if m is None:
                        continue
                    if isinstance(zm.get("question"), str) and zm["question"].strip():
                        m.question_zh = zm["question"].strip()
                    extras: dict[str, Any] = {}
                    if zh_title:
                        extras["_event_title_zh"] = zh_title
                    if isinstance(zm.get("groupItemTitle"), str) and zm["groupItemTitle"].strip():
                        extras["_option_label_zh"] = zm["groupItemTitle"].strip()
                    if extras:
                        try:
                            stored = json.loads(m.raw_json) if m.raw_json else {}
                            stored.update(extras)
                            m.raw_json = json.dumps(stored, ensure_ascii=False)
                        except Exception:  # noqa: BLE001
                            pass
                    count += 1
                    if count >= limit:
                        break
                if count >= limit:
                    break
            if len(events) < page:
                break
            offset += len(events)
        return count

    def _probability_thresholds(self) -> tuple[Decimal, Decimal]:
        try:
            cfg = ConfigService(self.session, self.clock)
            return (cfg.get_decimal("market_filter_min_probability"),
                    cfg.get_decimal("market_filter_max_probability"))
        except Exception:  # noqa: BLE001
            return (Decimal("0.08"), Decimal("0.92"))

    def passes_market_filter(self, m: Market) -> bool:
        cat = m.category
        if m.raw_json and not cat:
            try:
                cat = _category(json.loads(m.raw_json))
            except Exception:  # noqa: BLE001
                cat = m.category
        if is_excluded_category(cat, self._excluded_categories()):
            return False
        min_liq, min_vol = self._filter_thresholds()
        liq, vol = self.market_metrics(m)
        if liq < min_liq or vol < min_vol:
            return False
        # 概率太极端（默认 <8% 或 >92%）：剩余空间不够覆盖手续费，列表不展示；
        # YES 和 NO 各自的缓存参考价都要在区间内（两边不强制合计 100%）；缺价格不隐藏
        if m.raw_json:
            try:
                prices = raw_outcome_prices(json.loads(m.raw_json))
            except Exception:  # noqa: BLE001
                prices = {}
            if prices:
                min_p, max_p = self._probability_thresholds()
                if not prices_within_probability_range(prices, min_p, max_p):
                    return False
        return True

    def refresh_from_public(self, limit: int = 50, *, sort_by_volume: bool = True,
                            page_size: int = 100) -> int:
        """从 Gamma 拉取未结算市场并 upsert。

        优先按「事件（盘口）」拉取（/events）：一个事件下的所有子选项完整入库并带官方中文事件标题，
        避免 /markets 按单个子项成交量截断导致事件缺选项；适配器不支持 /events 时回退旧的 /markets 路径。
        """
        if self.public is None:
            raise RuntimeError("public client not configured")
        if hasattr(self.public, "list_events"):
            return self._refresh_from_events(limit=limit, sort_by_volume=sort_by_volume,
                                             page_size=page_size)
        count = 0
        offset = 0
        scanned = 0
        max_scan = max(limit *6, 300)
        excluded = self._excluded_categories()
        while count < limit and scanned < max_scan:
            n = min(page_size, 100)
            try:
                raw_markets = self.public.list_markets(
                    closed=False, limit=n, offset=offset,
                    order="volume24hr" if sort_by_volume else None,
                    ascending=False if sort_by_volume else None,
                )
            except TypeError:
                # 兼容只接受基础参数的测试替身
                raw_markets = self.public.list_markets(closed=False, limit=n, offset=offset)
            if not raw_markets:
                break
            zh_by_id = self._fetch_locale_zh_page(offset=offset, n=n, sort_by_volume=sort_by_volume)
            stop = False
            for raw in raw_markets:
                scanned += 1
                if is_excluded_category(_category(raw), excluded):
                    continue
                liq, vol = raw_market_liquidity_volume(raw)
                min_liq, min_vol = self._filter_thresholds()
                # 按 24h 成交量降序时，成交量低于阈值的后续市场都更差，可提前停止
                if sort_by_volume and vol < min_vol:
                    stop = True
                    break
                if not (liq >= min_liq and vol >= min_vol):
                    continue
                m = self.upsert_raw(raw)
                if m is not None:
                    cid = str(raw.get("conditionId") or raw.get("condition_id") or "")
                    zh = zh_by_id.get(cid)
                    if zh and isinstance(zh.get("question"), str) and zh["question"].strip():
                        m.question_zh = zh["question"].strip()
                    count += 1
                if count >= limit:
                    break
            if stop or len(raw_markets) < n:
                break
            offset += len(raw_markets)
        return count

    def _event_excluded(self, ev: dict[str, Any], excluded: list[str]) -> bool:
        if not excluded:
            return False
        for tag in ev.get("tags") or []:
            if isinstance(tag, dict):
                for key in ("slug", "label"):
                    if tag.get(key) and is_excluded_category(str(tag[key]), excluded):
                        return True
            elif isinstance(tag, str) and is_excluded_category(tag, excluded):
                return True
        for key in ("category", "categorySlug"):
            if ev.get(key) and is_excluded_category(str(ev[key]), excluded):
                return True
        return False

    def _fetch_locale_zh_events(self, *, offset: int, n: int,
                                sort_by_volume: bool) -> list[dict[str, Any]]:
        try:
            try:
                rows = self.public.list_events(
                    closed=False, limit=n, offset=offset,
                    order="volume24hr" if sort_by_volume else None,
                    ascending=False if sort_by_volume else None, locale="zh",
                )
            except TypeError:
                rows = self.public.list_events(closed=False, limit=n, offset=offset, locale="zh")
        except Exception:  # noqa: BLE001
            return []
        return [z for z in (rows if isinstance(rows, list) else []) if isinstance(z, dict)]

    def _refresh_from_events(self, *, limit: int, sort_by_volume: bool, page_size: int) -> int:
        """按事件拉取：整事件入库，附带官方中文事件标题/选项标签；事件级过滤成交量与类别。"""
        count = 0
        offset = 0
        events_scanned = 0
        max_events = max(limit * 3, 120)
        ev_limit = max(10, min(page_size // 4, 30))
        excluded = self._excluded_categories()
        min_liq, min_vol = self._filter_thresholds()
        limit_reached = False
        while count < limit and events_scanned < max_events and not limit_reached:
            try:
                en_events = self.public.list_events(
                    closed=False, limit=ev_limit, offset=offset,
                    order="volume24hr" if sort_by_volume else None,
                    ascending=False if sort_by_volume else None,
                )
            except TypeError:
                en_events = self.public.list_events(closed=False, limit=ev_limit, offset=offset)
            if not en_events:
                break
            zh_events = self._fetch_locale_zh_events(offset=offset, n=ev_limit, sort_by_volume=sort_by_volume)
            zh_by_id = {str(z.get("id")): z for z in zh_events if z.get("id") is not None}
            stop = False
            for ev in en_events:
                events_scanned += 1
                if not isinstance(ev, dict):
                    continue
                def _num(v: Any) -> Decimal:
                    if v is None or isinstance(v, bool):
                        return ZERO
                    try:
                        return D(to_dec_str(v) if isinstance(v, float) else str(v))
                    except Exception:  # noqa: BLE001
                        return ZERO
                ev_vol = _num(ev.get("volume24hr"))
                ev_liq = _num(ev.get("liquidity") if ev.get("liquidity") is not None else ev.get("liquidityNum"))
                if sort_by_volume and ev_vol < min_vol:
                    stop = True
                    break
                if ev_vol < min_vol or ev_liq < min_liq:
                    continue
                if self._event_excluded(ev, excluded):
                    continue
                zh_ev = zh_by_id.get(str(ev.get("id"))) or {}
                zh_title = str(zh_ev.get("title") or "").strip()
                zh_markets = {
                    str(zm.get("conditionId") or zm.get("condition_id")): zm
                    for zm in (zh_ev.get("markets") or []) if isinstance(zm, dict)
                }
                ev_id = str(ev.get("id")) if ev.get("id") is not None else None
                ev_title = str(ev.get("title") or "")
                for raw in (ev.get("markets") or []):
                    if not isinstance(raw, dict):
                        continue
                    if raw.get("closed") is True:
                        continue
                    if is_excluded_category(_category(raw), excluded):
                        continue
                    raw2 = dict(raw)
                    ev_tags = ev.get("tags") if isinstance(ev.get("tags"), list) else []
                    raw2_events = raw2.get("events")
                    if not raw2_events:
                        raw2["events"] = [{"id": ev_id, "title": ev_title, "tags": ev_tags}]
                    elif isinstance(raw2_events, list) and isinstance(raw2_events[0], dict) \
                            and not raw2_events[0].get("tags"):
                        raw2["events"] = [dict(raw2_events[0], tags=ev_tags), *raw2_events[1:]]
                    cid = str(raw.get("conditionId") or raw.get("condition_id") or "")
                    zm = zh_markets.get(cid) or {}
                    m = self.upsert_raw(raw2)
                    if m is None:
                        continue
                    if isinstance(zm.get("question"), str) and zm["question"].strip():
                        m.question_zh = zm["question"].strip()
                    extras: dict[str, Any] = {}
                    if zh_title:
                        extras["_event_title_zh"] = zh_title
                    if isinstance(zm.get("groupItemTitle"), str) and zm["groupItemTitle"].strip():
                        extras["_option_label_zh"] = zm["groupItemTitle"].strip()
                    if extras:
                        try:
                            stored = json.loads(m.raw_json) if m.raw_json else {}
                            stored.update(extras)
                            m.raw_json = json.dumps(stored, ensure_ascii=False)
                        except Exception:  # noqa: BLE001
                            pass
                    count += 1
                if count >= limit:
                    limit_reached = True
                    break
            if stop or limit_reached or len(en_events) < ev_limit:
                break
            offset += len(en_events)
        return count

    def _fetch_locale_zh_page(self, *, offset: int, n: int,
                              sort_by_volume: bool) -> dict[str, dict[str, Any]]:
        """同一页再取一次 Gamma locale=zh，用官方中文标题回填 question_zh（不消耗 LLM token）。

        失败或适配器不支持 locale 时返回空字典，不影响英文市场入库。
        """
        try:
            try:
                rows = self.public.list_markets(
                    closed=False, limit=n, offset=offset,
                    order="volume24hr" if sort_by_volume else None,
                    ascending=False if sort_by_volume else None, locale="zh",
                )
            except TypeError:
                rows = self.public.list_markets(closed=False, limit=n, offset=offset, locale="zh")
        except Exception:  # noqa: BLE001
            return {}
        out: dict[str, dict[str, Any]] = {}
        for z in rows if isinstance(rows, list) else []:
            if not isinstance(z, dict):
                continue
            cid = z.get("conditionId") or z.get("condition_id")
            if cid:
                out[str(cid)] = z
        return out

    def _fetch_event_zh(self, event_id: Any) -> dict[str, Any]:
        """取 Gamma 同一事件的官方中文版（locale=zh）；失败/适配器不支持时返回 {}。"""
        if not event_id or self.public is None:
            return {}
        getter = getattr(self.public, "get_event", None)
        if getter is None:
            return {}
        try:
            ev = getter(str(event_id), locale="zh")
        except TypeError:
            try:
                ev = getter(str(event_id))
            except Exception:  # noqa: BLE001
                return {}
        except Exception:  # noqa: BLE001
            return {}
        return ev if isinstance(ev, dict) else {}

    def _apply_official_zh(self, m: Market, zh_ev: dict[str, Any]) -> bool:
        """把官方中文事件标题 / 选项标签 / 市场问题写入市场（不调用 LLM）。返回是否有更新。"""
        if not zh_ev:
            return False
        zh_title = str(zh_ev.get("title") or "").strip()
        zh_markets = {
            str(zm.get("conditionId") or zm.get("condition_id")): zm
            for zm in (zh_ev.get("markets") or []) if isinstance(zm, dict)
        }
        zm = zh_markets.get(str(m.id)) or {}
        changed = False
        extras: dict[str, Any] = {}
        if zh_title:
            extras["_event_title_zh"] = zh_title
        if isinstance(zm.get("groupItemTitle"), str) and zm["groupItemTitle"].strip():
            extras["_option_label_zh"] = zm["groupItemTitle"].strip()
        if isinstance(zm.get("question"), str) and zm["question"].strip() and not m.question_zh:
            m.question_zh = zm["question"].strip()
            changed = True
        if extras:
            try:
                stored = json.loads(m.raw_json) if m.raw_json else {}
                for k, v in extras.items():
                    if stored.get(k) != v:
                        stored[k] = v
                        changed = True
                if changed:
                    m.raw_json = json.dumps(stored, ensure_ascii=False)
            except Exception:  # noqa: BLE001
                return False
        return changed

    def backfill_official_zh(self, limit_events: int = 30) -> dict[str, int]:
        """给缺官方中文事件标题/选项标签的开放市场补抓 locale=zh（不消耗 LLM token）。

        覆盖搜索入库、旧版刷新留下的缺口；已全有中文的市场不产生请求。
        """
        rows = list(self.session.scalars(select(Market).where(Market.status == "OPEN")).all())
        need_events: dict[str, list[Market]] = {}
        for m in rows:
            raw: dict[str, Any] = {}
            if m.raw_json:
                try:
                    raw = json.loads(m.raw_json)
                except Exception:  # noqa: BLE001
                    raw = {}
            evs = raw.get("events") or []
            ev_title = evs[0].get("title") if evs and isinstance(evs[0], dict) else None
            missing_ev = bool(ev_title) and not raw.get("_event_title_zh")
            missing_opt = bool(raw.get("groupItemTitle")) and not raw.get("_option_label_zh")
            if not (missing_ev or missing_opt):
                continue
            ev_id = m.event_id or (str(evs[0].get("id")) if evs and isinstance(evs[0], dict) and evs[0].get("id") else None)
            if ev_id:
                need_events.setdefault(str(ev_id), []).append(m)
        stats = {"events_checked": 0, "markets_updated": 0}
        for ev_id, ms in list(need_events.items())[:max(0, limit_events)]:
            zh_ev = self._fetch_event_zh(ev_id)
            if not zh_ev:
                continue
            stats["events_checked"] += 1
            for m in ms:
                if self._apply_official_zh(m, zh_ev):
                    stats["markets_updated"] += 1
        if stats["markets_updated"]:
            self.session.flush()
        return stats

    def search_remote(self, q: str, limit: int = 20) -> list[Market]:
        """调用 Gamma public-search（覆盖全站），过滤低流动性/低成交量后入库并返回。"""
        if self.public is None:
            raise RuntimeError("public client not configured")
        if not q or not q.strip():
            raise ValueError("q required")
        data = self.public.search(q.strip(), limit_per_type=limit)
        events = data.get("events", []) if isinstance(data, dict) else []
        out: list[Market] = []
        seen: set[str] = set()
        for ev in events:
            if not isinstance(ev, dict):
                continue
            # public-search 只返回英文；同一事件再取官方中文版补事件标题/选项标签（不花 LLM token）
            zh_ev = self._fetch_event_zh(ev.get("id"))
            for raw in (ev.get("markets") or []):
                if not isinstance(raw, dict):
                    continue
                if raw.get("closed") is True:
                    continue
                if not self.passes_market_filter_raw(raw):
                    continue
                # 把父事件信息补进 market raw，便于后续展示事件标题
                if not raw.get("events"):
                    raw = {**raw, "events": [{"id": ev.get("id"), "title": ev.get("title")}]}
                m = self.upsert_raw(raw)
                if m is not None:
                    self._apply_official_zh(m, zh_ev)
                if m is not None and m.id not in seen:
                    seen.add(m.id)
                    out.append(m)
        return out

    def expire_ended_markets(self) -> int:
        """把已过 end_date 但仍为 OPEN 的市场标记为 CLOSED（只改本地状态，不删记录）。

        作用：首页/搜索不再展示这些已不可交易的市场；持仓结算与预测评分仍会按需
        closed=true 补查最终结算结果（它们只跳过 RESOLVED，不跳过 CLOSED）。
        注意：markets.status 有 CHECK 约束，只允许 OPEN/CLOSED/RESOLVED/UNKNOWN。
        """
        now = self.clock.now()
        ts = now_iso(self.clock)
        rows = self.session.scalars(select(Market).where(Market.status == "OPEN")).all()
        n = 0
        for m in rows:
            if not m.end_date_utc:
                continue
            try:
                end_dt = parse_iso(str(m.end_date_utc))
            except Exception:  # noqa: BLE001
                continue
            if end_dt is not None and end_dt <= now:
                m.status = "CLOSED"
                m.updated_at = ts
                n += 1
        if n:
            self.session.flush()
        return n

    def get(self, market_id: str) -> Market | None:
        return self.session.get(Market, market_id)

    def tokens(self, market_id: str) -> list[MarketToken]:
        return list(self.session.scalars(
            select(MarketToken).where(MarketToken.market_id == market_id)
            .order_by(MarketToken.outcome_index)
        ).all())

    def _ordered_visible_groups(self, *, query: str | None = None,
                                status: str | None = "OPEN",
                                new_only: bool = False) -> list[dict[str, Any]]:
        """返回按事件分组且排好序的可见市场。多选项事件只按事件级门槛判断，不再按子项成交量隐藏。

        new_only=True 为「新盘口」视图：按 Gamma createdAt 只保留 market_new_days 天内上架的，
        门槛改用 market_new_min_liquidity_usd（不要求成交量），并按上架时间从新到旧排序。
        """
        from collections import Counter

        from sqlalchemy import or_

        stmt = select(Market)
        if status:
            stmt = stmt.where(Market.status == status)
        search_mode = bool(query)
        if query:
            q = f"%{query}%"
            # 搜索同时匹配事件标题（存在 raw_json 的 events[0].title / _event_title_zh）
            stmt = stmt.where(or_(Market.question.ilike(q), Market.question_zh.ilike(q),
                                  Market.slug.ilike(q), Market.raw_json.ilike(q)))
        rows = list(self.session.scalars(stmt).all())
        event_counts = Counter(m.event_id for m in rows if m.event_id)
        excluded = self._excluded_categories()
        min_liq, min_vol = self._filter_thresholds()
        min_p, max_p = self._probability_thresholds()
        # 搜索是找具体市场：不受「只看新盘口」/成交量流动性/概率区间/类别排除等浏览过滤限制
        if search_mode:
            new_only = False
        cutoff: datetime | None = None
        if new_only:
            new_days, min_liq, _ = self._new_market_settings()
            cutoff = self.clock.now() - timedelta(days=new_days)
        now = self.clock.now()
        default_year = 2026
        try:
            default_year = int(now_iso(self.clock)[:4])
        except Exception:  # noqa: BLE001
            pass
        groups: dict[str, dict[str, Any]] = {}
        for m in rows:
            # 已到 end_date 的市场一律不展示（不管本地状态是否还停留在 OPEN）
            if m.end_date_utc:
                try:
                    end_dt = parse_iso(str(m.end_date_utc))
                except Exception:  # noqa: BLE001
                    end_dt = None
                if end_dt is not None and end_dt <= now:
                    continue
            raw: dict[str, Any] = {}
            if m.raw_json:
                try:
                    raw = json.loads(m.raw_json)
                except Exception:  # noqa: BLE001
                    raw = {}
            cat = m.category or _category(raw)
            if not search_mode and is_excluded_category(cat, excluded):
                continue
            label, vol, liq = _label_and_vol(m)
            created: datetime | None = None
            if new_only:
                created = raw_created_at(raw)
                if created is None or cutoff is None or created < cutoff:
                    continue
                if liq < min_liq:
                    continue
            elif not search_mode:
                is_multi = bool(m.event_id and event_counts.get(m.event_id, 0) > 1)
                if not is_multi and (liq < min_liq or vol < min_vol):
                    continue
                if raw:
                    try:
                        prices = raw_outcome_prices(raw)
                    except Exception:  # noqa: BLE001
                        prices = {}
                    if prices and not prices_within_probability_range(prices, min_p, max_p):
                        continue
            key = _event_group_key(m, raw)
            g = groups.setdefault(key, {"vol": ZERO, "max_vol": ZERO, "newest": None,
                                        "entries": []})
            g["vol"] += vol
            g["max_vol"] = max(g["max_vol"], vol)
            if created is not None and (g["newest"] is None or created > g["newest"]):
                g["newest"] = created
            sort_val = option_sort_value(label, default_year) if label is not None else None
            if sort_val is None:
                sort_val = option_sort_value(m.question, default_year)
            g["entries"].append({"m": m, "raw": raw, "vol": vol, "liq": liq,
                                 "sort_val": sort_val, "created": created})
        result: list[dict[str, Any]] = []
        if new_only:
            group_list = sorted(groups.items(), key=lambda kv: (
                -(kv[1]["newest"].timestamp() if kv[1]["newest"] is not None else 0.0),
                -kv[1]["vol"], -kv[1]["max_vol"], kv[0]))
        else:
            group_list = sorted(groups.items(), key=lambda kv: (-kv[1]["vol"], -kv[1]["max_vol"], kv[0]))
        for key, g in group_list:
            g["entries"].sort(key=lambda it: (
                0 if it["sort_val"] is not None else 1,
                it["sort_val"] if it["sort_val"] is not None else ZERO,
                -it["vol"], -it["liq"], it["m"].id,
            ))
            result.append({"key": key, "total_vol": g["vol"], "max_vol": g["max_vol"],
                           "entries": g["entries"]})
        return result

    def list_markets(self, *, query: str | None = None, status: str | None = "OPEN",
                     limit: int = 100, new_only: bool = False) -> list[Market]:
        ordered = [e["m"] for g in self._ordered_visible_groups(query=query, status=status,
                                                                 new_only=new_only)
                   for e in g["entries"]]
        return ordered[:limit]

    def list_market_groups(self, *, query: str | None = None, status: str | None = "OPEN",
                           limit: int = 50, new_only: bool = False) -> list[dict[str, Any]]:
        """首页主盘口列表：同一事件（盘口）一组，只给主盘口 + 当前最热门子选项 + 全部子选项。"""
        from app.main import market_context_fields, market_dict

        out: list[dict[str, Any]] = []
        for g in self._ordered_visible_groups(query=query, status=status, new_only=new_only):
            entries = g["entries"]
            if not entries:
                continue
            first = entries[0]
            is_group = len(entries) > 1
            ctx_first = market_context_fields(first["m"])
            event_title = ctx_first.get("event_title")
            event_title_zh = ctx_first.get("event_title_zh")
            if is_group:
                title = event_title_zh or event_title or first["m"].question_zh or first["m"].question or first["m"].id
            else:
                title = first["m"].question_zh or first["m"].question or first["m"].id
            hot_entry = max(entries, key=lambda e: (e["vol"], e["liq"], e["m"].id))
            out.append({
                "group_key": g["key"],
                "event_id": first["m"].event_id,
                "title": title,
                "title_original": event_title,
                "event_title_zh": event_title_zh,
                "is_group": is_group,
                "market_count": len(entries),
                "total_volume": money_str(g["total_vol"]),
                "hot_market": market_dict(hot_entry["m"]),
                "markets": [market_dict(e["m"]) for e in entries],
            })
            if len(out) >= limit:
                break
        return out

    def book(self, token_id: str) -> OrderBookDTO | None:
        if self.public is not None:
            try:
                return self.public.get_book(token_id)
            except Exception:  # noqa: BLE001
                pass
        snap = self.session.scalar(
            select(OrderbookSnapshot).where(OrderbookSnapshot.token_id == token_id)
            .order_by(OrderbookSnapshot.ts.desc()).limit(1)
        )
        if snap is None:
            return None
        from app.clock import parse_iso

        ts_ms = int((parse_iso(snap.ts).timestamp() if parse_iso(snap.ts) else 0) * 1000)
        raw = {"timestamp": ts_ms, "bids": json.loads(snap.bids_json), "asks": json.loads(snap.asks_json)}
        book = PolymarketPublicClient.parse_book(token_id, raw)
        book.source = "SNAPSHOT"
        return book

    def fee_rate(self, market: Market) -> Decimal:
        if market.fee_rate is not None:
            return D(market.fee_rate)
        return category_rate(market.category)

    def latest_book_snapshot(self, token_id: str) -> OrderbookSnapshot | None:
        return self.session.scalar(
            select(OrderbookSnapshot).where(OrderbookSnapshot.token_id == token_id)
            .order_by(OrderbookSnapshot.ts.desc()).limit(1)
        )

    def save_book_snapshot(self, book: OrderBookDTO, ts_iso: str) -> OrderbookSnapshot:
        rows_bids = [{"price": f"{b.price:f}", "size": f"{b.size:f}"} for b in book.bids]
        rows_asks = [{"price": f"{a.price:f}", "size": f"{a.size:f}"} for a in book.asks]
        row = OrderbookSnapshot(
            token_id=book.token_id, ts=ts_iso,
            bids_json=json.dumps(rows_bids, ensure_ascii=False),
            asks_json=json.dumps(rows_asks, ensure_ascii=False),
            best_bid=money_str(book.best_bid) if book.best_bid is not None else None,
            best_ask=money_str(book.best_ask) if book.best_ask is not None else None,
            spread=money_str(book.spread) if book.spread is not None else None,
            created_at=ts_iso,
        )
        self.session.add(row)
        self.session.flush()
        return row
