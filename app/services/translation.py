"""市场标题中文化服务：批量调用 LLM 将英文 question 翻译为简体中文，缓存到 markets.question_zh。

- 原始 question 不改动，可追溯。
- 已是中文的标题直接复制，不消耗 LLM。
- 每次调用写入 llm_usage_log（CST-01 记账基础）。
"""
from __future__ import annotations

import logging
import json
import re
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.adapters.llm import DeepSeekChatClient, LLMError
from app.clock import Clock, SystemClock, now_iso
from app.config import Settings
from app.models import LlmUsageLog, Market

_CJK = re.compile(r"[一-鿿]")
_MAX_TITLES_PER_CALL = 10  # 单次 LLM 调用标题上限，控制输出长度
_MAX_OUTPUT_TOKENS = 4000  # 给输出 JSON 留足预算（即使未来模型默认开启思考）

SYSTEM_PROMPT = """You are a professional translator specializing in Polymarket prediction market questions.

Translate each English market question into concise, accurate, natural Simplified Chinese (Mainland China usage).

## Translation Rules

1. Preserve the exact meaning of the original question. Never change the event, outcome, or settlement condition.

2. Preserve all proper nouns, including:
   - Personal names
   - Organizations
   - Countries and locations
   - Company names and stock tickers
   - Political parties and institutions

3. Preserve numbers, dates, currencies, percentages, thresholds, and time references exactly.

4. Carefully distinguish logical conditions:
   - At least = 至少
   - More than = 超过
   - Less than = 少于
   - At most = 至多
   - Before = 之前
   - After = 之后
   - On or before = 当天或之前
   - By = 截至
   - Exactly = 恰好

5. Preserve uncertainty and conditional wording. Do not turn a question about a possible event into a statement that the event will happen.

6. Use standard Chinese terminology for politics, economics, finance, sports, and technology.

7. Do not add explanations, interpretations, predictions, opinions, or background information.

8. Keep translations concise and suitable for display in a trading dashboard.

9. Preserve all symbols, numbers, units, and punctuation exactly as in the source.
   - A percent sign (%) must remain a percent sign (%), NEVER convert it into a currency symbol (€, $, £, ¥) or the word 欧元.
   - Currency symbols ($, €, £, ¥) must stay the same currency; never swap them with % or other symbols.
   - Do not add or remove symbols such as %, $, €, +, -, >, <, ×, ÷.

## Output Requirements

Return ONLY one valid JSON object.

- Preserve every input ID exactly as provided.
- Every input ID must appear exactly once.
- Every value must be a non-empty Simplified Chinese string.
- Do not add new IDs.
- Do not omit any input IDs.
- Do not output Markdown or explanatory text.
- Do not change the original meaning."""

logger = logging.getLogger(__name__)

