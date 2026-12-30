import json
from decimal import Decimal

from app.services.market import MarketService


def _raw(cid, liq, vol, question="Q", fee_type="politics_fees"):
    return {
        "id": cid, "conditionId": cid, "question": question, "slug": cid,
        "outcomes": '["Yes", "No"]', "outcomePrices": '["0.5", "0.5"]',
        "clobTokenIds": f'["{cid}-YES", "{cid}-NO"]', "closed": False, "active": True,
        "acceptingOrders": True, "enableOrderBook": True, "negRisk": False,
        "orderPriceMinTickSize": 0.01, "orderMinSize": 5, "endDate": "2027-01-01T00:00:00Z",
        "description": "rules", "feeSchedule": {"rate": 0.01}, "feeType": fee_type,
        "liquidityNum": liq, "volume24hr": vol,
    }


class FakePublic:
    def __init__(self, markets=None, search_data=None):
        self.markets = markets or []
        self.search_data = search_data or {"events": []}

    def list_markets(self, *, closed=False, limit=50, offset=0, order=None, ascending=None):
        return self.markets[offset:offset + limit]

    def search(self, q, limit_per_type=10):
        return self.search_data


def test_refresh_filters_low_liquidity_and_low_volume_and_sorts(session, clock, config):
    fake = FakePublic(markets=[
        _raw("0xhigh", 10000, 20000, "High volume"),
        _raw("0xlowliq", 1000, 15000, "Low liquidity"),
        _raw("0xhigh2", 8000, 6000, "Second high"),
        _raw("0xlowvol", 50000, 1000, "Low volume"),
    ])
    svc = MarketService(session, fake, clock)
    count = svc.refresh_from_public(limit=100)
    assert count == 2
    ids = {m.id for m in svc.list_markets(limit=100)}
    assert ids == {"0xhigh", "0xhigh2"}
    # 低流动性/低成交量的市场没有入库
    assert svc.get("0xlowliq") is None and svc.get("0xlowvol") is None
    # 列表按 24h 成交量降序
    ordered = [m.id for m in svc.list_markets(limit=100)]
    assert ordered == ["0xhigh", "0xhigh2"]
    # 最多返回 limit 个
    assert [m.id for m in svc.list_markets(limit=1)] == ["0xhigh"]


def test_list_hides_existing_low_quality_and_thresholds_configurable(session, clock, config):
    svc = MarketService(session, None, clock)
    # 直接 upsert 低质量市场（模拟历史遗留），列表应过滤掉
    svc.upsert_raw(_raw("0xoldlow", 100, 100, "Old low"))
    svc.upsert_raw(_raw("0xgood", 9000, 9000, "Good"))
    assert [m.id for m in svc.list_markets(limit=100)] == ["0xgood"]
    # 提高阈值后 good 也被过滤
    config.set("market_filter_min_liquidity_usd", "10000", "test")
    assert svc.list_markets(limit=100) == []


def test_excluded_categories_filtered_on_ingest_and_list(session, clock, config):
    # 默认排除 sports / crypto / combos 等纯概率事件，即使流动性与成交量很高也过滤
    fake = FakePublic(markets=[
        _raw("0xsport", 100000, 100000, "Team A vs Team B", fee_type="sports_v3"),
        _raw("0xcrypto", 100000, 100000, "BTC up or down?", fee_type="crypto_v2"),
        _raw("0xpolitics", 50000, 50000, "Will X win?", fee_type="politics_fees"),
    ])
    svc = MarketService(session, fake, clock)
    count = svc.refresh_from_public(limit=100, sort_by_volume=False)
    assert count == 1
    assert svc.get("0xsport") is None and svc.get("0xcrypto") is None
    assert [m.id for m in svc.list_markets(limit=100)] == ["0xpolitics"]
    # 修改排除配置后可放开 sports
    config.set("market_excluded_categories", ["crypto", "combos"], "test")
    fake2 = FakePublic(markets=[_raw("0xsport2", 100000, 100000, "Team C vs Team D", fee_type="sports_v3")])
    svc2 = MarketService(session, fake2, clock)
    assert svc2.refresh_from_public(limit=100, sort_by_volume=False) == 1
    assert "0xsport2" in {m.id for m in svc2.list_markets(limit=100)}


