"""真实账户只读钱包快照（与 Polymarket 网页一致的余额/持仓展示）。

数据来源：
- 现金 pUSD：CLOB `get_balance_allowance(COLLATERAL)`（sig_type=3）
- 持仓与市值：Data API v2 `/v2/positions`、`/v2/value`
只读；不下单；带短 TTL 缓存；外部失败不抛给页面，返回可读的 error 字段。
"""
from __future__ import annotations

import logging
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock, iso, now_iso
from app.config import Settings
from app.models import Market
from app.money import D, ZERO, money_str, q8, to_dec_str

logger = logging.getLogger(__name__)

def _dec(v: Any) -> Decimal | None:
    if v is None:
        return None
    try:
        return D(to_dec_str(v) if isinstance(v, float) else str(v))
    except (InvalidOperation, ValueError, TypeError):
        return None

class LiveWalletService:
    def __init__(self, session: Session, settings: Settings, public: Any,
                 clob_factory: Callable[[Settings], Any] | None, clock: Clock | None = None,
                 cache: dict | None = None, cache_ttl_sec: int = 15) -> None:
        self.session = session
        self.settings = settings
        self.public = public
        self.clob_factory = clob_factory
        self.clock = clock or SystemClock()
        self.cache = cache if cache is not None else {}
        self.cache_ttl_sec = cache_ttl_sec

    def _title_zh_map(self, condition_ids: list[str]) -> dict[str, str]:
        if not condition_ids:
            return {}
        rows = self.session.query(Market.id, Market.question_zh).filter(Market.id.in_(condition_ids)).all()
        return {mid: zh for mid, zh in rows if zh}

    def _ensure_market_titles(self, condition_ids: list[str]) -> None:
        """真实持仓对应的市场若本地没有（或没中文名），补抓 Gamma 元数据并批量翻译。"""
        if not condition_ids or self.public is None:
            return
        missing = [cid for cid in set(condition_ids) if self.session.get(Market, cid) is None]
        if missing and hasattr(self.public, "get_market_by_condition"):
            try:
                from app.services.market import MarketService

                ms = MarketService(self.session, self.public, self.clock)
                for cid in missing:
                    try:
                        raw = self.public.get_market_by_condition(cid)
                        if raw:
                            ms.upsert_raw(raw)
                    except Exception:  # noqa: BLE001
                        continue
                self.session.flush()
            except Exception:  # noqa: BLE001
                pass
        try:
            untranslated = self.session.query(Market).filter(
                Market.id.in_(condition_ids), Market.question_zh.is_(None),
                Market.question.is_not(None),
            ).count()
            if untranslated and self.settings.deepseek_api_key:
                from app.services.config_service import ConfigService
                from app.services.translation import TranslationService

                cfg = ConfigService(self.session, self.clock)
                cfg.ensure_defaults()
                TranslationService(self.session, self.settings, self.clock, config=cfg).translate_pending(
                    limit=min(untranslated, 20), batch_size=20
                )
                self.session.flush()
        except Exception:  # noqa: BLE001
            pass

    def snapshot(self, *, force: bool = False) -> dict[str, Any]:
        funder = (self.settings.poly_funder_address or "").strip()
        if not funder:
            return {
                "available": False, "reason": "未配置 POLY_FUNDER_ADDRESS",
                "address": None, "positions": [],
            }
        cached = self.cache.get("live_wallet")
        now_mono = time.monotonic()
        if (not force) and cached and (now_mono - cached["_mono"]) < self.cache_ttl_sec:
            return {k: v for k, v in cached.items() if k != "_mono"}

        errors: list[str] = []
        positions_out: list[dict[str, Any]] = []
        positions_value = ZERO
        data_api_value: Decimal | None = None
        cash: Decimal | None = None

        # 1) Data API 持仓
        if self.public is not None:
            try:
                raw_positions = self.public.get_positions(funder)
                cids = [str(p.get("condition_id")) for p in raw_positions if p.get("condition_id")]
                self._ensure_market_titles(cids)
                zh_map = self._title_zh_map(cids)
                for p in raw_positions:
                    qty = _dec(p.get("current_size")) or ZERO
                    if qty <= 0:
                        continue
                    cur_val = _dec(p.get("current_value")) or ZERO
                    positions_value += cur_val
                    cid = str(p.get("condition_id") or "")
                    positions_out.append({
                        "token_id": p.get("token_id"),
                        "market_id": cid,
                        "title": p.get("title") or p.get("event_title") or p.get("slug") or cid,
                        "title_zh": zh_map.get(cid),
                        "outcome": p.get("outcome"),
                        "size": money_str(qty),
                        "avg_price": money_str(_dec(p.get("avg_price")) or ZERO),
                        "current_price": money_str(_dec(p.get("current_price")) or ZERO),
                        "current_value": money_str(cur_val),
                        "unrealized_pnl": money_str(_dec(p.get("unrealized_pnl")) or ZERO),
                        "percent_pnl": money_str(_dec(p.get("percent_pnl")) or ZERO),
                        "redeemable": bool(p.get("redeemable")),
                        "end_date": p.get("end_date"),
                        "status": p.get("status"),
                    })
                positions_out.sort(key=lambda x: Decimal(x["current_value"]), reverse=True)
            except Exception:  # noqa: BLE001
                logger.exception("live wallet positions query failed")
                errors.append("持仓查询失败（详情见服务端日志）")
            try:
                val = self.public.get_value(funder)
                if isinstance(val, dict) and val.get("value") is not None:
                    data_api_value = _dec(val.get("value"))
            except Exception:  # noqa: BLE001
                logger.exception("live wallet value query failed")
                errors.append("市值查询失败（详情见服务端日志）")
        else:
            errors.append("公共数据客户端未配置")

        # 2) CLOB pUSD 现金
        if self.clob_factory is not None:
            try:
                adapter = self.clob_factory(self.settings)
                ba = adapter.get_balance_allowance_collateral()
                raw = int(str(ba.get("balance", "0")))
                cash = (Decimal(raw) / Decimal("1000000")).quantize(Decimal("0.000001"))
            except Exception:  # noqa: BLE001
                logger.exception("live wallet pUSD balance query failed")
                errors.append("pUSD 余额查询失败（详情见服务端日志）")
        else:
            errors.append("CLOB 适配器未配置（无法读取 pUSD 现金）")

        positions_value = q8(positions_value)
        # 若本次外部查询全部/部分失败且已有上次成功快照，返回旧快照并标注 stale，避免页面变成 0
        if errors and cached and cached.get("available") and cached.get("positions"):
            fallback = {k: v for k, v in cached.items() if k != "_mono"}
            fallback["stale"] = True
            fallback["errors"] = list(errors) + ["（显示的是上次成功同步的数据）"]
            return fallback
        total_equity = q8(cash + positions_value) if cash is not None else None
        result: dict[str, Any] = {
            "available": True,
            "address": funder,
            "signature_type": self.settings.poly_signature_type,
            "cash_balance": money_str(cash) if cash is not None else None,
            "positions_value": money_str(positions_value),
            "data_api_value": money_str(data_api_value) if data_api_value is not None else None,
            "total_equity": money_str(total_equity) if total_equity is not None else None,
            "positions_count": len(positions_out),
            "positions": positions_out,
            "synced_at": now_iso(self.clock),
            "errors": errors,
            "source": "Polymarket CLOB (pUSD) + Data API v2 (positions/value)",
        }
        self.cache["live_wallet"] = {**result, "_mono": now_mono}
        return result
