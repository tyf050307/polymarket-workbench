"""聪明钱参考观察名单：来自 reference/Polymarket交易策略与盈亏指标_新版.docx 附录，
整理在 10_SMART_MONEY_REFERENCE.md（2026-12-17 快照）。

用途：在「聪明钱研究」页面展示这些优秀钱包的擅长板块，以及它们最近在买什么。
性质：观察名单 / 人工研究方向参考，UNVERIFIED，不是候选池，不是跟单指令，不自动下单。
"""
from __future__ import annotations

import json
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock
from app.models import Market, MarketToken, Wallet, WalletPosition, WalletProfile, WalletTrade

SNAPSHOT_DATE = "2026-12-17"
SOURCE_LABEL = "10_SMART_MONEY_REFERENCE.md（2026-12-17 观察名单快照，二手整理 UNVERIFIED）"

_ECON = {"categories": ["economics", "finance_prices"],
         "keywords": ["fed", "interest rate", "rate cut", "rate hike", "inflation", "cpi", "fomc"]}
_GEO = {"categories": ["geopolitics", "world", "conflict"],
        "keywords": ["iran", "israel", "ceasefire", "ukraine", "russia", "hormuz", "strait",
                     "venezuela", "cuba", "taiwan", "war", "military", "invade"]}
_POL = {"categories": ["politics", "politics_elections"],
        "keywords": ["election", "nomination", "presidential", "prime minister", "senate", "governor"]}
_CULT = {"categories": ["culture", "entertainment"],
         "keywords": ["box office", "movie", "film", "oscar", "avengers", "spider-man", "hulk"]}
_TECH = {"categories": ["tech"],
         "keywords": ["ai ", " ai", "openai", "gpt", "gemini", "model", "arena", "hle", "anthropic"]}
_CRYPTO = {"categories": ["crypto", "crypto_v2"],
           "keywords": ["bitcoin", "btc", "ethereum", "eth", "crypto", "solana"]}
_SPORTS = {"categories": ["sports", "sports_v3"],
           "keywords": [" vs ", "o/u", "spread", "nba", "nfl", "premier league"]}
_COMMOD = {"categories": ["commodities"],
           "keywords": ["oil", "crude", "gold", "commodity", "brent", "wti"]}


def _sector(label: str, share: float, base: dict[str, list[str]]) -> dict[str, Any]:
    return {"label": label, "share": share, "categories": base["categories"], "keywords": base["keywords"]}