def test_search_remote_filters_before_insert(session, clock, config):
    good = _raw("0xgood", 12000, 12000, "Good search result")
    low = _raw("0xlow", 100, 99999, "Low liq search result")
    fake = FakePublic(search_data={"events": [{"id": "e1", "title": "Event", "markets": [good, low]}]})
    svc = MarketService(session, fake, clock)
    found = svc.search_remote("good", limit=20)
    assert [m.id for m in found] == ["0xgood"]
    assert svc.get("0xlow") is None
    assert svc.get("0xgood") is not None


def _event_raw(cid, liq, vol, question, *, event_id, event_title, label=None, slug=None):
    raw = _raw(cid, liq, vol, question)
    raw["slug"] = slug or cid
    if label is not None:
        raw["groupItemTitle"] = label
    raw["events"] = [{"id": event_id, "title": event_title}]
    return raw


def test_list_groups_same_event_markets_and_orders_by_numeric_option(session, clock, config):
    fake = FakePublic(markets=[
        _event_raw("0x10", 9000, 30000, "Will 10 Fed rate cuts happen?", event_id="e1",
                   event_title="How many Fed rate cuts in 2026?", label="10"),
        _raw("0xsingle", 9000, 25000, "Single hot market"),
        _event_raw("0x2", 9000, 29000, "Will 2 Fed rate cuts happen?", event_id="e1",
                   event_title="How many Fed rate cuts in 2026?", label="2"),
        _event_raw("0x12", 9000, 20000, "Will 12 or more Fed rate cuts happen?", event_id="e1",
                   event_title="How many Fed rate cuts in 2026?", label="12+"),
        _event_raw("0x1", 9000, 26000, "Will 1 Fed rate cut happen?", event_id="e1",
                   event_title="How many Fed rate cuts in 2026?", label="1"),
    ])
    svc = MarketService(session, fake, clock)
    svc.refresh_from_public(limit=100)
    # 同事件市场总数 30000+29000+20000+26000=105000 > 单市场 25000，整组排前面
    # 组内按选项数值从小到大（1,2,10,12），而不是按成交量散落
    assert [m.id for m in svc.list_markets(limit=100)] == ["0x1", "0x2", "0x10", "0x12", "0xsingle"]


def test_list_orders_signed_option_labels_around_zero(session, clock, config):
    labels = ["50+ bps decrease", "25 bps increase", "No change", "25 bps decrease", "50+ bps increase"]
    fake = FakePublic(markets=[
        _event_raw(f"0x{i}", 9000, 10000 + i, f"Q{i}", event_id="efed",
                   event_title="Fed Decision in January?", label=lab)
        for i, lab in enumerate(labels)
    ])
    svc = MarketService(session, fake, clock)
    svc.refresh_from_public(limit=100)
    import json
    ordered = [json.loads(m.raw_json).get("groupItemTitle") for m in svc.list_markets(limit=100)]
    assert ordered == ["50+ bps decrease", "25 bps decrease", "No change", "25 bps increase", "50+ bps increase"]


def test_list_orders_numeric_labels_with_units_ranges_and_dates(session, clock, config):
    fake = FakePublic(markets=[
        _event_raw("0xa", 9000, 10000, "A 360m-400m", event_id="ebox", event_title="Box Office", label="360m-400m"),
        _event_raw("0xb", 9000, 10000, "A 400m+", event_id="ebox", event_title="Box Office", label="400m+"),
        _event_raw("0xc", 9000, 10000, "A 340m-360m", event_id="ebox", event_title="Box Office", label="340m-360m"),
        _event_raw("0xd", 9000, 9999, "B ↓ 35,000", event_id="ebtc", event_title="Bitcoin", label="↓ 35,000"),
        _event_raw("0xe", 9000, 9998, "B ↑ 90,000", event_id="ebtc", event_title="Bitcoin", label="↑ 90,000"),
        _event_raw("0xf", 9000, 9997, "B ↓ 5,000", event_id="ebtc", event_title="Bitcoin", label="↓ 5,000"),
        _event_raw("0xg", 9000, 9996, "C December 31", event_id="edate", event_title="Ceasefire", label="December 31"),
        _event_raw("0xh", 9000, 9995, "C March 31, 2027", event_id="edate", event_title="Ceasefire", label="March 31, 2027"),
    ])
    svc = MarketService(session, fake, clock)
    svc.refresh_from_public(limit=100)
    ids = [m.id for m in svc.list_markets(limit=100)]
    # 三组各自连续，组内按数值/日期升序
    assert ids[:3] == ["0xc", "0xa", "0xb"]
    assert ids[3:6] == ["0xf", "0xd", "0xe"]
    assert ids[6:8] == ["0xg", "0xh"]