def _looks_chinese(text: str) -> bool:
    if not text:
        return False
    return len(_CJK.findall(text)) >= max(2, len(text) // 6)


_BAD_PERCENT_AS_EURO = re.compile(r"(€|€\s*\d|\d\s*€|欧元)")


def _symbol_corrupted(source: str, translated: str) -> bool:
    """源文带百分号但译文出现 € / 欧元（或源文带 € 而译文丢了 €）时视为坏译文。"""
    src_has_pct = ("%" in (source or "")) or ("％" in (source or ""))
    dst_has_euro = bool(_BAD_PERCENT_AS_EURO.search(translated or ""))
    if src_has_pct and dst_has_euro:
        return True
    src_has_euro = ("€" in (source or "")) or ("EUR" in (source or ""))
    if src_has_euro and "€" not in (translated or ""):
        return True
    return False

class TranslationService:
    def __init__(self, session: Session, settings: Settings, clock: Clock | None = None,
                 client: Any | None = None, config: Any | None = None) -> None:
        self.session = session
        self.settings = settings
        self.clock = clock or SystemClock()
        self._client = client
        self.config = config

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        return DeepSeekChatClient(self.settings)

    def pending_count(self) -> int:
        return int(self.session.scalar(
            select(func.count()).select_from(Market).where(
                Market.question.is_not(None), Market.question_zh.is_(None)
            )
        ) or 0)

    def translate_pending(self, limit: int = 20, batch_size: int = 20) -> dict[str, Any]:
        rows = list(self.session.scalars(
            select(Market).where(Market.question.is_not(None), Market.question_zh.is_(None))
            .order_by(Market.end_date_utc.asc()).limit(limit)
        ).all())
        stats = {"translated": 0, "copied_chinese": 0, "failed": 0, "remaining": 0, "error": None}
        todo: list[Market] = []
        for m in rows:
            q = (m.question or "").strip()
            if not q:
                m.question_zh = m.question
                continue
            if _looks_chinese(q):
                m.question_zh = q
                stats["copied_chinese"] += 1
                continue
            todo.append(m)
        if not todo:
            self.session.flush()
            stats["remaining"] = self.pending_count()
            return stats
        if not self.settings.deepseek_api_key:
            stats["remaining"] = self.pending_count()
            stats["error"] = "NO_LLM_KEY"
            return stats
        client = None
        own_client = self._client is None
        chunk_size = max(1, min(batch_size, _MAX_TITLES_PER_CALL))

        def log_usage(ts: str, status: str, usage: dict[str, Any] | None = None,
                      error: str | None = None) -> None:
            usage = usage or {}
            provider = usage.get("provider", "deepseek")
            model = usage.get("model", self.settings.deepseek_model)
            # 成本必须走定价表（CST-01），否则月度预算统计会漏掉翻译开销。
            # 没有 token 用量（失败调用）时按 0 记账，但仍留记录。
            cost, currency, pricing_version = "0.00000000", "CNY", "unconfigured"
            if self.config is not None and status == "SUCCESS":
                from app.services.cost_budget import CostBudgetService

                budget = CostBudgetService(self.session, self.config, self.clock)
                cost, currency, pricing_version = budget.estimate_cost(
                    provider, model, usage.get("input_tokens"), usage.get("output_tokens"))
                # 接口返回的模型名可能带版本后缀，定价表查不到；回退到配置里的模型名再查一次。
                # 记 0 会让月度预算统计偏低；实际模型名仍照原样落库，便于审计。
                if pricing_version == "unset":
                    configured = self.settings.deepseek_model
                    if configured and configured != model:
                        cost, currency, pricing_version = budget.estimate_cost(
                            provider, configured, usage.get("input_tokens"),
                            usage.get("output_tokens"))
            self.session.add(LlmUsageLog(
                ts=ts, provider=provider,
                model_name=model,
                purpose="OTHER", input_tokens=usage.get("input_tokens"),
                cached_input_tokens=usage.get("cached_input_tokens"),
                output_tokens=usage.get("output_tokens"),
                estimated_cost=cost, currency=currency, cost_source="PRICING_TABLE",
                pricing_version=pricing_version, status=status,
                error=(error or "")[:500] or None, created_at=ts,
            ))
            # 会话 autoflush=False：同事务内随后的预算统计必须能看到这条用量
            self.session.flush()

        def translate_batch(batch: list[Market]) -> None:
            """翻译一批；输出被截断/解析失败时自动二分重试，单条仍失败才记为 failed。"""
            ts = now_iso(self.clock)
            mapping = {str(i): (m.question or "") for i, m in enumerate(batch)}
            user = json.dumps(mapping, ensure_ascii=False)
            try:
                parsed, usage = client.chat_json(
                    SYSTEM_PROMPT, user, max_tokens=_MAX_OUTPUT_TOKENS, thinking="disabled",
                )
            except LLMError as exc:
                log_usage(ts, "ERROR", error=str(exc))
                if len(batch) > 1:
                    mid = len(batch) // 2
                    translate_batch(batch[:mid])
                    translate_batch(batch[mid:])
                else:
                    stats["failed"] += 1
                    stats["error"] = "翻译失败（详情见服务端日志）"
                return
            log_usage(ts, "SUCCESS", usage=usage)
            missing: list[Market] = []
            converted = 0
            for i, m in enumerate(batch):
                val = parsed.get(str(i))
                # 模型若原样返回英文（或不含中文的串）不能当作译文写入 question_zh，否则会被永久缓存；
                # 译文出现符号被改坏（如 % 变成 €）同样拒收，避免错误译文被永久缓存。
                if isinstance(val, str) and val.strip() and _CJK.search(val) \
                        and not _symbol_corrupted(m.question or "", val):
                    m.question_zh = val.strip()
                    converted += 1
                else:
                    missing.append(m)
            stats["translated"] += converted
            if not missing:
                return
            if len(batch) > 1:
                translate_batch(missing)
            else:
                stats["failed"] += len(missing)
                stats["error"] = stats["error"] or "LLM 返回缺少该标题的翻译"

        try:
            client = self._get_client()
            for start in range(0, len(todo), chunk_size):
                translate_batch(todo[start:start + chunk_size])
        except LLMError as exc:
            if str(exc) == "NO_LLM_KEY":
                stats["error"] = "NO_LLM_KEY"
            else:
                logger.warning("translation failed: %s", exc)
                stats["error"] = "翻译失败（详情见服务端日志）"
            stats["failed"] += len(todo) - stats["translated"]
        finally:
            if own_client and client is not None and hasattr(client, "close"):
                client.close()
        self.session.flush()
        stats["remaining"] = self.pending_count()
        return stats
