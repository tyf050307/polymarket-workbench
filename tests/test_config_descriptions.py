"""app_config.description 由代码维护：库内过期说明必须同步为代码里的现行说明。

description 是配置项的文档，不是用户数据（前端标签另有硬编码，不读它），
因此代码改了文案后，已存在的行也要跟着更新，否则查库会被旧说明误导。
"""
from __future__ import annotations

from sqlalchemy import select

from app.models import AppConfig, AppConfigHistory
from app.services.config_service import DEFAULT_CONFIG, ConfigService


def test_ensure_defaults_inserts_missing_key_with_description(session, clock):
    cfg = ConfigService(session, clock)
    cfg.ensure_defaults()
    row = session.get(AppConfig, "max_single_order_usd")
    assert row is not None
    assert row.description == DEFAULT_CONFIG["max_single_order_usd"][1]


def test_ensure_defaults_refreshes_stale_description(session, clock):
    cfg = ConfigService(session, clock)
    cfg.ensure_defaults()
    row = session.get(AppConfig, "market_filter_min_probability")
    row.description = "市场列表过滤：当前 YES 概率低于该值（<1.5%）不展示"
    session.flush()

    cfg.ensure_defaults()

    assert row.description == DEFAULT_CONFIG["market_filter_min_probability"][1]
    assert "1.5%" not in row.description


def test_ensure_defaults_never_touches_user_values(session, clock):
    """同步说明时绝不能把用户改过的值改回默认。"""
    cfg = ConfigService(session, clock)
    cfg.ensure_defaults()
    cfg.set("max_total_exposure_pct", "1", changed_by="test")
    cfg.set("market_list_limit", 500, changed_by="test")
    row = session.get(AppConfig, "max_total_exposure_pct")
    row.description = "旧说明"
    session.flush()

    cfg.ensure_defaults()

    assert row.description == DEFAULT_CONFIG["max_total_exposure_pct"][1]
    assert cfg.get_str("max_total_exposure_pct") == "1"
    assert cfg.get_int("market_list_limit") == 500


def test_ensure_defaults_writes_no_history_for_description_sync(session, clock):
    """说明同步不是配置变更，不应污染 app_config_history。"""
    from app.models import AppConfigHistory

    cfg = ConfigService(session, clock)
    cfg.ensure_defaults()
    session.get(AppConfig, "max_single_order_usd").description = "旧说明"
    session.flush()
    before = len(session.scalars(select(AppConfigHistory)).all())

    cfg.ensure_defaults()

    after = len(session.scalars(select(AppConfigHistory)).all())
    assert after == before


def test_ensure_defaults_is_idempotent(session, clock):
    cfg = ConfigService(session, clock)
    cfg.ensure_defaults()
    first = {r.key: (r.value_json, r.description) for r in session.scalars(
        select(AppConfig)).all()}
    cfg.ensure_defaults()
    second = {r.key: (r.value_json, r.description) for r in session.scalars(
        select(AppConfig)).all()}
    assert first == second