def test_list_groups_contiguous_even_when_group_volume_lower_than_leader(session, clock, config):
    fake = FakePublic(markets=[
        _event_raw("0xa1", 9000, 12000, "A 2", event_id="ea", event_title="Event A", label="2"),
        _raw("0xhot", 9000, 50000, "Hot single"),
        _event_raw("0xa2", 9000, 11000, "A 1", event_id="ea", event_title="Event A", label="1"),
        _event_raw("0xb1", 9000, 9000, "B 3", event_id="eb", event_title="Event B", label="3"),
        _event_raw("0xb2", 9000, 8000, "B 1", event_id="eb", event_title="Event B", label="1"),
    ])
    svc = MarketService(session, fake, clock)
    svc.refresh_from_public(limit=100)
    ids = [m.id for m in svc.list_markets(limit=100)]
    # 单市场 50000 第一；Event A 合计 23000 第二且两个成员相邻；Event B 合计 17000 最后
    assert ids == ["0xhot", "0xa2", "0xa1", "0xb2", "0xb1"]


def test_market_dict_exposes_independent_yes_no_prices_and_daily_change(session, clock, config):
    from app.main import market_dict

    raw = _raw("0xpriced", 9000, 12000, "Will X happen?")
    raw["outcomes"] = '["No", "Yes"]'
    raw["outcomePrices"] = '["0.39", "0.63000000"]'
    raw["oneDayPriceChange"] = "0.05"
    svc = MarketService(session, FakePublic(), clock)
    m = svc.upsert_raw(raw)
    d = market_dict(m)
    assert d["yes_price"] == "0.63000000"
    assert d["no_price"] == "0.39000000"
    raw["outcomePrices"] = '["invalid", "0.63"]'
    partial = market_dict(svc.upsert_raw(raw))
    assert partial["yes_price"] == "0.63000000"
    assert partial["no_price"] is None
    assert d["price_change_24h"] == "0.05000000"
    # 缺少价格时返回 None，不伪造 0
    raw2 = _raw("0xnoprice", 9000, 12000, "No price?")
    raw2.pop("outcomes", None)
    raw2.pop("outcomePrices", None)
    m2 = svc.upsert_raw(raw2)
    d2 = market_dict(m2)
    assert d2["yes_price"] is None
    assert d2["price_change_24h"] is None


class LocalizedFakePublic(FakePublic):
    """Gamma locale=zh 替身：同一 conditionId 返回官方中文标题与选项标签。"""

    def __init__(self, markets=None, zh=None, zh_fails=False):
        super().__init__(markets=markets)
        self.zh = zh or {}
        self.zh_fails = zh_fails

    def list_markets(self, *, closed=False, limit=50, offset=0, order=None, ascending=None, locale=None):
        if locale == "zh":
            if self.zh_fails:
                raise RuntimeError("zh unavailable")
            out = []
            for raw in self.markets[offset:offset + limit]:
                zh = self.zh.get(raw["conditionId"])
                if zh:
                    raw = {**raw, **zh}
                out.append(raw)
            return out
        return self.markets[offset:offset + limit]


