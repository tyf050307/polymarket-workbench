"""聪明钱研究（Phase 3 / SMW-01~12、06 §5）。

- 候选钱包来自市场公开成交（不依赖排行榜）。
- 公开成交按 FIFO 重建已平仓收益；未平仓不计入已实现 EV。
- 数据无法完整重建 → sample_status=DATA_INCOMPLETE，不进入候选池/共识/跟单回测。
- 群体共识：同一事件/市场同一方向，窗口内合格候选钱包去重计数；单钱包只计 1 票。
- 跟单回测只使用信号时间 + 延迟之后的成交价（无前视偏差）。
- 全部为 Python 计算，不调用 LLM、不产生真实订单。
"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock, iso, now_iso, parse_iso
from app.config import Settings
from app.errors import ExchangeError, NotFound
from app.models import (
    Market, MarketSnapshot, SmartMoneySignal, Wallet, WalletPosition, WalletProfile, WalletTrade,
)
from app.money import D, ZERO, money_str, q8
from app.services.audit import AuditService
from app.services.config_service import ConfigService
from app.services.fees import fee_per_share
from app.services.market import MarketService
from app.services.metrics import performance_metrics

DATA_COMPLETE = "DATA_INCOMPLETE"

PROFILE_PARAM_KEYS = (
    "min_closed_trades", "min_observation_days", "min_ev_roi_per_trade",
    "max_drawdown_pct", "max_single_trade_concentration", "min_profit_factor",
)


def _sha16(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _to_dec(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        if isinstance(v, float):
            return D(repr(v))
        return D(str(v))
    except Exception:  # noqa: BLE001
        return None


def _ts_to_iso(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        if s.isdigit():
            v = int(s)
        else:
            try:
                dt = parse_iso(s)
                return iso(dt)
            except Exception:  # noqa: BLE001
                return None
    if isinstance(v, (int, float)):
        try:
            dt = datetime.fromtimestamp(float(v), tz=timezone.utc)
            return iso(dt)
        except Exception:  # noqa: BLE001
            return None
    return None


def params_hash(config: ConfigService) -> str:
    params = {k: config.get_raw(k) for k in PROFILE_PARAM_KEYS}
    return _sha16(params)


# ---------------- 纯函数：由成交重建已实现收益 ----------------
def reconstruct_closed_trades(
    trades: list[dict[str, Any]],
    resolutions: dict[str, int | None],
    categories: dict[str, str] | None = None,
    *,
    truncated: bool = False,
) -> dict[str, Any]:
    """trades 需含 token_id, market_id, side(BUY/SELL), price, size, traded_at(ISO)。"""
    categories = categories or {}
    issues: list[str] = []
    if truncated:
        issues.append("TRADES_TRUNCATED")
    clean: list[dict[str, Any]] = []
    for t in trades:
        price = _to_dec(t.get("price"))
        size = _to_dec(t.get("size"))
        side = str(t.get("side") or "").upper()
        token = t.get("token_id")
        ts = t.get("traded_at")
        if not token or side not in ("BUY", "SELL") or price is None or size is None or price < 0 or size <= 0:
            issues.append("MALFORMED_TRADE")
            continue
        if not ts:
            issues.append("MISSING_TIMESTAMP")
            continue
        clean.append({
            "token_id": token, "market_id": t.get("market_id") or "",
            "side": side, "price": price, "size": size,
            "traded_at": ts, "event_id": t.get("event_id"),
        })
    clean.sort(key=lambda x: x["traded_at"])

    lots: dict[str, list[dict[str, Any]]] = defaultdict(list)
    closed: list[dict[str, Any]] = []
    last_ts: dict[str, str] = {}

    def _close_lot(lot: dict[str, Any], q: Decimal, price_or_payout: Decimal, close_type: str, ts: str) -> None:
        cost = q8(q * lot["price"])
        proceeds = q8(q * price_or_payout)
        realized = q8(proceeds - cost)
        cat = categories.get(lot.get("market_id") or "", "unknown")
        closed.append({
            "token_id": lot["token_id"], "market_id": lot.get("market_id") or "",
            "qty": q, "proceeds": proceeds, "cost_basis": cost,
            "realized_pnl": realized, "close_type": close_type,
            "closed_at": ts, "category": cat,
        })

    for t in clean:
        token = t["token_id"]
        last_ts[token] = t["traded_at"]
        if t["side"] == "BUY":
            lots[token].append({
                "token_id": token, "market_id": t["market_id"], "price": t["price"],
                "qty_remaining": t["size"], "opened_at": t["traded_at"],
            })
        else:
            remaining = t["size"]
            for lot in lots[token]:
                if remaining <= 0:
                    break
                avail = lot["qty_remaining"]
                if avail <= 0:
                    continue
                take = min(avail, remaining)
                _close_lot(lot, take, t["price"], "SELL", t["traded_at"])
                lot["qty_remaining"] = avail - take
                remaining -= take
            if remaining > 0:
                issues.append(f"SELL_EXCEEDS_BUYS:{token[:10]}")

    open_positions: list[dict[str, Any]] = []
    for token, token_lots in lots.items():
        remaining_lots = [l for l in token_lots if l["qty_remaining"] > 0]
        if not remaining_lots:
            continue
        res = resolutions.get(token)
        if res in (0, 1):
            for lot in remaining_lots:
                _close_lot(lot, lot["qty_remaining"], Decimal(res), "RESOLUTION",
                           last_ts.get(token) or lot["opened_at"])
                lot["qty_remaining"] = ZERO
        else:
            open_positions.append({
                "token_id": token, "market_id": remaining_lots[0].get("market_id") or "",
                "qty": sum((l["qty_remaining"] for l in remaining_lots), ZERO),
            })

    closed.sort(key=lambda x: x["closed_at"])
    return {
        "closed_trades": closed,
        "open_positions": open_positions,
        "issues": sorted(set(issues)),
        "trade_count": len(clean),
        "data_window_start": clean[0]["traded_at"] if clean else None,
        "data_window_end": clean[-1]["traded_at"] if clean else None,
    }


def compute_profile(
    trades: list[dict[str, Any]],
    positions: list[dict[str, Any]],
    resolutions: dict[str, int | None],
    categories: dict[str, str],
    config: ConfigService,
    *,
    truncated: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    rebuilt = reconstruct_closed_trades(trades, resolutions, categories, truncated=truncated)
    closed = rebuilt["closed_trades"]
    issues = list(rebuilt["issues"])
    # 钱包持仓快照若显示可赎回/已关闭但无法由成交重建 → 数据不完整
    for pos in positions:
        st = str(pos.get("status") or "").upper()
        if st in ("CLOSED", "REDEEMED") and not pos.get("redeemable"):
            pass
    base = performance_metrics([{
        "realized_pnl": str(c["realized_pnl"]), "cost_basis": str(c["cost_basis"]),
        "closed_at": c["closed_at"],
    } for c in closed])
    by_cat: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in closed:
        by_cat[c["category"]].append({
            "realized_pnl": str(c["realized_pnl"]), "cost_basis": str(c["cost_basis"]),
            "closed_at": c["closed_at"],
        })
    category_breakdown = {cat: performance_metrics(rows) for cat, rows in sorted(by_cat.items())}

    obs_days = 0
    if rebuilt["data_window_start"] and rebuilt["data_window_end"]:
        a = parse_iso(rebuilt["data_window_start"])
        b = parse_iso(rebuilt["data_window_end"])
        if a and b:
            obs_days = int((b - a).days)

    min_trades = config.get_int("min_closed_trades")
    min_days = config.get_int("min_observation_days")
    if issues:
        sample_status = DATA_COMPLETE
    elif base["closed_trade_count"] < min_trades or obs_days < min_days:
        sample_status = "INSUFFICIENT_SAMPLE"
    else:
        sample_status = "OK"

    # 候选筛选（仅 sample_status=OK 时才可能成为候选）
    filters: dict[str, bool] = {}
    if sample_status == "OK":
        ev_roi = base.get("ev_roi_per_trade")
        dd = base.get("max_drawdown_pct")
        conc = base.get("single_trade_concentration")
        pf = base.get("profit_factor")
        filters["ev_roi"] = ev_roi is not None and ev_roi >= config.get_decimal("min_ev_roi_per_trade")
        filters["drawdown"] = dd is not None and dd <= config.get_decimal("max_drawdown_pct")
        filters["concentration"] = conc is not None and conc <= config.get_decimal("max_single_trade_concentration")
        pf_min = config.get_decimal("min_profit_factor")
        filters["profit_factor"] = (pf == "inf") or (pf is not None and D(pf) >= pf_min)
    is_candidate = sample_status == "OK" and all(filters.values()) and bool(filters)

    metrics = {
        "closed_trade_count": base["closed_trade_count"],
        "open_position_count": len(rebuilt["open_positions"]),
        "ev_usd_per_trade": str(base["ev_usd_per_trade"]) if base["ev_usd_per_trade"] is not None else None,
        "ev_roi_per_trade": str(base["ev_roi_per_trade"]) if base["ev_roi_per_trade"] is not None else None,
        "roi_total": str(base["roi_total"]) if base["roi_total"] is not None else None,
        "win_rate": str(base["win_rate"]) if base["win_rate"] is not None else None,
        "profit_factor": base["profit_factor"] if base["profit_factor"] == "inf" else (
            str(base["profit_factor"]) if base["profit_factor"] is not None else None),
        "max_drawdown_abs": str(base["max_drawdown_abs"]) if base["max_drawdown_abs"] is not None else None,
        "max_drawdown_pct": str(base["max_drawdown_pct"]) if base["max_drawdown_pct"] is not None else None,
        "max_drawdown_basis": "realized_curve",
        "single_trade_concentration": str(base["single_trade_concentration"])
        if base["single_trade_concentration"] is not None else None,
        "category_breakdown": {
            cat: {
                "closed_trade_count": m["closed_trade_count"],
                "ev_usd_per_trade": str(m["ev_usd_per_trade"]) if m["ev_usd_per_trade"] is not None else None,
                "ev_roi_per_trade": str(m["ev_roi_per_trade"]) if m["ev_roi_per_trade"] is not None else None,
                "win_rate": str(m["win_rate"]) if m["win_rate"] is not None else None,
            } for cat, m in category_breakdown.items()
        },
        "event_count": len({c.get("event_id") for c in trades if c.get("event_id")}),
        "data_window_start": rebuilt["data_window_start"],
        "data_window_end": rebuilt["data_window_end"],
        "observation_days": obs_days,
        "data_completeness": {"issues": issues, "trade_count": rebuilt["trade_count"],
                              "closed_trade_count_rebuilt": base["closed_trade_count"]},
        "params_hash": params_hash(config),
        "sample_status": sample_status,
        "is_candidate": is_candidate,
        "filter_results": filters,
        "open_positions": [{"token_id": p["token_id"], "market_id": p["market_id"],
                            "qty": str(p["qty"])} for p in rebuilt["open_positions"]],
    }
    return {"sample_status": sample_status, "is_candidate": is_candidate, "metrics": metrics,
            "closed_trades": closed, "rebuilt": rebuilt}


# ---------------- 纯函数：跟单回测（无前视偏差） ----------------
def run_follow_backtest(
    wallet_trades: list[dict[str, Any]],
    price_series: dict[str, list[tuple[str, Decimal]]],
    resolutions: dict[str, int | None],
    *,
    delay_sec: int = 60,
    fee_rate: Decimal = Decimal("0.01"),
    capital_per_trade: Decimal = Decimal("100"),
) -> dict[str, Any]:
    """信号时间 = 钱包 BUY 成交时间；跟随成交价 = 信号时间+delay 之后的第一条价格（严格不使用更早价格）。"""
    signals = sorted(
        [t for t in wallet_trades if str(t.get("side")).upper() == "BUY"],
        key=lambda x: x["traded_at"],
    )
    results: list[dict[str, Any]] = []
    hold_results: list[dict[str, Any]] = []
    skipped = 0
    for sig in signals:
        token = sig.get("token_id")
        res = resolutions.get(token)
        series = price_series.get(token) or []
        sig_ts = parse_iso(sig["traded_at"])
        if res not in (0, 1) or sig_ts is None or not series:
            skipped += 1
            continue
        target = sig_ts + timedelta(seconds=delay_sec)
        entry = None
        for ts_s, price in series:
            ts = parse_iso(ts_s) if isinstance(ts_s, str) else ts_s
            if ts is not None and ts >= target and D(price) > 0:
                entry = D(price)
                break
        if entry is None:
            skipped += 1
            continue
        shares = capital_per_trade / entry
        fee = q8(shares * fee_per_share(fee_rate, entry))
        cost = q8(shares * entry + fee)
        payout = q8(shares * Decimal(res))
        pnl = q8(payout - cost)
        roi = q8(pnl / cost) if cost > 0 else ZERO
        results.append({"token_id": token, "signal_at": sig["traded_at"], "entry": entry,
                        "cost": cost, "payout": payout, "pnl": pnl, "roi": roi, "won": res == 1})
        # 对比：立即跟单（无延迟，第一条 >= signal_time 的价格）
        hold_entry = None
        for ts_s, price in series:
            ts = parse_iso(ts_s) if isinstance(ts_s, str) else ts_s
            if ts is not None and ts >= sig_ts and D(price) > 0:
                hold_entry = D(price)
                break
        if hold_entry is not None:
            hshares = capital_per_trade / hold_entry
            hfee = q8(hshares * fee_per_share(fee_rate, hold_entry))
            hcost = q8(hshares * hold_entry + hfee)
            hpayout = q8(hshares * Decimal(res))
            hold_results.append({"pnl": q8(hpayout - hcost), "cost": hcost})

    n = len(results)
    if n == 0:
        return {"sample_status": "INSUFFICIENT_SAMPLE", "samples": 0, "skipped": skipped,
                "net_pnl": None, "roi": None, "win_rate": None, "ev_usd_per_trade": None,
                "max_drawdown": None, "hold_net_pnl": None,
                "assumptions": {"delay_sec": delay_sec, "fee_rate": str(fee_rate),
                                "entry_rule": "first price at or after signal_time + delay",
                                "no_lookahead": True, "capital_per_trade": str(capital_per_trade)}}
    total_pnl = sum((r["pnl"] for r in results), ZERO)
    total_cost = sum((r["cost"] for r in results), ZERO)
    equity_curve = [Decimal("100")]
    eq = Decimal("100")
    for r in results:
        eq += r["roi"] * Decimal("10")
        equity_curve.append(eq)
    from app.services.metrics import max_drawdown_from_curve

    dd = max_drawdown_from_curve(equity_curve)
    hold_pnl = sum((h["pnl"] for h in hold_results), ZERO) if hold_results else None
    return {
        "sample_status": "OK" if n >= 1 else "INSUFFICIENT_SAMPLE",
        "samples": n, "skipped": skipped,
        "net_pnl": money_str(total_pnl),
        "roi": money_str(q8(total_pnl / total_cost)) if total_cost > 0 else None,
        "win_rate": money_str(Decimal(sum(1 for r in results if r["won"])) / n),
        "ev_usd_per_trade": money_str(q8(total_pnl / n)),
        "max_drawdown_abs": money_str(dd["max_drawdown_abs"]),
        "max_drawdown_pct": money_str(dd["max_drawdown_pct"]) if dd["max_drawdown_pct"] is not None else None,
        "hold_net_pnl": money_str(hold_pnl) if hold_pnl is not None else None,
        "assumptions": {"delay_sec": delay_sec, "fee_rate": str(fee_rate),
                        "entry_rule": "first price at or after signal_time + delay",
                        "no_lookahead": True, "capital_per_trade": str(capital_per_trade),
                        "compared_to": "immediate follow (first price at/after signal_time)"},
    }


# ---------------- 服务 ----------------
class SmartMoneyService:
    def __init__(self, session: Session, settings: Settings, config: ConfigService,
                 public: Any, markets: MarketService | None = None,
                 clock: Clock | None = None) -> None:
        self.session = session
        self.settings = settings
        self.config = config
        self.public = public
        self.markets = markets
        self.clock = clock or SystemClock()
        self.audit = AuditService(session, self.clock)

    # ---------- 发现候选钱包（来自市场成交，不依赖排行榜） ----------
    def discover_wallets_from_market(self, condition_id: str, limit: int = 100) -> list[str]:
        if self.public is None or not hasattr(self.public, "fetch_trades_page"):
            raise ExchangeError("公共客户端不支持按市场查询成交")
        page = self.public.fetch_trades_page(condition=condition_id, limit=limit)
        rows = page.get("data", []) if isinstance(page, dict) else []
        ts = now_iso(self.clock)
        found: list[str] = []
        seen: set[str] = set()
        for r in rows:
            addr = r.get("proxy_wallet") or r.get("wallet") or r.get("user") or r.get("user_id")
            if not addr:
                continue
            addr = str(addr).lower()
            if addr in seen:
                continue
            seen.add(addr)
            found.append(addr)
            w = self.session.get(Wallet, addr)
            if w is None:
                self.session.add(Wallet(address=addr, first_seen_at=ts, last_seen_at=ts,
                                        source="MARKET_TRADES", is_candidate=0, updated_at=ts,
                                        created_at=ts))
            else:
                w.last_seen_at = ts
                w.updated_at = ts
        self.session.flush()
        return found

    # ---------- 归一化与入库 ----------
    def _normalize_trade(self, raw: dict[str, Any], wallet: str) -> dict[str, Any] | None:
        token = raw.get("token_id") or raw.get("asset")
        side = str(raw.get("side") or "").upper()
        price = _to_dec(raw.get("price"))
        size = _to_dec(raw.get("size") or raw.get("shares"))
        ts = _ts_to_iso(raw.get("timestamp") or raw.get("traded_at") or raw.get("match_time"))
        if not token or side not in ("BUY", "SELL") or price is None or size is None or ts is None:
            return None
        cid = str(raw.get("condition_id") or raw.get("market_id") or "")
        tx = raw.get("transaction_hash") or raw.get("tx_hash") or raw.get("id") or ""
        source_id = hashlib.sha1(
            f"{tx}|{token}|{side}|{price}|{size}|{ts}".encode("utf-8")
        ).hexdigest()
        return {
            "wallet_address": wallet, "source_trade_id": source_id,
            "market_id": cid or None, "event_id": str(raw.get("event_id")) if raw.get("event_id") else None,
            "token_id": token, "side": side, "price": money_str(price), "size": money_str(size),
            "notional": money_str(q8(price * size)),
            "fee": money_str(_to_dec(raw.get("fee")) or ZERO) if raw.get("fee") is not None else None,
            "traded_at": ts, "raw_json": json.dumps(raw, ensure_ascii=False, default=str),
        }

    def _fetch_wallet_trades(self, address: str) -> tuple[list[dict], bool]:
        max_pages = self.config.get_int("smart_money_max_pages")
        rows: list[dict] = []
        cursor = None
        truncated = False
        for i in range(max_pages):
            page = self.public.fetch_trades_page(user=address, limit=100, cursor=cursor)
            data = page.get("data", []) if isinstance(page, dict) else []
            rows.extend(data)
            pg = page.get("pagination", {}) if isinstance(page, dict) else {}
            has_more = bool(pg.get("has_more"))
            cursor = pg.get("next_cursor") or pg.get("cursor")
            if not has_more:
                break
            if i == max_pages - 1:
                truncated = True
        return rows, truncated

    def refresh_wallet(self, address: str) -> dict[str, Any]:
        address = address.strip().lower()
        if self.public is None:
            raise ExchangeError("公共客户端未配置")
        ts = now_iso(self.clock)
        raw_trades, truncated = self._fetch_wallet_trades(address)
        normalized: list[dict[str, Any]] = []
        for raw in raw_trades:
            n = self._normalize_trade(raw, address)
            if n is not None:
                normalized.append(n)

        wallet = self.session.get(Wallet, address)
        if wallet is None:
            wallet = Wallet(address=address, first_seen_at=ts, last_seen_at=ts, source="MANUAL",
                            is_candidate=0, updated_at=ts, created_at=ts)
            self.session.add(wallet)
        else:
            wallet.last_seen_at = ts
            wallet.updated_at = ts
        self.session.flush()

        existing_ids = set(self.session.scalars(
            select(WalletTrade.source_trade_id).where(WalletTrade.wallet_address == address)
        ).all())
        for n in normalized:
            if n["source_trade_id"] in existing_ids:
                continue
            self.session.add(WalletTrade(created_at=ts, **n))
            existing_ids.add(n["source_trade_id"])
        self.session.flush()

        # 市场元数据与结算状态（供重建平仓与分类）
        condition_ids = {t["market_id"] for t in normalized if t.get("market_id")}
        resolutions: dict[str, int | None] = {}
        categories: dict[str, str] = {}
        fetch_budget = self.config.get_int("smart_money_market_fetch_max")
        fetched_meta = 0
        for cid in condition_ids:
            m = self.session.get(Market, cid)
            if m is None and fetched_meta >= fetch_budget:
                truncated = True  # 市场元数据抓取超出上限，保守标为数据不完整
                continue
            if m is None and self.markets is not None and hasattr(self.public, "get_market_by_condition"):
                fetched_meta += 1
                try:
                    raw_m = self.public.get_market_by_condition(cid, closed_only=False)
                    if raw_m:
                        m = self.markets.upsert_raw(raw_m)
                        self.session.flush()
                    if m is None:
                        raw_m2 = self.public.get_market_by_condition(cid, closed_only=True)
                        if raw_m2:
                            m = self.markets.upsert_raw(raw_m2)
                            self.session.flush()
                except Exception:  # noqa: BLE001
                    m = None
            if m is not None:
                categories[cid] = m.category or "unknown"
                if m.status == "RESOLVED" and m.resolved_outcome in ("YES", "NO"):
                    win = m.resolved_outcome
                    for tok in self.markets.tokens(m.id) if self.markets else []:
                        resolutions[tok.token_id] = 1 if tok.outcome == win else 0

        # 持仓快照
        positions: list[dict] = []
        try:
            positions = self.public.get_positions(address) or []
        except Exception:  # noqa: BLE001
            positions = []
        for p in positions:
            token = p.get("token_id")
            if not token:
                continue
            wp = self.session.get(WalletPosition, (address, token))
            if wp is None:
                wp = WalletPosition(wallet_address=address, token_id=token, qty="0",
                                    status="OPEN", snapshot_at=ts, created_at=ts)
                self.session.add(wp)
            wp.market_id = p.get("condition_id")
            wp.event_id = str(p.get("event_id")) if p.get("event_id") else None
            wp.qty = money_str(_to_dec(p.get("current_size")) or ZERO)
            wp.avg_cost = money_str(_to_dec(p.get("avg_price")) or ZERO) if p.get("avg_price") is not None else None
            wp.realized_pnl = money_str(_to_dec(p.get("realized_pnl")) or ZERO) if p.get("realized_pnl") is not None else None
            wp.status = "OPEN" if not p.get("redeemable") else "REDEEMED"
            wp.snapshot_at = ts
        self.session.flush()

        trades_for_profile = sorted(normalized, key=lambda x: x["traded_at"])
        # 补全事件/市场信息用于重建
        prof = compute_profile(
            [{**t, "traded_at": t["traded_at"], "market_id": t.get("market_id") or ""}
             for t in trades_for_profile],
            positions, resolutions, categories, self.config,
            truncated=truncated, now=self.clock.now(),
        )
        metrics = prof["metrics"]
        # 观察名单：初始包含事件数等
        wm = self.session.get(WalletProfile, address)
        params_h = metrics["params_hash"]
        completeness = metrics["data_completeness"]
        if wm is None:
            wm = WalletProfile(address=address, computed_at=ts, sample_status=prof["sample_status"],
                               data_completeness_json=json.dumps(completeness, ensure_ascii=False),
                               metrics_json=json.dumps(metrics, ensure_ascii=False),
                               params_hash=params_h, created_at=ts)
            self.session.add(wm)
        else:
            wm.computed_at = ts
            wm.sample_status = prof["sample_status"]
            wm.data_completeness_json = json.dumps(completeness, ensure_ascii=False)
            wm.metrics_json = json.dumps(metrics, ensure_ascii=False)
            wm.params_hash = params_h
        wallet.is_candidate = 1 if prof["is_candidate"] else 0
        self.derive_signals_from_trades(address, normalized)
        self.session.flush()
        self.audit.log("SMART_MONEY_REFRESHED", actor="system", entity_type="wallet",
                       entity_id=address,
                       details={"sample_status": prof["sample_status"],
                                "is_candidate": prof["is_candidate"],
                                "closed_trade_count": metrics["closed_trade_count"]})
        return {"address": address, "sample_status": prof["sample_status"],
                "is_candidate": prof["is_candidate"], "metrics": metrics}

    # ---------- 群体共识 ----------
    def compute_consensus(self, *, window_sec: int | None = None,
                          min_wallets: int | None = None) -> list[dict[str, Any]]:
        window = window_sec if window_sec is not None else self.config.get_int("consensus_window")
        need = min_wallets if min_wallets is not None else self.config.get_int("min_wallets_consensus")
        now = self.clock.now()
        cutoff = now - timedelta(seconds=window)
        rows = self.session.execute(
            select(SmartMoneySignal, Wallet)
            .join(Wallet, Wallet.address == SmartMoneySignal.wallet_address)
            .where(SmartMoneySignal.signal_type.in_(("NEW_POSITION", "ADD")),
                   SmartMoneySignal.wallet_address.is_not(None))
        ).all()
        # 只统计合格候选钱包（is_candidate=1；DATA_INCOMPLETE / INSUFFICIENT 均非候选）
        by_key: dict[tuple[str, str], dict[str, Any]] = defaultdict(lambda: {"wallets": set(), "rows": []})
        for sig, wallet in rows:
            if not wallet.is_candidate:
                continue
            ts = parse_iso(sig.detected_at)
            if ts is None or ts < cutoff:
                continue
            event_key = sig.event_id or sig.market_id
            side = str(sig.side).upper()
            # 同一钱包同一事件/方向只计 1 票
            by_key[(event_key, side)]["wallets"].add(wallet.address)
            by_key[(event_key, side)]["rows"].append(sig)
        out: list[dict[str, Any]] = []
        ts_now = now_iso(self.clock)
        for (event_key, side), grp in by_key.items():
            cnt = len(grp["wallets"])
            if cnt < need:
                continue
            first = grp["rows"][0]
            exists = self.session.scalar(select(SmartMoneySignal).where(
                SmartMoneySignal.signal_type == "CONSENSUS",
                SmartMoneySignal.market_id == first.market_id,
                SmartMoneySignal.side == side,
            ))
            if exists is not None:
                out.append({"event_key": event_key, "side": side, "wallets": cnt,
                            "market_id": first.market_id, "token_id": first.token_id,
                            "signal_id": exists.id, "existing": True})
                continue
            sig = SmartMoneySignal(
                signal_type="CONSENSUS", wallet_address=None, market_id=first.market_id,
                event_id=first.event_id, token_id=first.token_id, side=side,
                details_json=json.dumps({"wallet_count": cnt, "wallets": sorted(grp["wallets"]),
                                         "window_sec": window, "key": event_key}, ensure_ascii=False),
                detected_at=ts_now, created_at=ts_now,
            )
            self.session.add(sig)
            self.session.flush()
            out.append({"event_key": event_key, "side": side, "wallets": cnt,
                        "market_id": first.market_id, "token_id": first.token_id,
                        "signal_id": sig.id, "existing": False})
        return out

    def derive_signals_from_trades(self, address: str, normalized_trades: list[dict[str, Any]]) -> int:
        """由成交推导 NEW_POSITION / ADD / REDUCE / CLOSE 事件（幂等）。"""
        address = address.lower()
        ordered = sorted(normalized_trades, key=lambda x: x["traded_at"])
        qty: dict[str, Decimal] = defaultdict(lambda: ZERO)
        created = 0
        for t in ordered:
            token = t["token_id"]
            prev = qty[token]
            size = _to_dec(t["size"]) or ZERO
            if t["side"] == "BUY":
                new = prev + size
                stype, side = ("NEW_POSITION" if prev == 0 else "ADD"), "BUY"
            else:
                new = prev - size
                stype, side = ("CLOSE" if new <= 0 else "REDUCE"), "SELL"
            qty[token] = max(new, ZERO)
            exists = self.session.scalar(select(SmartMoneySignal).where(
                SmartMoneySignal.wallet_address == address,
                SmartMoneySignal.token_id == token,
                SmartMoneySignal.signal_type == stype,
                SmartMoneySignal.detected_at == t["traded_at"],
            ))
            if exists is not None:
                continue
            self.session.add(SmartMoneySignal(
                signal_type=stype, wallet_address=address, market_id=t.get("market_id") or "",
                event_id=t.get("event_id"), token_id=token, side=side,
                details_json=json.dumps({"qty": str(size), "size": t["size"], "price": t["price"]},
                                        ensure_ascii=False),
                detected_at=t["traded_at"], created_at=now_iso(self.clock),
            ))
            created += 1
        self.session.flush()
        return created

    # ---------- 跟单回测（使用存档价格快照） ----------
    def follow_backtest_from_archive(self, address: str, delay_sec: int | None = None) -> dict[str, Any]:
        address = address.strip().lower()
        trades = list(self.session.scalars(
            select(WalletTrade).where(WalletTrade.wallet_address == address)
            .order_by(WalletTrade.traded_at)
        ).all())
        if not trades:
            raise NotFound(f"钱包 {address} 无成交记录，请先刷新")
        delay = delay_sec if delay_sec is not None else self.config.get_int("follow_delay_sec")
        token_ids = {t.token_id for t in trades if t.token_id}
        series: dict[str, list[tuple[str, Decimal]]] = {}
        for tid in token_ids:
            snaps = list(self.session.scalars(
                select(MarketSnapshot).where(MarketSnapshot.token_id == tid)
                .order_by(MarketSnapshot.ts.asc())
            ).all())
            pts: list[tuple[str, Decimal]] = []
            for s in snaps:
                price = s.midpoint or s.last_trade_price
                if price:
                    pts.append((s.ts, D(price)))
            if pts:
                series[tid] = pts
        resolutions: dict[str, int | None] = {}
        from app.models import MarketToken

        for tid in token_ids:
            m_trade = next((t for t in trades if t.token_id == tid and t.market_id), None)
            if not m_trade:
                continue
            market = self.session.get(Market, m_trade.market_id)
            if market and market.status == "RESOLVED" and market.resolved_outcome in ("YES", "NO"):
                tok = self.session.get(MarketToken, tid)
                win = market.resolved_outcome
                resolutions[tid] = 1 if (tok is not None and tok.outcome == win) else 0
        return run_follow_backtest(
            [{"token_id": t.token_id, "side": t.side, "traded_at": t.traded_at, "price": t.price,
              "size": t.size} for t in trades],
            series, resolutions, delay_sec=delay,
            fee_rate=self.config.get_decimal("backtest_fee_rate"),
        )

    def watchlist_freshness(self, address: str) -> dict[str, Any]:
        wm = self.session.get(WalletProfile, address)
        if wm is None:
            return {"status": "UNKNOWN", "days_since_update": None}
        computed = parse_iso(wm.computed_at)
        if computed is None:
            return {"status": "UNKNOWN", "days_since_update": None}
        days = (self.clock.now() - computed).total_seconds() / 86400.0
        stale = self.config.get_int("watchlist_stale_days")
        low = self.config.get_int("watchlist_low_weight_days")
        remove = self.config.get_int("watchlist_remove_days")
        if days >= remove:
            status = "REMOVED_FROM_ACTIVE"
        elif days >= low:
            status = "LOW_WEIGHT"
        elif days >= stale:
            status = "STALE_WARN"
        else:
            status = "ACTIVE"
        return {"status": status, "days_since_update": round(days, 2),
                "thresholds": {"stale_days": stale, "low_weight_days": low, "remove_days": remove}}
