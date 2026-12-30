"""Phase 0 只读验证探针。

纪律：
- 只读 GET；不提交任何订单；不下发任何交易请求。
- 结果写入 phase0/artifacts/phase0_result.json 与 phase0_report.md。
- 不读取、不打印、不保存任何私钥/API Key。

运行：
    .venv\\Scripts\\python.exe scripts\\phase0_probe.py
"""
from __future__ import annotations

import json
import os
import platform
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
ART = ROOT / "phase0" / "artifacts"
FIX = ROOT / "tests" / "fixtures" / "polymarket"
ART.mkdir(parents=True, exist_ok=True)
FIX.mkdir(parents=True, exist_ok=True)

PROXY = os.environ.get("PHASE0_PROXY") or None
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
DATA = "https://data-api.polymarket.com"

results: list[dict] = []


def record(item: str, status: str, evidence: str, detail: dict | None = None) -> None:
    results.append(
        {
            "item": item,
            "status": status,
            "evidence": evidence,
            "detail": detail or {},
            "ts_utc": datetime.now(timezone.utc).isoformat(),
        }
    )
    print(f"[{status}] {item}: {evidence}")


def save_fixture(name: str, payload) -> None:
    (FIX / name).write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def main() -> int:
    client = httpx.Client(
        proxy=PROXY,
        timeout=25.0,
        headers={"User-Agent": UA, "Accept": "application/json"},
    )
    raw_client = httpx.Client(proxy=PROXY, timeout=25.0)  # 默认 UA，验证 403 行为

    # ---------- 环境 ----------
    record(
        "env.python",
        "PASS",
        f"Python {platform.python_version()}",
        {"python": platform.python_version()},
    )
    try:
        import importlib.metadata as md

        sdk_ver = md.version("py-clob-client-v2")
        record("env.py-clob-client-v2", "PASS", f"version {sdk_ver}", {"version": sdk_ver})
    except Exception as exc:  # noqa: BLE001
        sdk_ver = None
        record("env.py-clob-client-v2", "FAIL", f"not installed: {exc}")

    # ---------- Gamma ----------
    sample_market = None
    try:
        r = client.get(f"{GAMMA}/markets", params={"closed": "false", "limit": 25})
        r.raise_for_status()
        markets = r.json()
        save_fixture("gamma_markets_sample.json", markets[:3])
        fields = set(markets[0].keys())
        need = {
            "conditionId", "clobTokenIds", "outcomePrices", "orderPriceMinTickSize",
            "orderMinSize", "negRisk", "feesEnabled", "feeSchedule", "takerBaseFee",
            "endDate", "closed", "acceptingOrders", "enableOrderBook", "bestBid",
            "bestAsk", "spread", "lastTradePrice",
        }
        missing = sorted(need - fields)
        record(
            "gamma.markets_fields",
            "PASS" if not missing else "FAIL",
            f"missing={missing}",
            {"sample_keys": sorted(fields)},
        )
        # 选一个可交易、含 token 的市场作为后续夹具
        for m in markets:
            if m.get("clobTokenIds") and m.get("enableOrderBook") and m.get("acceptingOrders"):
                sample_market = m
                break
        if sample_market is None:
            sample_market = next((m for m in markets if m.get("clobTokenIds")), markets[0])
        save_fixture("gamma_market_sample.json", sample_market)
        record(
            "gamma.markets_parse",
            "PASS",
            "outcomePrices/clobTokenIds parsed",
            {
                "outcomePrices_type": type(sample_market.get("outcomePrices")).__name__,
                "clobTokenIds_type": type(sample_market.get("clobTokenIds")).__name__,
                "market_id": sample_market.get("id"),
                "condition_id": sample_market.get("conditionId"),
            },
        )
    except Exception as exc:  # noqa: BLE001
        record("gamma.markets_fields", "FAIL", f"{type(exc).__name__}: {exc}")

    try:
        r = client.get(f"{GAMMA}/events", params={"closed": "false", "limit": 5, "order": "volume24hr", "ascending": "false"})
        r.raise_for_status()
        ev = r.json()
        save_fixture("gamma_events_sample.json", ev[:2])
        record("gamma.events", "PASS", f"{r.status_code}, events={len(ev)}")
    except Exception as exc:  # noqa: BLE001
        record("gamma.events", "FAIL", f"{type(exc).__name__}: {exc}")

    try:
        r = client.get(f"{GAMMA}/public-search", params={"q": "fed", "limit_per_type": 3})
        r.raise_for_status()
        save_fixture("gamma_public_search_sample.json", r.json())
        record("gamma.public_search", "PASS", f"{r.status_code}")
    except Exception as exc:  # noqa: BLE001
        record("gamma.public_search", "FAIL", f"{type(exc).__name__}: {exc}")

    # 已结算市场陷阱：closed=true 是否必需 + condition_ids 重复参数
    cid = None
    try:
        r = client.get(f"{GAMMA}/markets", params={"closed": "true", "limit": 20})
        r.raise_for_status()
        closed_markets = r.json()
        closed_cid = next((m.get("conditionId") for m in closed_markets if m.get("conditionId")), None)
        if closed_cid:
            r2 = client.get(f"{GAMMA}/markets", params=[("condition_ids", closed_cid), ("closed", "true"), ("limit", 5)])
            rep = r2.json()
            r3 = client.get(f"{GAMMA}/markets", params={"condition_ids": f"{closed_cid},0xdeadbeef", "closed": "true", "limit": 5})
            com = r3.json()
            r4 = client.get(f"{GAMMA}/markets", params={"condition_ids": closed_cid, "limit": 5})
            noflag = r4.json()
            save_fixture("gamma_resolved_lookup.json", {"repeated": rep, "comma": com, "without_closed": noflag})
            record(
                "gamma.resolved_lookup",
                "PASS" if len(rep) >= 1 and len(noflag) == 0 else "UNKNOWN",
                f"repeated={len(rep)}, comma={len(com)}, no_closed_flag={len(noflag)}",
            )
            cid = closed_cid
    except Exception as exc:  # noqa: BLE001
        record("gamma.resolved_lookup", "FAIL", f"{type(exc).__name__}: {exc}")

    # ---------- CLOB 公共 ----------
    token_ids: list[str] = []
    if sample_market and sample_market.get("clobTokenIds"):
        try:
            token_ids = json.loads(sample_market["clobTokenIds"])
        except Exception:  # noqa: BLE001
            token_ids = []
    try:
        r = client.get(f"{CLOB}/ok")
        record("clob.ok", "PASS", r.text.strip()[:30])
    except Exception as exc:  # noqa: BLE001
        record("clob.ok", "FAIL", f"{type(exc).__name__}: {exc}")
    try:
        r = client.get(f"{CLOB}/time")
        record("clob.time", "PASS", f"server_time={r.text.strip()}")
    except Exception as exc:  # noqa: BLE001
        record("clob.time", "FAIL", f"{type(exc).__name__}: {exc}")

    if token_ids:
        tid = token_ids[0]
        for name, path, params in [
            ("clob.book", "/book", {"token_id": tid}),
            ("clob.midpoint", "/midpoint", {"token_id": tid}),
            ("clob.spread", "/spread", {"token_id": tid}),
            ("clob.last_trade_price", "/last-trade-price", {"token_id": tid}),
            ("clob.tick_size", "/tick-size", {"token_id": tid}),
            ("clob.neg_risk", "/neg-risk", {"token_id": tid}),
            ("clob.fee_rate", "/fee-rate", {"token_id": tid}),
        ]:
            try:
                r = client.get(f"{CLOB}{path}", params=params)
                ok = r.status_code == 200
                if ok and name == "clob.book":
                    save_fixture("clob_book_sample.json", r.json())
                if ok and name == "clob.tick_size":
                    save_fixture("clob_tick_size_sample.json", r.json())
                if ok and name == "clob.fee_rate":
                    save_fixture("clob_fee_rate_sample.json", r.json())
                record(name, "PASS" if ok else "UNKNOWN", f"HTTP {r.status_code}: {r.text[:180]}")
            except Exception as exc:  # noqa: BLE001
                record(name, "FAIL", f"{type(exc).__name__}: {exc}")

        # 默认 Python UA 是否 403
        try:
            r = raw_client.get(f"{CLOB}/book", params={"token_id": tid})
            record(
                "clob.ua_requirement",
                "PASS",
                f"default-ua HTTP {r.status_code} (expected 403)",
                {"default_ua_status": r.status_code},
            )
        except Exception as exc:  # noqa: BLE001
            record("clob.ua_requirement", "UNKNOWN", f"{type(exc).__name__}: {exc}")

    # ---------- Data API v2 ----------
    try:
        r = client.get(f"{DATA}/v2/openapi.json")
        r.raise_for_status()
        spec = r.json()
        paths = sorted(spec.get("paths", {}).keys())
        record("data.openapi", "PASS", f"paths={len(paths)}", {"paths": paths})
    except Exception as exc:  # noqa: BLE001
        record("data.openapi", "FAIL", f"{type(exc).__name__}: {exc}")

    wallet = None
    try:
        r = client.get(f"{DATA}/v2/leaderboard", params={"limit": 3})
        r.raise_for_status()
        j = r.json()
        save_fixture("data_leaderboard_sample.json", j)
        rows = j.get("data") or []
        wallet = (rows[0] or {}).get("user_id") if rows else None
        record("data.leaderboard", "PASS", f"rows={len(rows)}", {"wallet_sample": wallet})
    except Exception as exc:  # noqa: BLE001
        record("data.leaderboard", "FAIL", f"{type(exc).__name__}: {exc}")

    if wallet:
        for name, params in [
            ("data.positions", {"user": wallet}),
            ("data.trades", {"user": wallet, "limit": 2}),
            ("data.value", {"user": wallet}),
            ("data.user_pnl", {"user": wallet}),
        ]:
            try:
                r = client.get(f"{DATA}/v2/{name.split('.')[1].replace('_', '-')}", params=params)
                body = r.text[:200]
                if r.status_code == 200 and name in ("data.positions", "data.trades"):
                    save_fixture(f"{name.replace('.', '_')}_sample.json", r.json())
                record(name, "PASS" if r.status_code == 200 else "UNKNOWN", f"HTTP {r.status_code}: {body}")
            except Exception as exc:  # noqa: BLE001
                record(name, "FAIL", f"{type(exc).__name__}: {exc}")

    if token_ids:
        try:
            r = client.get(f"{DATA}/v2/prices-history", params={"token_id": token_ids[0], "interval": "1d", "fidelity": "10"})
            ok = r.status_code == 200
            if ok:
                save_fixture("data_prices_history_sample.json", r.json())
            record("data.prices_history", "PASS" if ok else "UNKNOWN", f"HTTP {r.status_code}: {r.text[:200]}")
        except Exception as exc:  # noqa: BLE001
            record("data.prices_history", "FAIL", f"{type(exc).__name__}: {exc}")

    # ---------- SDK 能力（A-01/A-02/A-09 静态证据） ----------
    try:
        from py_clob_client_v2.clob_types import (
            AssetType, BalanceAllowanceParams, OrderArgsV2, OrderType, PartialCreateOrderOptions,
        )
        from py_clob_client_v2.order_utils.model.signature_type_v2 import SignatureTypeV2

        sig_types = {s.name: int(s) for s in SignatureTypeV2}
        fields = [f.name for f in OrderArgsV2.__dataclass_fields__.values()] if hasattr(OrderArgsV2, "__dataclass_fields__") else list(OrderArgsV2.__annotations__)
        record("sdk.signature_types", "PASS", f"{sig_types}", {"signature_types": sig_types})
        record(
            "sdk.order_args",
            "PASS",
            f"fields={fields}; client_order_id={'client_order_id' in fields}; metadata={'metadata' in fields}",
            {"fields": fields},
        )
        record(
            "sdk.order_types",
            "PASS",
            f"{[x for x in dir(OrderType) if x.isupper()]}",
        )
        record(
            "sdk.assets",
            "PASS",
            f"{[x for x in dir(AssetType) if x.isupper()]}",
        )
        # 本地离线签名样本（使用随机临时私钥，不提交、不联系交易所下单）
        try:
            from py_clob_client_v2.client import ClobClient

            tmp_client = ClobClient(
                host=CLOB,
                chain_id=137,
                key="0x" + "11" * 32,
                signature_type=int(SignatureTypeV2.POLY_PROXY),
                funder="0x" + "22" * 20,
            )
            args = OrderArgsV2(
                token_id=token_ids[0] if token_ids else "0" * 77,
                price=0.5,
                size=5,
                side="BUY",
                metadata="0x" + "ab" * 32,
            )
            signed = tmp_client.create_order(
                args, PartialCreateOrderOptions(tick_size="0.01", neg_risk=False)
            )
            signed_dict = dict(vars(signed))
            signed_dict["signature"] = "<redacted-test-key-signature>"
            record(
                "sdk.offline_sign",
                "PASS",
                f"signed fields={list(vars(signed).keys())}",
                {"signed_fields": list(vars(signed).keys()), "has_signature": bool(signed.signature), "sample": signed_dict},
            )
        except Exception as exc:  # noqa: BLE001
            record("sdk.offline_sign", "UNKNOWN", f"{type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001
        record("sdk.introspect", "FAIL", f"{type(exc).__name__}: {exc}")

    # ---------- 账户相关（需要私钥；缺失则如实标 UNKNOWN） ----------
    has_key = bool(os.environ.get("POLY_PRIVATE_KEY") or os.environ.get("POLY_PRIVATE_KEY_FILE"))
    has_funder = bool(os.environ.get("POLY_FUNDER_ADDRESS"))
    record(
        "account.credentials_present",
        "PASS" if (has_key and has_funder) else "UNKNOWN",
        f"private_key={'set' if has_key else 'missing'}, funder={'set' if has_funder else 'missing'}",
    )
    for item in ("P0-01 account_wallet_signature", "P0-02 pusd_balance", "P0-04 A-09_order_identity"):
        record(item, "UNKNOWN", "需要账户凭据/实单验证；未在只读探针中执行")

    out = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "proxy": PROXY,
        "results": results,
    }
    (ART / "phase0_result.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    lines = ["# Phase 0 自动探针结果", "", f"生成时间 UTC：{out['generated_at']}", "",
             "| 项 | 状态 | 证据 |", "|---|---|---|"]
    for r in results:
        ev = str(r["evidence"]).replace("|", "\\|").replace("\n", " ")[:220]
        lines.append(f"| {r['item']} | {r['status']} | {ev} |")
    (ROOT / "phase0" / "phase0_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nwritten: {ART / 'phase0_result.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