def test_refresh_uses_official_chinese_from_gamma_locale_zh(session, clock, config):
    raw = _raw("0xzh", 9000, 12000, "Will the Fed decrease rates?")
    zh = {"0xzh": {"question": "美联储会降息吗？", "groupItemTitle": "降息"}}
    svc = MarketService(session, LocalizedFakePublic(markets=[raw], zh=zh), clock)
    assert svc.refresh_from_public(limit=10) == 1
    m = svc.get("0xzh")
    assert m.question == "Will the Fed decrease rates?"  # 原文保留
    assert m.question_zh == "美联储会降息吗？"  # 官方中文直接入库，不调用 LLM


def test_refresh_keeps_working_when_locale_zh_unavailable(session, clock, config):
    raw = _raw("0xen", 9000, 12000, "Will X happen?")
    svc = MarketService(session, LocalizedFakePublic(markets=[raw], zh_fails=True), clock)
    assert svc.refresh_from_public(limit=10) == 1
    m = svc.get("0xen")
    assert m.question == "Will X happen?" and m.question_zh is None


def test_list_hides_extreme_probability_markets_outside_8_to_92(session, clock, config):
    def with_prices(cid, vol, yes_price, no_price="auto"):
        r = _raw(cid, 9000, vol, f"Market {cid}")
        if no_price == "auto":
            no_price = None if yes_price is None else 1 - yes_price
        outs, ps = [], []
        if yes_price is not None:
            outs.append("Yes")
            ps.append(str(yes_price))
        if no_price is not None:
            outs.append("No")
            ps.append(str(no_price))
        if outs:
            r["outcomes"] = json.dumps(outs)
            r["outcomePrices"] = json.dumps(ps)
        else:
            r.pop("outcomePrices", None)
        return r

    svc = MarketService(session, None, clock)
    svc.upsert_raw(with_prices("0xlow", 50000, 0.005))
    svc.upsert_raw(with_prices("0xhigh", 49000, 0.995))
    svc.upsert_raw(with_prices("0xedge_lo", 48000, "0.08", "0.92"))
    svc.upsert_raw(with_prices("0xedge_hi", 47000, "0.92", "0.08"))
    svc.upsert_raw(with_prices("0xmid", 46000, 0.5))
    svc.upsert_raw(with_prices("0xunknown", 45000, None, None))  # 缺价格不隐藏
    # YES/NO 缓存参考价不强制合计 100%：只要任一边超出区间就隐藏
    svc.upsert_raw(with_prices("0xskew", 44000, 0.15, 0.96))
    svc.upsert_raw(with_prices("0xrevskew", 43000, 0.96, 0.15))
    svc.upsert_raw(with_prices("0xboth_mid", 42000, 0.15, 0.80))
    svc.upsert_raw(with_prices("0xonlyyes", 41000, 0.15, None))
    svc.upsert_raw(with_prices("0xonlyno_bad", 40000, None, 0.95))
    ids = [m.id for m in svc.list_markets(limit=100)]
    assert ids == ["0xedge_lo", "0xedge_hi", "0xmid", "0xunknown", "0xboth_mid", "0xonlyyes"]
    config.set("market_filter_min_probability", "0.10", "test")
    ids2 = [m.id for m in svc.list_markets(limit=100)]
    assert "0xedge_lo" not in ids2 and "0xmid" in ids2


class FakeEventsPublic:
    """Gamma /events（含 locale=zh）替身：事件内含完整子市场。"""

    def __init__(self, en_events=None, zh_events=None):
        self.en_events = en_events or []
        self.zh_events = zh_events or []
        self.event_calls = []

    def list_events(self, *, closed=False, limit=20, offset=0, order=None, ascending=None, locale=None):
        self.event_calls.append({"offset": offset, "locale": locale})
        arr = self.zh_events if locale == "zh" else self.en_events
        return arr[offset:offset + limit]

    def list_markets(self, **kwargs):  # events 路径不应回退到逐市场拉取
        raise AssertionError("应优先使用 events 拉取")


def _ev_market(cid, question, label, vol, liq=9000, prices=("0.3", "0.7")):
    r = _raw(cid, liq, vol, question)
    r["groupItemTitle"] = label
    r["outcomePrices"] = f'["{prices[0]}", "{prices[1]}"]'
    return r


