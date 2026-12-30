from decimal import Decimal

from sqlalchemy import select

from app.config import Settings
from app.models import LlmUsageLog, Market
from app.money import D
from app.services.translation import TranslationService


class FakeLLMClient:
    def __init__(self, mapping=None, fail=False):
        self.mapping = mapping or {}
        self.fail = fail
        self.calls = 0

    def chat_json(self, system, user, **kwargs):
        import json

        from app.adapters.llm import LLMError

        self.calls += 1
        if self.fail:
            raise LLMError("boom")
        keys = json.loads(user)
        out = {k: f"中文标题{v}" for k, v in keys.items()}
        return out, {"provider": "deepseek", "model": "test-model", "input_tokens": 10,
                     "cached_input_tokens": 0, "output_tokens": 20}

    def close(self):
        pass


def _mk(session, mid, q):
    ts = "2026-12-19T12:00:00.000Z"
    session.add(Market(
        id=mid, question=q, slug=mid, category="politics", neg_risk=0, tick_size="0.01",
        min_order_size="5", status="OPEN", is_archived=0, updated_at=ts, created_at=ts,
    ))
    session.flush()


def test_translate_pending_batches_and_logs(session, clock):
    _mk(session, "m1", "Will X happen?")
    _mk(session, "m2", "Who wins the election?")
    _mk(session, "m3", "已经是中文的标题吗")
    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", DEEPSEEK_API_KEY="test-key",
                        HTTP_PROXY="", HTTPS_PROXY="")
    fake = FakeLLMClient()
    svc = TranslationService(session, settings, clock, client=fake)
    stats = svc.translate_pending(limit=10, batch_size=10)
    assert stats["translated"] == 2
    assert stats["copied_chinese"] == 1
    assert stats["failed"] == 0
    assert stats["remaining"] == 0
    assert fake.calls == 1  # 批量一次调用
    m1 = session.get(Market, "m1")
    assert m1.question_zh and "中文标题" in m1.question_zh
    assert m1.question == "Will X happen?"  # 原文保留
    assert session.get(Market, "m3").question_zh == "已经是中文的标题吗"
    logs = list(session.scalars(select(LlmUsageLog)).all())
    assert len(logs) == 1 and logs[0].status == "SUCCESS" and logs[0].provider == "deepseek"
    assert logs[0].input_tokens == 10 and logs[0].output_tokens == 20


def test_translate_without_key_reports_error(session, clock):
    _mk(session, "m9", "Some English market question?")
    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", DEEPSEEK_API_KEY="",
                        HTTP_PROXY="", HTTPS_PROXY="")
    svc = TranslationService(session, settings, clock)
    stats = svc.translate_pending(limit=5)
    assert stats["translated"] == 0 and stats["error"] == "NO_LLM_KEY"
    assert session.get(Market, "m9").question_zh is None


def test_translate_llm_failure_logged_not_raised(session, clock):
    _mk(session, "m10", "Another English question?")
    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", DEEPSEEK_API_KEY="k",
                        HTTP_PROXY="", HTTPS_PROXY="")
    svc = TranslationService(session, settings, clock, client=FakeLLMClient(fail=True))
    stats = svc.translate_pending(limit=5)
    assert stats["translated"] == 0 and stats["failed"] == 1
    logs = list(session.scalars(select(LlmUsageLog)).all())
    assert len(logs) == 1 and logs[0].status == "ERROR" and "boom" in (logs[0].error or "")


class TruncatingClient(FakeLLMClient):
    """模拟 DeepSeek 推理模型：一批太多/预算太小时输出被截断。"""

    def __init__(self, max_items=5, min_max_tokens=3500):
        super().__init__()
        self.max_items = max_items
        self.min_max_tokens = min_max_tokens
        self.kwargs_seen = []

    def chat_json(self, system, user, **kwargs):
        import json

        from app.adapters.llm import LLMError

        self.calls += 1
        self.kwargs_seen.append(kwargs)
        keys = json.loads(user)
        if len(keys) > self.max_items or kwargs.get("max_tokens", 0) < self.min_max_tokens:
            raise LLMError("LLM 返回无法解析为 JSON: Unterminated string")
        return {k: f"中文{v}" for k, v in keys.items()}, {
            "provider": "deepseek", "model": "test-model", "input_tokens": 10,
            "cached_input_tokens": 0, "output_tokens": 20}


