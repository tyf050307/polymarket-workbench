"""app_config 配置服务：所有业务阈值/权重来自配置表，不在逻辑中硬编码。"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import Clock, SystemClock, now_iso
from app.models import AppConfig, AppConfigHistory
from app.money import D

# 初始默认值（全部可在 UI/接口中修改；此处只作初始化种子）
DEFAULT_CONFIG: dict[str, tuple[Any, str]] = {
    # ---- 风控（05 §8） ----
    "max_single_order_usd": ["5", "单笔名义金额上限 USD"],
    "max_total_exposure_usd": [None, "总敞口上限 USD；为 null 时用 max_total_exposure_pct"],
    "max_total_exposure_pct": ["0.80", "总敞口占权益比例上限"],
    "max_market_exposure_usd": ["10", "单市场敞口上限 USD"],
    "max_cluster_exposure_usd": ["15", "相关性簇敞口上限 USD"],
    "max_daily_loss_usd": ["5", "当日已实现亏损上限 USD"],
    "consecutive_failure_limit": [3, "连续失败冻结阈值"],
    "price_sanity_band_pct": ["0.10", "限价相对 mid 偏离阈值"],
    "reconcile_interval_sec": [30, "对账周期（秒）"],
    "reconcile_max_age_sec": [90, "对账结果可用的最大时效（秒）"],
    "recon_position_dust_shares": ["0.01", "对账持仓允许的零股尾差（股），超过该值才报 POSITION_MISMATCH"],
    "book_staleness_sec": [10, "盘口过期阈值（秒）"],
    "preview_buy_reference_pct": ["0.05", "买入参考最高占用可用资金比例（不改变风控）"],
    "preview_sell_reference_pcts": [["0.25", "0.50", "1.00"], "卖出参考比例（按可卖股数，不改变风控）"],
    "slippage_cap": ["0.02", "模拟市价/止损卖出滑点上限"],
    "conditional_max_attempts": [3, "条件单最大重试次数"],
    "stop_loss_price_drawdown_pct": ["0.15", "价格回撤止损阈值"],
    "stop_loss_probability_points": ["0.10", "隐含概率下降止损阈值（百分点）"],
    "stop_loss_logic": ["OR", "两个止损条件组合方式：OR / AND"],
    "position_profit_review_bid": ["0.95", "未设止盈目标时，接近满额结算的持仓复核起点（不执行）"],
    "auto_execute_enabled": [False, "条件单自动执行开关（默认关）"],
    "protective_order_enabled": [False, "保护性挂单开关（默认关）"],
    # ---- 模拟盘（06 §6.4） ----
    "paper_initial_capital": ["50.00", "PAPER 账本初始资金"],
    "paper_book_max_age_sec": [60, "模拟盘可用盘口最大年龄（秒）"],
    "paper_queue_model": ["conservative_touch_no_fill", "被动成交模型"],
    "paper_passive_fill_fraction": ["1.0", "被动成交最多占对手显示量的比例"],
    "paper_resting_auto_fill": [True, "是否在盘口快照更新时检查挂单成交"],
    # ---- 真实账户只读快照缓存 ----
    "live_account_cache_sec": [15, "真实账户余额/持仓只读快照缓存秒数"],
    # ---- 到期日历 / 结算赎回 ----
    "expiry_remind_hours": [24, "持仓到期前提前提醒的小时数"],
    "calendar_days": [14, "到期日历默认展示未来天数"],
    # ---- AI 预测 / 校准 / 预算（Phase 2） ----
    "llm_roles": [
        {
            "primary": {"provider": "deepseek", "model": "deepseek-flash", "enabled": True},
            "secondary": {
                "provider": "deepseek", "model": "deepseek-flash", "enabled": False,
                "triggers": {"min_abs_edge": "0.08", "high_value_notional_usd": "5",
                             "max_model_uncertainty": "0.20", "max_disagreement": "0.15"},
            },
            "research": {"provider": "deepseek", "model": "deepseek-flash", "enabled": False},
        },
        "LLM 角色配置：primary=deepseek-flash；secondary 默认关闭（与 primary 同模型，重复调用不构成独立模型共识，待接入不同模型后再启用）；research 默认禁用，仅手动按需",
    ],
    "monthly_ai_budget_cny": ["100", "LLM+搜索月度预算 CNY"],
    "budget_warn_ratio": ["0.8", "预算告警比例（达到即告警）"],
    "prediction_daily_budget": [20, "每日自动预测次数上限（手动不受此限）"],
    "scoreboard_min_sample": [10, "记分板样本不足阈值（低于则 INSUFFICIENT_SAMPLE）"],
    "min_bin_n": [5, "校准曲线每箱最小样本数（低于则不可靠）"],
    "calibration_min_sample": [30, "启用概率校准修正的最小样本数"],
    "calibration_min_improvement": ["0.0001", "校准修正需在验证集使 Brier 至少改善的幅度"],
    "prediction_prompt_version": ["v4", "预测提示词版本（改动提示词须升级）"],
    "prediction_web_search_enabled": [True, "AI 预测判断前是否调用 DeepSeek Search API（每条预测硬上限 1 次，按成功请求计费约 0.0054 元/次）"],
    "prediction_web_search_count": [5, "AI 预测每次联网搜索返回的结果条数（1-10；注入模型的 search_results，条数影响 token）"],
    "budget_allow_manual_over": [False, "超出月度预算后是否允许手动预测（默认拦截）"],
    "llm_pricing_json": [
        {
            "deepseek/deepseek-flash": {
                "input_per_1k": "0.002", "output_per_1k": "0.008",
                "currency": "CNY", "version": "deepseek-flash-official-peak-2026-12-19",
            },
        },
        "LLM 定价表（provider/model → 每千 token 单价与币种、version）；deepseek-flash 按官方高峰价 输入¥2/百万、输出¥8/百万（空闲时段半价，缓存命中更低），可按配置修改",
    ],
    "credibility_action_table_json": [
        [
            {"min_score": "80", "max_score": "100", "level": "高", "action": "可按计划操作（先预览并确认风控通过）",
             "single_order_pct": "1.0", "equity_pct": "0.15", "max_trades": 3,
             "note": "可信度高；仍需价格处于偏好区间并通过全部风控"},
            {"min_score": "60", "max_score": "80", "level": "中", "action": "小仓试探（优先限价挂单）",
             "single_order_pct": "0.5", "equity_pct": "0.08", "max_trades": 1,
             "note": "不超过单笔上限的一半，先小仓验证"},
            {"min_score": "0", "max_score": "60", "level": "低", "action": "仅观察，不建议下单",
             "single_order_pct": "0", "equity_pct": "0", "max_trades": 0,
             "note": "模型分歧大或证据不足，观望为主"},
        ],
        "可信度评分操作对照表（分数区间 → 操作建议 → 交易笔数 / 单笔资金上限比例，均可配置）",
    ],
    # ---- 聪明钱研究（Phase 3 / 06 §5） ----
    "min_closed_trades": [30, "候选钱包最少已平仓交易笔数"],
    "min_observation_days": [60, "候选钱包最少观察天数"],
    "min_ev_roi_per_trade": ["0.02", "候选钱包每笔 EV ROI 下限"],
    "max_drawdown_pct": ["0.25", "候选钱包最大回撤上限（已实现收益曲线）"],
    "max_single_trade_concentration": ["0.40", "单笔收益集中度上限"],
    "min_profit_factor": ["1.0", "盈亏比下限"],
    "consensus_window": [3600, "群体共识时间窗口（秒）"],
    "min_wallets_consensus": [3, "群体共识最少合格钱包数"],
    "follow_delay_sec": [60, "跟单回测延迟秒数"],
    "watchlist_stale_days": [7, "观察名单 N 天未更新提示可能过期"],
    "watchlist_low_weight_days": [30, "观察名单 N 天降低参考权重"],
    "watchlist_remove_days": [60, "观察名单 N 天移出活跃列表"],
    "smart_money_max_pages": [5, "刷新单个钱包最多翻页次数（超出则 DATA_INCOMPLETE）"],
    "backtest_fee_rate": ["0.01", "跟单/回测用手续费率估算"],
    "smart_money_market_fetch_max": [25, "刷新单个钱包时最多补抓的市场元数据个数（超出则标 DATA_INCOMPLETE）"],
    # ---- 全市场扫描（Phase 4 / SCN-01~04） ----
    "market_refresh_default_limit": [100, "从 Polymarket 刷新市场时默认最多入库数量（按 24h 成交量排序；已过滤低流动性/低成交量）"],
    "market_list_limit": [100, "页面市场列表最大读取条数"],
    "market_filter_min_liquidity_usd": ["5000", "拉取市场时过滤：流动性（liquidityNum）下限 USD"],
    "market_filter_min_volume_24h_usd": ["5000", "拉取市场时过滤：24h 成交量（volume24hr）下限 USD"],
    "market_filter_min_probability": ["0.08", "市场列表过滤：YES 或 NO 参考价低于该值（<8%）不展示"],
    "market_filter_max_probability": ["0.92", "市场列表过滤：YES 或 NO 参考价高于该值（>92%）不展示"],
    "market_excluded_categories": [
        ["sports", "crypto", "combos"],
        "排除的市场类别关键词（大小写不敏感，前缀/包含匹配；默认排除体育比赛、加密货币短线涨跌、组合盘等纯概率事件）",
    ],
    "market_new_days": [7, "「新盘口」视图：Gamma createdAt 在最近 N 天内上架的市场视为新盘口"],
    "market_new_min_liquidity_usd": ["500", "「新盘口」视图最低流动性 USD（新盘口成交量通常很低，改用流动性做底线，不设成交量门槛）"],
    "market_new_refresh_limit": [60, "刷新「新盘口」时从 Gamma 按 createdAt 倒序拉取并入库的市场数上限"],
    "scan_max_markets": [50, "单次扫描最多处理的市场数量"],
    "scan_default_size": [50, "扫描按假设买入股数 S 计算 VWAP 与深度"],
    "scan_max_spread": ["0.05", "硬过滤：盘口价差上限"],
    "scan_min_depth": ["100", "硬过滤：卖盘可成交深度下限（股数）"],
    "scan_min_hours": [6, "硬过滤：距结算最少小时数"],
    "scan_max_days": [30, "硬过滤：距结算最多天数"],
    "scan_min_rules_clarity": ["0.30", "硬过滤：规则清晰度下限"],
    "scan_default_rules_clarity": ["0.50", "无预测/规则评分时的默认规则清晰度"],
    "scan_min_net_edge": ["0.05", "硬过滤：扣费后净 Edge 下限"],
    "scan_min_probability": ["0.015", "硬过滤：模型概率低于该值（<1.5%）不进入候选（空间不够覆盖手续费）"],
    "scan_max_probability": ["0.985", "硬过滤：模型概率高于该值（>98.5%）不进入候选（空间不够覆盖手续费）"],
    "scan_edge_full_score": ["0.20", "评分归一化：净 Edge 满分对应值"],
    "scan_depth_full_score": ["500", "评分归一化：深度满分对应股数"],
    "scan_roi_full_score": ["0.20", "评分归一化：预期 ROI 满分对应值"],
    "scan_max_slippage": ["0.05", "卖出口径滑点上限（exit_difficulty 归一分母）"],
    "scan_weights_json": [
        {"net_edge": "0.30", "spread": "0.10", "liquidity": "0.15",
         "time_to_resolution": "0.10", "rules_clarity": "0.10",
         "capital_efficiency": "0.15", "exit_difficulty": "0.10"},
        "扫描综合评分权重（全部因子权重，可配置）",
    ],
    "scan_daily_llm_limit": [5, "扫描每日自动 LLM 初筛调用上限"],
    # ---- AI 自动交易（Phase 6 首版 PAPER 波段退出） ----
    "ai_candidates_per_cycle": [3, "AI 交易每轮最多让模型评估的市场数"],
    "ai_min_order_usd": ["1", "AI 交易单笔最低买入金额（USD）；仍需同时满足市场最小股数"],
    "ai_exit_watch_enabled": [False, "后台检查 AI 模拟仓退出，不调用模型、不动真钱"],
    "ai_exit_watch_interval_sec": [30, "AI 模拟仓退出检查间隔（秒，重启后生效）"],
    "ai_max_order_usd": ["5", "AI 交易单笔最大资金占用（USD）"],
    "ai_max_market_usd": ["6", "AI 交易单市场最大资金占用（USD）"],
    "ai_max_event_usd": ["8", "AI 交易单事件最大资金占用（USD，防同事件子选项相关集中）"],
    "ai_min_target_edge": ["0.05", "AI 交易计划目标退出价扣双边费用后每股最小净空间"],
    "ai_max_deadline_hours": [720, "AI 交易计划允许的最晚退出小时数上限"],
    "ai_web_search_enabled": [True, "AI 交易判断前是否调用 DeepSeek Search API（每次评估硬上限 1 次，按成功请求计费约 0.0054 元/次）"],
    "ai_web_search_count": [5, "每次联网搜索返回的结果条数（1-10；注入模型的 search_results，条数影响 token）"],
    # ---- 策略实验室 / 回测（Phase 4 / LAB-01~08） ----
    "strategy_min_edge": ["0.05", "ai_probability_edge 策略最小净 Edge"],
    "backtest_initial_capital": ["1000", "回测初始资金（用于权益曲线回撤）"],
    "backtest_size": ["10", "回测每笔股数"],
    "min_backtest_trades": [5, "回测最少样本数（不足标 INSUFFICIENT_SAMPLE）"],
    "backtest_slippage_model_json": [
        {"spread_per_share": "0.01", "depth_impact_per_100": "0.005"},
        "历史盘口缺失时的保守滑点模型参数",
    ],
    # ---- 条件单 / 提醒 / 健康检查（Phase 5 / AUT-01~07） ----
    "conditional_check_interval_sec": [5, "本地条件单检查周期（秒）"],
    "conditional_retry_cooldown_sec": [30, "条件单未成交后重试冷却（秒）"],
    "daily_summary_hour_utc": [1, "每日摘要 UTC 小时（1 = 北京 09:00）"],
    "daily_summary_minute_utc": [0, "每日摘要 UTC 分钟"],
    "scheduler_failure_alert_threshold": [3, "调度任务连续失败告警阈值"],
    "heartbeat_alert_sec": [60, "心跳缺失超过该秒数告警"],
    # ---- 标题中文化（LLM 翻译，缓存到 markets.question_zh） ----
    "auto_translate_enabled": [True, "后台自动把英文市场标题翻译为中文"],
    "translate_batch_size": [20, "每次翻译/后台任务批量处理的市场数量"],
    # ---- 存档 ----
    "archive_top_markets": [20, "存档任务抓取的热门市场数量"],
    "archive_book_tokens": [10, "每次存档抓取盘口快照的 token 数量"],
    # ---- 数据保留期与备份（03 §2.8） ----
    "retention_days": [30, "行情/盘口快照保留天数（market_snapshots、orderbook_snapshots）；0 = 不清理"],
    "job_runs_retention_days": [30, "调度记录（job_runs）保留天数；0 = 不清理"],
    "job_runs_failed_retention_days": [90, "失败调度记录保留天数（排障依据，比成功记录留得久）；0 = 不清理"],
    "backup_enabled": [True, "每日数据库备份开关"],
    "backup_keep_count": [7, "保留的备份份数（超出按时间从旧到新删除）"],
    "backup_hour_utc": [19, "每日备份 UTC 小时（19 = 北京次日 03:00，避开交易时段）"],
    "backup_minute_utc": [0, "每日备份 UTC 分钟"],
    # ---- 下单前检查清单 TRD-15（09 §10） ----
    "checklist_enabled": [True, "下单前检查清单提示开关"],
    "checklist_blocking": [False, "清单违规是否拦截（默认只提示）"],
    "checklist_min_price": ["0.15", "偏好区间下限"],
    "checklist_max_price": ["0.85", "偏好区间上限"],
    "checklist_avoid_new_above": ["0.90", "高于此价格不建议开新仓"],
    "checklist_min_edge_points": ["0.05", "估计胜率需高于价格+费用至少 N 点"],
}

BOOL_KEYS = {
    "auto_execute_enabled",
    "protective_order_enabled",
    "paper_resting_auto_fill",
    "checklist_enabled",
    "checklist_blocking",
    "auto_translate_enabled",
    "ai_exit_watch_enabled",
    "ai_web_search_enabled",
    "prediction_web_search_enabled",
    "backup_enabled",
}
INT_KEYS = {
    "consecutive_failure_limit",
    "reconcile_interval_sec",
    "reconcile_max_age_sec",
    "book_staleness_sec",
    "conditional_max_attempts",
    "paper_book_max_age_sec",
    "archive_top_markets",
    "archive_book_tokens",
    "translate_batch_size",
    "live_account_cache_sec",
    "expiry_remind_hours",
    "calendar_days",
    "prediction_daily_budget",
    "scoreboard_min_sample",
    "min_bin_n",
    "calibration_min_sample",
    "min_closed_trades",
    "min_observation_days",
    "consensus_window",
    "min_wallets_consensus",
    "follow_delay_sec",
    "watchlist_stale_days",
    "watchlist_low_weight_days",
    "watchlist_remove_days",
    "smart_money_max_pages",
    "backtest_fee_rate",
    "market_refresh_default_limit",
    "market_list_limit",
    "market_new_days",
    "market_new_refresh_limit",
    "scan_max_markets",
    "scan_default_size",
    "scan_min_hours",
    "scan_max_days",
    "scan_daily_llm_limit",
    "ai_candidates_per_cycle",
    "ai_exit_watch_interval_sec",
    "ai_max_deadline_hours",
    "ai_web_search_count",
    "prediction_web_search_count",
    "min_backtest_trades",
    "conditional_check_interval_sec",
    "conditional_retry_cooldown_sec",
    "daily_summary_hour_utc",
    "daily_summary_minute_utc",
    "scheduler_failure_alert_threshold",
    "heartbeat_alert_sec",
    "retention_days",
    "job_runs_retention_days",
    "job_runs_failed_retention_days",
    "backup_keep_count",
    "backup_hour_utc",
    "backup_minute_utc",
}


class ConfigService:
    def __init__(self, session: Session, clock: Clock | None = None) -> None:
        self.session = session
        self.clock = clock or SystemClock()

    def ensure_defaults(self) -> None:
        """补齐缺失配置键，并把库内过期说明同步为代码里的现行说明。

        `description` 是配置项文档而非用户数据（前端标签另有硬编码，不读它），所以
        代码改了文案后已存在的行也要跟着更新，否则查库会被旧说明误导。
        只更新说明，**绝不改写用户设置过的值**，也不写 app_config_history。
        """
        ts = now_iso(self.clock)
        rows = {r.key: r for r in self.session.scalars(select(AppConfig)).all()}
        for key, (value, desc) in DEFAULT_CONFIG.items():
            row = rows.get(key)
            if row is None:
                self.session.add(
                    AppConfig(key=key, value_json=json.dumps(value, ensure_ascii=False),
                              description=desc, updated_at=ts)
                )
            elif row.description != desc:
                row.description = desc
        self.session.flush()

    def get_raw(self, key: str) -> Any:
        row = self.session.get(AppConfig, key)
        if row is None:
            if key in DEFAULT_CONFIG:
                return DEFAULT_CONFIG[key][0]
            raise KeyError(f"unknown config key: {key}")
        return json.loads(row.value_json)

    def get_decimal(self, key: str) -> Decimal:
        return D(str(self.get_raw(key)))

    def get_bool(self, key: str) -> bool:
        val = self.get_raw(key)
        return bool(val)

    def get_int(self, key: str) -> int:
        return int(self.get_raw(key))

    def get_str(self, key: str) -> str:
        return str(self.get_raw(key))

    def all_public(self) -> dict[str, Any]:
        rows = {r.key: json.loads(r.value_json) for r in self.session.scalars(select(AppConfig)).all()}
        for key, (val, _) in DEFAULT_CONFIG.items():
            rows.setdefault(key, val)
        return rows

    def set(self, key: str, value: Any, changed_by: str) -> None:
        if key not in DEFAULT_CONFIG:
            raise KeyError(f"unknown config key: {key}")
        ts = now_iso(self.clock)
        row = self.session.get(AppConfig, key)
        old_json = row.value_json if row else None
        new_json = json.dumps(value, ensure_ascii=False)
        if row is None:
            self.session.add(AppConfig(key=key, value_json=new_json,
                                       description=DEFAULT_CONFIG[key][1], updated_at=ts))
        else:
            row.value_json = new_json
            row.updated_at = ts
        self.session.add(
            AppConfigHistory(
                key=key, old_value_json=old_json, new_value_json=new_json,
                changed_by=changed_by, changed_at=ts, created_at=ts,
            )
        )
        self.session.flush()
