"""V2 提示词验证脚本：在已结算历史市场上对比 V1 与 V2 的 Brier / LogLoss / 校准。

原则：
- 只用于研究验证，不下单、不写业务数据库。
- 不把结算结果、outcomePrices 或最终价格传给模型；current_market_price_yes 固定为 None。
- V1/V2 使用同一市场输入，仅切换 system prompt 与 instructions；输出均经过现有 schema 校验。
- 小样本只做初步观察，不能据此认定某个版本更优；模型训练知识可能包含历史事件，存在泄漏风险。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.adapters.llm import DeepSeekChatClient, LLMError  # noqa: E402
from app.adapters.polymarket_public import PolymarketPublicClient, parse_json_list_field  # noqa: E402
from app.config import Settings  # noqa: E402
from app.services.market import _category, is_excluded_category, parse_gamma_market  # noqa: E402
from app.services.predictions import (  # noqa: E402
    SYSTEM_PROMPT as V2_SYSTEM,
    USER_INSTRUCTIONS as V2_INSTRUCTIONS,
    validate_prediction_payload,
)

# V1 历史版本（2026-12-19 替换前）仅用于对比验证，不再用于生产预测
V1_SYSTEM = (
    "You are a careful forecasting analyst for Polymarket prediction markets. "
    "Read the market question and resolution rules, then estimate the probability that the market resolves YES. "
    "Output ONLY one JSON object with exactly this schema:\n"
    '{"probability_yes": number between 0 and 1,'
    ' "confidence": "HIGH" | "MEDIUM" | "LOW",'
    ' "rationale": string,'
    ' "key_sources": [{"title": string, "url": string, "published_at": string}],'
    ' "rule_ambiguity": [{"clause": string, "issue": string, "severity": "LOW" | "MEDIUM" | "HIGH"}],'
    ' "rules_clarity": number between 0 and 1}\n'
    "Rules: probability_yes must be strictly within [0, 1]; rules_clarity within [0, 1]; "
    "NEVER invent URLs — if you have no source, return an empty key_sources array; "
    "do not output markdown or any text outside the JSON object."
)
V1_INSTRUCTIONS = (
    "Estimate probability that this specific option (YES) resolves true; return the JSON schema only."
)
EXCLUDED_CATEGORIES = ["sports", "crypto", "combos"]


def _build_item(raw: dict[str, Any]) -> dict[str, Any] | None:
    parsed = parse_gamma_market(raw)
    if parsed is None:
        return None
    if parsed.get("status") != "RESOLVED" or parsed.get("resolved_outcome") not in ("YES", "NO"):
        return None
    outcomes = [str(o).upper() for o in parse_json_list_field(raw, "outcomes")]
    if sorted(outcomes) != ["NO", "YES"]:
        return None
    category = parsed.get("category") or _category(raw)
    if is_excluded_category(category, EXCLUDED_CATEGORIES):
        return None
    question = str(parsed.get("question") or "").strip()
    rules = str(parsed.get("rules_text") or "").strip()
    if not question or len(rules) < 10:
        return None
    option_label = raw.get("groupItemTitle") or None
    event_title = None
    events = raw.get("events") or []
    if events and isinstance(events[0], dict):
        event_title = events[0].get("title") or None
    yes_meaning = (
        f"YES means the specific option '{option_label}' occurs / wins"
        if option_label else "YES means the market question resolves true"
    )
    return {
        "market_id": parsed["id"],
        "question": question,
        "rules": rules,
        "event_title": event_title,
        "option_label": option_label,
        "yes_meaning": yes_meaning,
        "end_date_utc": parsed.get("end_date_utc"),
        "resolution_source": parsed.get("resolution_source"),
        "category": category,
        "outcome": 1 if parsed["resolved_outcome"] == "YES" else 0,
    }


def fetch_resolved_markets(public: PolymarketPublicClient, limit: int, max_pages: int,
                           page_size: int = 100) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in range(max_pages):
        try:
            rows = public.list_markets(closed=True, limit=page_size, offset=page * page_size,
                                       order="volume24hr", ascending=False)
        except Exception as exc:  # noqa: BLE001
            print(f"[fetch] page {page} error: {type(exc).__name__}: {exc}", flush=True)
            break
        if not rows:
            break
        for raw in rows:
            item = _build_item(raw)
            if item is None or item["market_id"] in seen:
                continue
            seen.add(item["market_id"])
            items.append(item)
            if len(items) >= limit:
                return items
        print(f"[fetch] page {page + 1}: collected {len(items)}/{limit}", flush=True)
    return items


def _user_payload(item: dict[str, Any], instructions: str) -> str:
    return json.dumps({
        "event_title": item.get("event_title"),
        "option_label": item.get("option_label"),
        "question": item["question"],
        "rules": item["rules"],
        "outcome_names": ["YES", "NO"],
        "yes_meaning": item["yes_meaning"],
        "end_date_utc": item.get("end_date_utc"),
        "resolution_source": item.get("resolution_source"),
        "category": item.get("category"),
        # 历史市场不使用最终价格，避免向模型泄露结算结果
        "current_market_price_yes": None,
        "instructions": instructions,
    }, ensure_ascii=False)


def _call(client: DeepSeekChatClient, system: str, user: str, *, model: str,
          attempts: int = 2) -> dict[str, Any]:
    last: Exception | None = None
    for i in range(attempts):
        try:
            payload, _usage = client.chat_json(system, user, max_tokens=4096,
                                               temperature=0.2, model=model)
            v = validate_prediction_payload(payload)
            return {
                **v,
                "probability_yes": str(v["probability_yes"]),
                "rules_clarity": str(v["rules_clarity"]),
            }
        except (LLMError, ValueError) as exc:
            last = exc
            if i + 1 < attempts:
                time.sleep(3)
    raise RuntimeError(f"{type(last).__name__}: {last}")


def run_validation(*, limit: int, out_path: Path, resume: bool = True,
                   delay: float = 1.5, max_pages: int = 10, timeout: float = 75.0) -> dict[str, Any]:
    settings = Settings()
    if not settings.deepseek_api_key:
        raise SystemExit("DEEPSEEK_API_KEY 未配置")
    public = PolymarketPublicClient(settings)
    print(f"[1/3] 拉取已结算市场（目标 {limit} 个，排除 sports/crypto/combos）…", flush=True)
    markets = fetch_resolved_markets(public, limit=limit, max_pages=max_pages)
    print(f"      取得 {len(markets)} 个合格已结算市场", flush=True)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, dict[str, Any]] = {}
    if resume and out_path.exists():
        try:
            old = json.loads(out_path.read_text(encoding="utf-8"))
            for r in old.get("results", []):
                existing[r["market_id"]] = r
            print(f"      已有 {len(existing)} 个结果，可断点续跑", flush=True)
        except Exception:  # noqa: BLE001
            existing = {}

    client = DeepSeekChatClient(settings, timeout=timeout)
    model = settings.deepseek_model
    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    print(f"[2/3] 逐市场调用 V1 与 V2（model={model}，每市场 2 次调用）…", flush=True)
    try:
        for idx, item in enumerate(markets, 1):
            mid = item["market_id"]
            if mid in existing and existing[mid].get("v1") and existing[mid].get("v2"):
                results.append(existing[mid])
                continue
            user_v1 = _user_payload(item, V1_INSTRUCTIONS)
            user_v2 = _user_payload(item, V2_INSTRUCTIONS)
            rec: dict[str, Any] = {**item, "v1": None, "v2": None}
            try:
                print(f"  [{idx}/{len(markets)}] {item['question'][:70]} … V1", flush=True)
                rec["v1"] = _call(client, V1_SYSTEM, user_v1, model=model)
                time.sleep(delay)
                print(f"  [{idx}/{len(markets)}] {item['question'][:70]} … V2", flush=True)
                rec["v2"] = _call(client, V2_SYSTEM, user_v2, model=model)
                time.sleep(delay)
                results.append(rec)
            except Exception as exc:  # noqa: BLE001
                errors.append({"market_id": mid, "question": item["question"],
                               "error": f"{type(exc).__name__}: {exc}"})
                print(f"     失败跳过：{type(exc).__name__}: {exc}", flush=True)
            # 每个市场后落盘，便于中断续跑
            out_path.write_text(json.dumps({
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "model": model, "target": limit, "results": results, "errors": errors,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        client.close()

    print("[3/3] 统计汇总…", flush=True)
    summary = summarize(results)
    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "model": model, "target": limit,
        "caveats": [
            "小样本初步验证，不足以证明某个提示词版本显著更优。",
            "未向模型提供结算结果与最终价格；current_market_price_yes 固定为 null。",
            "模型训练知识可能包含历史事件信息，存在不可消除的泄漏风险。",
            "V1 与 V2 同时改动了 system prompt 与 instructions，比较的是整体提示词版本。",
        ],
        "summary": summary,
        "results": results,
        "errors": errors,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path = out_path.with_suffix(".md")
    md_path.write_text(render_markdown(payload), encoding="utf-8")
    print(f"完成：有效样本 {len(results)}，失败 {len(errors)}；输出 {out_path} 与 {md_path}", flush=True)
    return payload


def _clip(p: float) -> float:
    return min(max(p, 1e-6), 1 - 1e-6)


def _metrics(pairs: list[tuple[float, int]]) -> dict[str, Any]:
    n = len(pairs)
    if not n:
        return {"n": 0}
    brier = sum((p - o) ** 2 for p, o in pairs) / n
    logloss = sum(-(o * math.log(_clip(p)) + (1 - o) * math.log(_clip(1 - p))) for p, o in pairs) / n
    bins_def = [(0.0, 0.2), (0.2, 0.4), (0.4, 0.6), (0.6, 0.8), (0.8, 1.0000001)]
    bins = []
    ece = 0.0
    for lo, hi in bins_def:
        bp = [(p, o) for p, o in pairs if lo <= p < hi]
        if not bp:
            continue
        bn = len(bp)
        avg_p = sum(p for p, _ in bp) / bn
        actual = sum(o for _, o in bp) / bn
        bb = sum((p - o) ** 2 for p, o in bp) / bn
        bl = sum(-(o * math.log(_clip(p)) + (1 - o) * math.log(_clip(1 - p))) for p, o in bp) / bn
        ece += (bn / n) * abs(avg_p - actual)
        bins.append({
            "bin": f"{lo:.1f}-{hi if hi <= 1 else 1:.1f}", "n": bn,
            "avg_pred": round(avg_p, 4), "actual_yes_rate": round(actual, 4),
            "gap": round(avg_p - actual, 4),
            "brier": round(bb, 4), "logloss": round(bl, 4),
        })
    return {
        "n": n,
        "brier": round(brier, 4),
        "logloss": round(logloss, 4),
        "ece": round(ece, 4),
        "avg_pred": round(sum(p for p, _ in pairs) / n, 4),
        "actual_yes_rate": round(sum(o for _, o in pairs) / n, 4),
        "bins": bins,
    }


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {"n": len(results)}
    for ver in ("v1", "v2"):
        rows = [r for r in results if r.get(ver)]
        pairs = [(float(r[ver]["probability_yes"]), int(r["outcome"])) for r in rows]
        m = _metrics(pairs)
        by_cat: dict[str, list[tuple[float, int]]] = defaultdict(list)
        by_conf: dict[str, list[tuple[float, int]]] = defaultdict(list)
        for r in rows:
            p = float(r[ver]["probability_yes"])
            o = int(r["outcome"])
            by_cat[str(r.get("category") or "unknown")].append((p, o))
            by_conf[str(r[ver].get("confidence") or "UNKNOWN")].append((p, o))
        m["by_category"] = {k: _compact(_metrics(v)) for k, v in sorted(by_cat.items())}
        m["by_confidence"] = {k: _compact(_metrics(v)) for k, v in sorted(by_conf.items())}
        out[ver] = m
    if out.get("v1", {}).get("n") and out.get("v2", {}).get("n"):
        out["delta_v2_minus_v1"] = {
            "brier": round(out["v2"]["brier"] - out["v1"]["brier"], 4),
            "logloss": round(out["v2"]["logloss"] - out["v1"]["logloss"], 4),
            "ece": round(out["v2"]["ece"] - out["v1"]["ece"], 4),
        }
    return out


def _compact(m: dict[str, Any]) -> dict[str, Any]:
    return {k: m[k] for k in ("n", "brier", "logloss", "ece", "avg_pred", "actual_yes_rate")}


def render_markdown(payload: dict[str, Any]) -> str:
    s = payload["summary"]
    lines = [
        "# V1 vs V2 提示词验证报告（初步）",
        "",
        f"- 生成时间（UTC）：{payload['generated_at']}",
        f"- 模型：`{payload['model']}`",
        f"- 有效样本：{s.get('n', 0)}（目标 {payload.get('target')}，失败 {len(payload.get('errors', []))}）",
        "",
        "## 总体对比",
        "",
        "| 版本 | 样本 | Brier（越低越好） | LogLoss（越低越好） | ECE 校准误差（越低越好） | 平均预测 | 实际 YES 率 |",
        "|---|---|---|---|---|---|---|",
    ]
    for ver, name in (("v1", "V1"), ("v2", "V2")):
        m = s.get(ver) or {}
        if m.get("n"):
            lines.append(f"| {name} | {m['n']} | {m['brier']} | {m['logloss']} | {m['ece']} | {m['avg_pred']} | {m['actual_yes_rate']} |")
    d = s.get("delta_v2_minus_v1")
    if d:
        lines += ["", f"V2 − V1：Brier {d['brier']:+.4f}，LogLoss {d['logloss']:+.4f}，ECE {d['ece']:+.4f}（负值表示 V2 更好）。"]
    lines += ["", "## 按预测概率区间（校准 / 过度自信观察）", ""]
    for ver, name in (("v1", "V1"), ("v2", "V2")):
        m = s.get(ver) or {}
        lines += [f"### {name}", "", "| 概率区间 | 样本 | 平均预测 | 实际 YES 率 | 偏差（预测−实际） | Brier | LogLoss |", "|---|---|---|---|---|---|---|"]
        for b in m.get("bins", []):
            lines.append(f"| {b['bin']} | {b['n']} | {b['avg_pred']} | {b['actual_yes_rate']} | {b['gap']:+} | {b['brier']} | {b['logloss']} |")
        lines.append("")
    lines += ["## 按置信度", ""]
    for ver, name in (("v1", "V1"), ("v2", "V2")):
        m = s.get(ver) or {}
        lines += [f"### {name}", "", "| 置信度 | 样本 | Brier | LogLoss | 平均预测 | 实际 YES 率 |", "|---|---|---|---|---|---|"]
        for k, v in (m.get("by_confidence") or {}).items():
            lines.append(f"| {k} | {v['n']} | {v['brier']} | {v['logloss']} | {v['avg_pred']} | {v['actual_yes_rate']} |")
        lines.append("")
    lines += ["## 按类别", ""]
    for ver, name in (("v1", "V1"), ("v2", "V2")):
        m = s.get(ver) or {}
        lines += [f"### {name}", "", "| 类别 | 样本 | Brier | LogLoss | 平均预测 | 实际 YES 率 |", "|---|---|---|---|---|---|"]
        for k, v in (m.get("by_category") or {}).items():
            lines.append(f"| {k} | {v['n']} | {v['brier']} | {v['logloss']} | {v['avg_pred']} | {v['actual_yes_rate']} |")
        lines.append("")
    lines += ["## 局限", ""] + [f"- {c}" for c in payload.get("caveats", [])]
    if payload.get("errors"):
        lines += ["", "## 失败记录", ""] + [f"- {e['question'][:60]}：{e['error']}" for e in payload["errors"]]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--out", default=str(ROOT / "data" / "v2_validation" / "results.json"))
    ap.add_argument("--no-resume", action="store_true")
    ap.add_argument("--delay", type=float, default=1.5)
    ap.add_argument("--max-pages", type=int, default=10)
    ap.add_argument("--timeout", type=float, default=75.0)
    args = ap.parse_args()
    run_validation(limit=args.limit, out_path=Path(args.out), resume=not args.no_resume,
                   delay=args.delay, max_pages=args.max_pages, timeout=args.timeout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