def test_refresh_from_events_ingests_full_event_with_chinese_titles_and_all_suboptions(session, clock, config):
    ev = {"id": "ev-ai", "title": "Which AI companies default before 2028?", "volume24hr": 600000,
          "liquidity": 200000, "tags": [{"slug": "tech", "label": "Tech"}],
          "markets": [
              _ev_market("0xai1", "Will OpenAI default before 2028?", "OpenAI", 50000),
              _ev_market("0xai2", "Will Cohere default before 2028?", "Cohere", 12),  # 低成交量子项也必须入库
              _ev_market("0xai3", "Will Together AI default before 2028?", "Together AI", 300),
          ]}
    zh_ev = {"id": "ev-ai", "title": "哪些人工智能公司会在 2028 年之前倒闭？",
             "markets": [
                 {"conditionId": "0xai1", "question": "OpenAI会在2028年前违约吗？", "groupItemTitle": "OpenAI"},
                 {"conditionId": "0xai2", "question": "Cohere会在2028年前违约吗？", "groupItemTitle": "Cohere"},
                 {"conditionId": "0xai3", "question": "Together AI会在2028年前违约吗？", "groupItemTitle": "Together AI"},
             ]}
    fake = FakeEventsPublic(en_events=[ev], zh_events=[zh_ev])
    svc = MarketService(session, fake, clock)
    assert svc.refresh_from_public(limit=10) == 3
    m2 = svc.get("0xai2")
    assert m2 is not None and m2.event_id == "ev-ai"
    assert m2.question == "Will Cohere default before 2028?"  # 英文原文保留
    assert m2.question_zh == "Cohere会在2028年前违约吗？"
    import json
    raw = json.loads(m2.raw_json)
    assert raw["_event_title_zh"] == "哪些人工智能公司会在 2028 年之前倒闭？"
    assert raw["_option_label_zh"] == "Cohere"


def test_refresh_from_events_stores_tags_and_display_category(session, clock, config):
    from app.main import market_dict

    raw = _ev_market("0xpol1", "Will X win the nomination?", "X", 50000)
    raw["feeType"] = "politics_elections_fees"
    raw["feeSchedule"] = {"rate": 0.05}
    ev = {"id": "ev-pol", "title": "Nominee 2028", "volume24hr": 600000, "liquidity": 200000,
          "tags": [{"slug": "politics", "label": "Politics"}, {"slug": "elections", "label": "Elections"}],
          "markets": [raw]}
    svc = MarketService(session, FakeEventsPublic(en_events=[ev]), clock)
    assert svc.refresh_from_public(limit=10) == 1
    m = svc.get("0xpol1")
    stored = json.loads(m.raw_json)
    assert stored["events"][0]["tags"][0]["slug"] == "politics"
    d = market_dict(m)
    assert d["category"] == "politics_elections"  # 原手续费分类保留，用于过滤与费率回退
    assert d["display_category"] == "politics"    # 展示优先用真实内容标签


def test_refresh_from_events_skips_excluded_event_category(session, clock, config):
    sport = {"id": "ev-sport", "title": "Team A vs Team B", "volume24hr": 900000, "liquidity": 900000,
             "tags": [{"slug": "sports", "label": "体育"}],
             "markets": [_raw("0xspo", 900000, 900000, "Team A vs Team B")]}
    tech = {"id": "ev-tech", "title": "AI?", "volume24hr": 100000, "liquidity": 50000,
            "tags": [{"slug": "tech", "label": "Tech"}],
            "markets": [_ev_market("0xtechok", "Will X happen?", "X", 20000)]}
    svc = MarketService(session, FakeEventsPublic(en_events=[sport, tech]), clock)
    assert svc.refresh_from_public(limit=10) == 1
    assert svc.get("0xspo") is None and svc.get("0xtechok") is not None