REFERENCE_WALLETS: list[dict[str, Any]] = [
    {
        "name": "MysticFind",
        "address": "0x7cf93583951552553bc0d243a8582a3410ed2798",
        "sectors": [_sector("经济/Fed", 0.71, _ECON), _sector("伊朗地缘", 0.18, _GEO)],
        "summary": "稳健型宏观 + 地缘；方向和题材最值得参考",
        "caution": "利润靠少数大单，别重仓跟",
        "history_note": "已平仓 141 个仓位 · 胜率 53.9% · 2026 年 12 个月全部为正",
        "profile_url": "https://polymarket.com/profile/0x7cf93583951552553bc0d243a8582a3410ed2798",
    },
    {
        "name": "Dreamlawn",
        "address": "0xeee1b757ce93e076fdb4c1f4ff183dc302c53e28",
        "sectors": [_sector("经济/Fed", 0.98, _ECON)],
        "summary": "纯 Fed 选手，只可当 Fed 判断的第二佐证",
        "caution": "极低频单发（开张吃一年），波动极大，不能当稳定跟单对象",
        "history_note": "54 个市场 · 267 笔交易 · 大奖集中在 Fed 会议单",
        "profile_url": "https://polymarket.com/profile/0xeee1b757ce93e076fdb4c1f4ff183dc302c53e28",
    },
    {
        "name": "schizohedgehog",
        "address": "0x4755188644460fc8140a18ccefc1e80b6a5e4158",
        "sectors": [_sector("Fed", 0.40, _ECON), _sector("商品/原油", 0.24, _COMMOD),
                    _sector("地缘", 0.10, _GEO), _sector("科技", 0.08, _TECH),
                    _sector("加密", 0.07, _CRYPTO), _sector("文化/电影", 0.05, _CULT)],
        "summary": "最值得参考：高胜率（82%）、板块与你最像",
        "caution": "有未实现浮盈成分，别把单笔大赢当常态",
        "history_note": "已平仓 83 个仓位 · 胜率 81.9% · profit factor 7.5",
        "profile_url": "https://polymarket.com/profile/0x4755188644460fc8140a18ccefc1e80b6a5e4158",
    },
    {
        "name": "seal7",
        "address": "0x2b9dbf4b6e0e11309a9d6d2a09b72f65f652adc0",
        "sectors": [_sector("政治/选举", 0.60, _POL), _sector("地缘", 0.20, _GEO),
                    _sector("科技/AI", 0.11, _TECH)],
        "summary": "全球选举专精，靠大量小仓累积",
        "caution": "加密是弱项（胜率 44%，-$17.5k），别抄加密单；经济/联储也弱",
        "history_note": "已平仓 929 个仓位 · 胜率 61.8% · PF 3.45",
        "profile_url": "https://polymarket.com/profile/0x2b9dbf4b6e0e11309a9d6d2a09b72f65f652adc0",
    },
    {
        "name": "hymolu",
        "address": "0x17e313bb9173febb23c865a2ef8a4e8e0eaf9ba5",
        "sectors": [_sector("地缘/伊朗", 1.0, _GEO)],
        "summary": "纯地缘专精：海峡/伊朗盘口的最佳参考样本",
        "caution": "交易频率低（快照时近 10 天未动），高概率重仓打法别盲目跟",
        "history_note": "已平仓 80 个仓位 · 胜率 65% · PF 111 · 最大亏损仅 -$546",
        "profile_url": "https://polymarket.com/profile/0x17e313bb9173febb23c865a2ef8a4e8e0eaf9ba5",
    },
    {
        "name": "wan123",
        "address": "0xde7be6d489bce070a959e0cb813128ae659b5f4b",
        "sectors": [_sector("体育", 0.41, _SPORTS), _sector("地缘", 0.36, _GEO),
                    _sector("政治", 0.10, _POL)],
        "summary": "板块判断可参考（地缘胜率 76%、体育 81%、政治 86%）",
        "caution": "仓位大起大落，千万别学仓位；经济/联储是弱项（-$113k）",
        "history_note": "历史已实现约 +$879k，但月度巨幅波动",
        "profile_url": "https://polymarket.com/profile/0xde7be6d489bce070a959e0cb813128ae659b5f4b",
    },
    {
        "name": "AllByMyseIf",
        "address": "0x5188fa0e8a77e87bc6a58e6781fdfc4e165cc804",
        "sectors": [_sector("地缘", 0.42, _GEO), _sector("加密", 0.13, _CRYPTO),
                    _sector("科技", 0.13, _TECH), _sector("政治", 0.09, _POL),
                    _sector("文化娱乐/Fed", 0.13, {**_ECON, "categories": list(set(_ECON["categories"] + _CULT["categories"])),
                                                   "keywords": _ECON["keywords"] + _CULT["keywords"]})],
        "summary": "高胜率多板块（85.9%），小额多打，打法与你接近",
        "caution": "持仓里有对冲结构，别逐笔照抄",
        "history_note": "已平仓 1,323 个仓位 · PF 5.49 · 15 个月 14 个月正",
        "profile_url": "https://polymarket.com/profile/0x5188fa0e8a77e87bc6a58e6781fdfc4e165cc804",
    },
    {
        "name": "iutwpfal",
        "address": "0xb89f5425341719d298dc2f5b9a92374f5fde1c44",
        "sectors": [_sector("科技/AI", 0.91, _TECH)],
        "summary": "科技/AI 模型盘专精（模型发布、Arena/HLE 分数盘）",
        "caution": "只在这类 AI 模型盘口时参考；单笔小靠量，胜率 55%",
        "history_note": "已平仓 1,825 个仓位 · PF 1.82 · 总 +$138.7k",
        "profile_url": "https://polymarket.com/profile/0xb89f5425341719d298dc2f5b9a92374f5fde1c44",
    },
]

# 文档 §三：不要学的人（做市机器人 / 假冠军）
NOT_TO_FOLLOW: list[dict[str, str]] = [
    {"name": "Robloxlegend2008", "reason": "49.5 万笔、$1.67 亿成交、返佣/返还高 → 高频做市机器人"},
    {"name": "0x2c3350…", "reason": "73 万笔、$9.18 亿成交 → 做市"},
    {"name": "BreakTheBank", "reason": "33.8 万笔、$2.17 亿成交、maker 返佣 $52 万 → 做市"},
    {"name": "xtxpleasecallme", "reason": "160 万笔、14.2 万个市场、奖励收入 $17.5 万 → 刷量脚本"},
    {"name": "0x492442…", "reason": "全时段已实现 -$285 万，仅靠短线浮盈上榜"},
    {"name": "CoffeeDespiser", "reason": "全时段已实现 -$5 万，靠单笔 $87 万大赢"},
    {"name": "0xEaab5847…", "reason": "仅 9 个市场、48 笔，靠 1¢ 彩票票中奖，不可复制"},
]


def _match_sector(ref: dict[str, Any], category: str | None, text: str | None) -> str | None:
    cat = (category or "").lower()
    low = (text or "").lower()
    # 先按市场类别精确/包含匹配，再按关键词兜底
    for s in ref["sectors"]:
        for c in s.get("categories", []):
            c2 = c.lower()
            if cat and (cat == c2 or c2 in cat or cat in c2):
                return s["label"]
    for s in ref["sectors"]:
        for kw in s.get("keywords", []):
            if kw and kw.lower() in low:
                return s["label"]
    return None