def test_translate_splits_batch_and_disables_thinking_for_reasoning_model(session, clock):
    for i in range(12):
        _mk(session, f"m{i}", f"Will English question {i} happen?")
    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", DEEPSEEK_API_KEY="k",
                        HTTP_PROXY="", HTTPS_PROXY="")
    fake = TruncatingClient(max_items=10, min_max_tokens=3500)
    svc = TranslationService(session, settings, clock, client=fake)
    stats = svc.translate_pending(limit=12, batch_size=12)
    assert stats["translated"] == 12 and stats["failed"] == 0 and stats["remaining"] == 0
    assert len(session.scalars(select(Market).where(Market.question_zh.is_(None))).all()) == 0
    assert fake.calls == 2  # 12 条按每次最多 10 条拆成 2 次
    assert all(k.get("max_tokens", 0) >= 3500 for k in fake.kwargs_seen)
    # 翻译不需要思考模式：显式关闭，避免推理 token 吃掉输出预算导致 JSON 截断
    assert all(k.get("thinking") == "disabled" for k in fake.kwargs_seen)


def test_translate_retries_split_when_llm_truncates(session, clock):
    for i in range(4):
        _mk(session, f"t{i}", f"Will tricky question {i} happen?")
    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", DEEPSEEK_API_KEY="k",
                        HTTP_PROXY="", HTTPS_PROXY="")

    class FlakyOnMulti(FakeLLMClient):
        def chat_json(self, system, user, **kwargs):
            import json

            from app.adapters.llm import LLMError

            self.calls += 1
            keys = json.loads(user)
            if len(keys) > 1:
                raise LLMError("LLM 返回无法解析为 JSON: Expecting value: line 1 column 1")
            return {k: f"中文{v}" for k, v in keys.items()}, {
                "provider": "deepseek", "model": "test-model", "input_tokens": 1,
                "cached_input_tokens": 0, "output_tokens": 1}

    fake = FlakyOnMulti()
    svc = TranslationService(session, settings, clock, client=fake)
    stats = svc.translate_pending(limit=4, batch_size=4)
    assert stats["translated"] == 4 and stats["failed"] == 0
    assert all(session.get(Market, f"t{i}").question_zh for i in range(4))


# ---------- 翻译成本记账（CST-01） ----------

def _cfg(session, clock):
    from app.services.config_service import ConfigService

    cfg = ConfigService(session, clock)
    cfg.ensure_defaults()
    return cfg


def test_translation_logs_estimated_cost_from_pricing_table(session, clock):
    """翻译用量必须按定价表估算成本，不能一律记 0，否则月度预算统计偏低。"""
    _mk(session, "c1", "Will X happen?")
    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", DEEPSEEK_API_KEY="k",
                        HTTP_PROXY="", HTTPS_PROXY="")
    svc = TranslationService(session, settings, clock, client=FakeLLMClient(),
                             config=_cfg(session, clock))
    svc.translate_pending(limit=5)

    log = session.scalar(select(LlmUsageLog))
    # 定价表 deepseek/deepseek-flash：输入 0.002/千、输出 0.008/千（CNY）
    # 10 输入 token + 20 输出 token → 0.00002 + 0.00016 = 0.00018
    assert D(log.estimated_cost) == Decimal("0.00018")
    assert log.currency == "CNY"
    assert log.pricing_version == "deepseek-flash-official-peak-2026-12-19"