def test_market_groups_show_event_with_hottest_child_and_ordered_suboptions(session, clock, config):
    import json
    from app.services.market import MarketService as MS
    raw_ev = {"id": "ev-ai", "title": "Which AI companies default before 2028?", "volume24hr": 600000,
              "liquidity": 100000, "tags": [{"slug": "tech"}], "markets": [
                  _ev_market("0xg1", "Will OpenAI default?", "OpenAI", 50000),
                  _ev_market("0xg2", "Will Cohere default?", "Cohere", 120),
                  _ev_market("0xg3", "Will Together AI default?", "Together AI", 800),
                  _ev_market("0xg4", "Will Extreme Co default?", "Extreme", 30000, prices=("0.005", "0.995")),
              ]}
    zh_ev = {"id": "ev-ai", "title": "哪些人工智能公司会在 2028 年之前倒闭？", "markets": [
        {"conditionId": "0xg1", "question": "OpenAI会违约吗？", "groupItemTitle": "OpenAI"},
        {"conditionId": "0xg2", "question": "Cohere会违约吗？", "groupItemTitle": "Cohere"},
        {"conditionId": "0xg3", "question": "Together AI会违约吗？", "groupItemTitle": "Together AI"},
        {"conditionId": "0xg4", "question": "Extreme会违约吗？", "groupItemTitle": "Extreme"},
    ]}
    svc = MS(session, FakeEventsPublic(en_events=[raw_ev], zh_events=[zh_ev]), clock)
    svc.refresh_from_public(limit=10)
    groups = svc.list_market_groups(limit=10)
    assert len(groups) == 1
    g = groups[0]
    assert g["is_group"] is True
    assert g["title"] == "哪些人工智能公司会在 2028 年之前倒闭？"
    # 子项按成交量降序（无数字标签）；极端概率子项按规则隐藏
    assert [m["id"] for m in g["markets"]] == ["0xg1", "0xg3", "0xg2"]
    assert g["market_count"] == 3
    assert g["hot_market"]["id"] == "0xg1"  # 最热门（24h 成交量最高）
    # 低成交量子项仍然保留在展开列表
    assert g["markets"][2]["option_label_zh"] == "Cohere"
    assert g["event_title_zh"] == "哪些人工智能公司会在 2028 年之前倒闭？"


class FakeNewEventsPublic:
    """Gamma /events 按 createdAt 倒序替身（记录 order/ascending）。"""

    def __init__(self, events):
        self.events = events
        self.calls = []

    def list_events(self, *, closed=False, limit=20, offset=0, order=None, ascending=None, locale=None):
        self.calls.append({"order": order, "ascending": ascending, "locale": locale, "offset": offset})
        return self.events[offset:offset + limit]

    def list_markets(self, **kwargs):
        raise AssertionError("新盘口刷新应优先使用 events")


def _new_event(ev_id, created_at, liquidity, markets, title="New event", tags=None):
    return {"id": ev_id, "title": title, "createdAt": created_at, "volume24hr": 0,
            "liquidity": liquidity, "tags": tags or [{"slug": "politics"}], "markets": markets}


def test_refresh_new_surfaces_recent_low_volume_markets_and_skips_old_or_illiquid(session, clock, config):
    recent_raw = _ev_market("0xnew", "Will brand new thing happen?", "Yes", 20, liq=800)
    recent_raw.pop("createdAt", None)  # 子市场 raw 不带 createdAt 时应继承事件上架时间
    recent = _new_event("ev-new", "2026-12-18T10:00:00Z", 2000, [recent_raw])
    old = _new_event("ev-old", "2026-01-01T00:00:00Z", 50000,
                     [_ev_market("0xold", "Old low volume market", "Old", 20, liq=800)])
    illiquid = _new_event("ev-dry", "2026-12-18T11:00:00Z", 100,
                          [_ev_market("0xdry", "Too illiquid new market", "Dry", 20, liq=100)])
    sport = _new_event("ev-sport", "2026-12-18T12:00:00Z", 5000,
                       [_ev_market("0xsportnew", "Team A vs Team B", "A", 20, liq=1000)],
                       tags=[{"slug": "sports"}])
    fake = FakeNewEventsPublic([sport, recent, illiquid, old])
    svc = MarketService(session, fake, clock)
    assert svc.refresh_new_from_public() == 1
    assert fake.calls[0]["order"] == "createdAt" and fake.calls[0]["ascending"] is False
    assert svc.get("0xold") is None and svc.get("0xdry") is None and svc.get("0xsportnew") is None
    m = svc.get("0xnew")
    assert m is not None
    raw = json.loads(m.raw_json)
    assert raw["createdAt"] == "2026-12-18T10:00:00Z"
    # 新盘口视图能看到低成交量新盘口；常规热门视图仍把它当低成交量过滤
    groups = svc.list_market_groups(new_only=True)
    assert [x["id"] for g in groups for x in g["markets"]] == ["0xnew"]
    assert svc.list_market_groups() == []