def _market_bits(session: Session, market_id: str | None, token_id: str | None,
                 trade_raw_json: str | None = None) -> dict[str, Any]:
    m = session.get(Market, market_id) if market_id else None
    tok = session.get(MarketToken, token_id) if token_id else None
    option_label = None
    event_title = None
    if m is not None and m.raw_json:
        try:
            raw = json.loads(m.raw_json)
            option_label = raw.get("groupItemTitle") or None
            events = raw.get("events") or []
            if events and isinstance(events[0], dict):
                event_title = events[0].get("title") or None
        except Exception:  # noqa: BLE001
            pass
    question = m.question if m else None
    question_zh = m.question_zh if m else None
    category = m.category if m else None
    outcome = tok.outcome if tok else None
    # 本地市场表没有该市场时，用 Data API 成交记录自带的 title/outcome 兜底（不依赖补抓元数据）
    if trade_raw_json and (m is None or outcome is None):
        try:
            traw = json.loads(trade_raw_json)
            if question is None and traw.get("title"):
                question = str(traw["title"])
            if outcome is None and traw.get("outcome"):
                outcome = str(traw["outcome"]).upper()
            if event_title is None and traw.get("event_slug"):
                event_title = str(traw["event_slug"])
        except Exception:  # noqa: BLE001
            pass
    return {
        "market_id": market_id,
        "question": question,
        "question_zh": question_zh,
        "option_label": option_label,
        "event_title": event_title,
        "category": category,
        "outcome": outcome,
    }


def build_reference_overview(session: Session, clock: Clock | None = None,
                             freshness_fn: Callable[[str], dict[str, Any]] | None = None,
                             *, buy_limit: int = 8, position_limit: int = 8) -> dict[str, Any]:
    """组装参考观察名单：每个钱包的擅长板块 + 最近买入 + 当前公开持仓快照。"""
    wallets_out: list[dict[str, Any]] = []
    for ref in REFERENCE_WALLETS:
        addr = ref["address"].lower()
        wallet = session.get(Wallet, addr)
        prof = session.get(WalletProfile, addr)
        buys = list(session.scalars(
            select(WalletTrade).where(
                WalletTrade.wallet_address == addr, WalletTrade.side == "BUY",
            ).order_by(WalletTrade.traded_at.desc()).limit(buy_limit)
        ).all())
        recent_buys = []
        for t in buys:
            bits = _market_bits(session, t.market_id, t.token_id, t.raw_json)
            text = " ".join(x for x in (bits["question"], bits["option_label"], bits["event_title"]) if x)
            recent_buys.append({
                "traded_at": t.traded_at, "side": t.side, "price": t.price, "size": t.size,
                "notional": t.notional, "token_id": t.token_id,
                "sector_match": _match_sector(ref, bits["category"], text), **bits,
            })
        positions = list(session.scalars(
            select(WalletPosition).where(
                WalletPosition.wallet_address == addr, WalletPosition.status == "OPEN",
            )
        ).all())
        pos_out = []
        for p in positions:
            try:
                qty = float(p.qty or 0)
            except Exception:  # noqa: BLE001
                qty = 0.0
            if qty <= 0:
                continue
            bits = _market_bits(session, p.market_id, p.token_id)
            text = " ".join(x for x in (bits["question"], bits["option_label"], bits["event_title"]) if x)
            cost = float(p.avg_cost or 0)
            pos_out.append({
                "qty": p.qty, "avg_cost": p.avg_cost, "status": p.status, "snapshot_at": p.snapshot_at,
                "cost_basis_usd": round(qty * cost, 2),
                "sector_match": _match_sector(ref, bits["category"], text), **bits,
            })
        # 擅长板块的持仓/买入排前面
        pos_out.sort(key=lambda x: (0 if x["sector_match"] else 1, -x["cost_basis_usd"]))
        pos_out = pos_out[:position_limit]
        synced_candidates = [x for x in (
            prof.computed_at if prof else None,
            max((b["traded_at"] for b in recent_buys), default=None),
            max((p["snapshot_at"] for p in pos_out), default=None),
        ) if x]
        wallets_out.append({
            **{k: ref[k] for k in ("name", "address", "sectors", "summary", "caution",
                                   "history_note", "profile_url")},
            "sample_status": prof.sample_status if prof else None,
            "is_candidate": bool(wallet.is_candidate) if wallet else False,
            "source": wallet.source if wallet else None,
            "last_synced_at": max(synced_candidates) if synced_candidates else None,
            "freshness": freshness_fn(addr) if freshness_fn else None,
            "recent_buys": recent_buys,
            "open_positions": pos_out,
        })
    return {
        "snapshot_date": SNAPSHOT_DATE,
        "source": SOURCE_LABEL,
        "note": "观察名单 UNVERIFIED，只作研究方向参考；不是候选池、不是跟单指令、不自动下单。",
        "wallets": wallets_out,
        "not_follow": NOT_TO_FOLLOW,
    }