def test_translation_cost_counts_toward_monthly_budget(session, clock):
    """预算模块的月度已用金额必须包含翻译开销。"""
    from app.services.cost_budget import CostBudgetService

    _mk(session, "c2", "Will Y happen?")
    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", DEEPSEEK_API_KEY="k",
                        HTTP_PROXY="", HTTPS_PROXY="")
    cfg = _cfg(session, clock)
    svc = TranslationService(session, settings, clock, client=FakeLLMClient(), config=cfg)
    svc.translate_pending(limit=5)

    spent = CostBudgetService(session, cfg, clock).monthly_spent()
    assert spent == Decimal("0.00018")


def test_translation_error_log_has_zero_cost(session, clock):
    """失败调用没有 token 用量，成本记 0，但仍要留记录。"""
    _mk(session, "c3", "Will Z happen?")
    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", DEEPSEEK_API_KEY="k",
                        HTTP_PROXY="", HTTPS_PROXY="")
    svc = TranslationService(session, settings, clock, client=FakeLLMClient(fail=True),
                             config=_cfg(session, clock))
    svc.translate_pending(limit=5)

    log = session.scalar(select(LlmUsageLog))
    assert log.status == "ERROR"
    assert D(log.estimated_cost) == Decimal("0")


def test_translation_logs_actual_model_name_from_usage(session, clock):
    """模型名以接口实际返回为准，不写死配置里的名字。"""
    _mk(session, "c4", "Will W happen?")
    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", DEEPSEEK_API_KEY="k",
                        HTTP_PROXY="", HTTPS_PROXY="")
    svc = TranslationService(session, settings, clock, client=FakeLLMClient(),
                             config=_cfg(session, clock))
    svc.translate_pending(limit=5)

    log = session.scalar(select(LlmUsageLog))
    assert log.model_name == "test-model"  # FakeLLMClient 返回的模型名
    assert log.provider == "deepseek"


def test_translation_rejects_non_chinese_reply(session, clock):
    """模型原样返回英文（或任何不含中文的串）不能当成译文写入 question_zh。"""
    import json
    _mk(session, "m20", "Will X happen?")

    class EchoClient(FakeLLMClient):
        def chat_json(self, system, user, **kwargs):
            self.calls += 1
            keys = json.loads(user)
            return {k: f"Will X happen ({k})" for k in keys}, {
                "provider": "deepseek", "model": "test-model", "input_tokens": 10,
                "cached_input_tokens": 0, "output_tokens": 20}

    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", DEEPSEEK_API_KEY="k",
                        HTTP_PROXY="", HTTPS_PROXY="")
    stats = TranslationService(session, settings, clock, client=EchoClient()).translate_pending(limit=5)
    assert stats["translated"] == 0 and stats["failed"] == 1
    assert session.get(Market, "m20").question_zh is None


def test_translate_rejects_percent_turned_into_euro_symbol(session, clock):
    """模型把 % 翻成 €/欧元 时必须拒收，不能写入 question_zh。"""
    from app.services.translation import SYSTEM_PROMPT

    assert "%" in SYSTEM_PROMPT and "€" in SYSTEM_PROMPT
    _mk(session, "m-eur", "Will CPI be above 3% in 2026?")

    class BadClient(FakeLLMClient):
        def chat_json(self, system, user, **kwargs):
            return {"0": "2026年CPI会高于3€吗？"}, {
                "provider": "deepseek", "model": "test-model", "input_tokens": 10,
                "cached_input_tokens": 0, "output_tokens": 20}

    settings = Settings(UI_ACCESS_TOKEN="t", DB_PATH=":memory:", DEEPSEEK_API_KEY="test-key",
                        HTTP_PROXY="", HTTPS_PROXY="")
    svc = TranslationService(session, settings, clock, client=BadClient())
    stats = svc.translate_pending(limit=5, batch_size=5)
    assert stats["translated"] == 0 and stats["failed"] == 1
    assert session.get(Market, "m-eur").question_zh is None