def test_new_view_orders_by_created_at_desc_and_excludes_old_high_volume(session, clock, config):
    fake = FakeNewEventsPublic([])
    svc = MarketService(session, fake, clock)
    newer = _ev_market("0xnewer", "Will newer thing happen?", "Newer", 10, liq=900)
    newer["createdAt"] = "2026-12-19T08:00:00Z"
    older = _ev_market("0xolder", "Will older thing happen?", "Older", 999999, liq=900)
    older["createdAt"] = "2026-12-15T08:00:00Z"
    stale = _ev_market("0xstale", "Old listed market", "Stale", 50000, liq=9000)
    stale["createdAt"] = "2026-11-01T08:00:00Z"
    for raw in (older, stale, newer):
        svc.upsert_raw(raw)
    groups = svc.list_market_groups(new_only=True)
    assert [g["markets"][0]["id"] for g in groups] == ["0xnewer", "0xolder"]
    # 常规视图不显示低成交量新盘口
    assert [m.id for m in svc.list_markets(limit=10)] == ["0xstale"]


def test_new_view_thresholds_and_days_are_configurable(session, clock, config):
    svc = MarketService(session, FakeNewEventsPublic([]), clock)
    raw = _ev_market("0xcfg", "Configurable new market", "C", 10, liq=800)
    raw["createdAt"] = "2026-12-10T08:00:00Z"
    svc.upsert_raw(raw)
    assert svc.list_market_groups(new_only=True) == []  # 默认近 7 天，12-10 已过期
    config.set("market_new_days", 14, "test")
    config.set("market_new_min_liquidity_usd", "1000", "test")
    assert svc.list_market_groups(new_only=True) == []  # 流动性 800 < 1000
    config.set("market_new_min_liquidity_usd", "500", "test")
    assert [g["markets"][0]["id"] for g in svc.list_market_groups(new_only=True)] == ["0xcfg"]


def test_search_matches_event_title_and_ignores_browse_filters(session, clock, config):
    """搜索事件英文/中文标题也能命中；搜索不受只看新盘口、成交量/流动性、概率区间限制。"""
    svc = MarketService(session, None, clock)
    raw = _raw("0xbill", 100, 100, "Will AI-chip export licensing become law this year?")
    raw["outcomes"] = '["Yes", "No"]'
    raw["outcomePrices"] = '["0.25", "0.75"]'
    raw["events"] = [{"id": "ev-bills", "title": "Which bills will become law in 2026?"}]
    raw["createdAt"] = "2026-02-24T13:24:12Z"
    raw["_event_title_zh"] = "哪些法案将在2026年成为法律？"
    svc.upsert_raw(raw)
    # 常规浏览：低流动性/成交量 + 老盘口 → 不显示
    assert svc.list_market_groups() == []
    assert svc.list_market_groups(new_only=True) == []
    # 搜索事件英文标题：命中，且忽略 new_only 与门槛
    groups = svc.list_market_groups(query="Which bills will become law in 2026?", new_only=True)
    assert [m["id"] for g in groups for m in g["markets"]] == ["0xbill"]
    # 搜索事件中文标题也可命中（raw_json 内含 _event_title_zh）
    groups_zh = svc.list_market_groups(query="哪些法案将在2026年成为法律")
    assert [m["id"] for g in groups_zh for m in g["markets"]] == ["0xbill"]


def test_expired_markets_hidden_and_marked_expired(session, clock, config):
    svc = MarketService(session, None, clock)
    raw = _raw("0xexp", 9000, 9000, "Already ended market")
    raw["endDate"] = "2026-12-19T00:00:00Z"  # 早于测试时钟 2026-12-19 12:00Z
    svc.upsert_raw(raw)
    assert svc.get("0xexp").status == "CLOSED"
    assert svc.list_market_groups() == []
    assert svc.list_market_groups(query="Already ended") == []
    # 历史遗留仍是 OPEN 的过期市场：列表隐藏 + 清理任务改为 CLOSED
    m = svc.get("0xexp")
    m.status = "OPEN"
    session.flush()
    assert svc.list_market_groups() == []
    assert svc.expire_ended_markets() == 1
    assert svc.get("0xexp").status == "CLOSED"
    # 未到期的 OPEN 市场不受影响
    ok_raw = _raw("0xtodo", 9000, 9000, "Still tradable")
    svc.upsert_raw(ok_raw)
    assert svc.get("0xtodo").status == "OPEN"
    assert svc.expire_ended_markets() == 0


class FakeZhEventPublic(FakePublic):
    def __init__(self, search_data, zh_events):
        super().__init__(search_data=search_data)
        self.zh_events = zh_events
        self.event_calls = []

    def get_event(self, event_id, *, locale=None):
        self.event_calls.append((str(event_id), locale))
        return self.zh_events.get(str(event_id))


def test_search_remote_enriches_official_chinese_event_title_and_labels(session, clock, config):
    en = _raw("0xai", 12000, 12000, "Will AI-chip export licensing become law this year?")
    en["groupItemTitle"] = "AI-chip export licensing"
    en["events"] = [{"id": "ev-bills", "title": "Which bills will become law in 2026?"}]
    zh_event = {"id": "ev-bills", "title": "哪些法案将在2026年成为法律？", "markets": [
        {"conditionId": "0xai", "groupItemTitle": "AI芯片出口许可",
         "question": "AI芯片出口许可今年会成为法律吗？"},
    ]}
    fake = FakeZhEventPublic({"events": [{"id": "ev-bills", "title": "Which bills will become law in 2026?",
                                          "markets": [en]}]}, {"ev-bills": zh_event})
    svc = MarketService(session, fake, clock)
    found = svc.search_remote("Which bills will become law in 2026?")
    assert [m.id for m in found] == ["0xai"]
    assert fake.event_calls == [("ev-bills", "zh")]
    raw = json.loads(svc.get("0xai").raw_json)
    assert raw["_event_title_zh"] == "哪些法案将在2026年成为法律？"
    assert raw["_option_label_zh"] == "AI芯片出口许可"
    assert svc.get("0xai").question_zh == "AI芯片出口许可今年会成为法律吗？"


def test_backfill_official_zh_fills_existing_markets_missing_event_and_option_zh(session, clock, config):
    raw = _raw("0xold", 12000, 12000, "Will old bill become law?")
    raw["groupItemTitle"] = "Old bill"
    raw["events"] = [{"id": "ev-old", "title": "Which bills will become law in 2026?"}]
    zh_event = {"id": "ev-old", "title": "哪些法案将在2026年成为法律？", "markets": [
        {"conditionId": "0xold", "groupItemTitle": "旧法案", "question": "旧法案今年会成为法律吗？"},
    ]}
    fake = FakeZhEventPublic({"events": []}, {"ev-old": zh_event})
    svc = MarketService(session, fake, clock)
    svc.upsert_raw(raw)  # 模拟搜索入库留下的英文事件标题/选项标签
    stats = svc.backfill_official_zh()
    assert stats == {"events_checked": 1, "markets_updated": 1}
    m = svc.get("0xold")
    stored = json.loads(m.raw_json)
    assert stored["_event_title_zh"] == "哪些法案将在2026年成为法律？"
    assert stored["_option_label_zh"] == "旧法案"
    assert m.question_zh == "旧法案今年会成为法律吗？"
    # 已补齐后不再重复请求
    assert svc.backfill_official_zh() == {"events_checked": 0, "markets_updated": 0}
    assert len(fake.event_calls) == 1
