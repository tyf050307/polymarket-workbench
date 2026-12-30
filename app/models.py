"""SQLAlchemy 2 ORM 模型（口径见 03_DATABASE_SCHEMA.md）。

约定：主键 TEXT（UUID4）；时间 UTC ISO TEXT；金额/价格/股数 TEXT 十进制字符串；
布尔 INTEGER 0/1；枚举 TEXT + CHECK。禁止 REAL 存资金数据。
"""
from __future__ import annotations

import uuid

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def new_id() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


def _pk() -> Mapped[str]:
    return mapped_column(Text, primary_key=True, default=new_id)


class AppConfig(Base):
    __tablename__ = "app_config"
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value_json: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)


class AppConfigHistory(Base):
    __tablename__ = "app_config_history"
    id: Mapped[str] = _pk()
    key: Mapped[str] = mapped_column(Text, nullable=False)
    old_value_json: Mapped[str | None] = mapped_column(Text)
    new_value_json: Mapped[str | None] = mapped_column(Text)
    changed_by: Mapped[str] = mapped_column(Text, nullable=False)
    changed_at: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[str] = _pk()
    ts: Mapped[str] = mapped_column(Text, nullable=False)
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    entity_type: Mapped[str | None] = mapped_column(Text)
    entity_id: Mapped[str | None] = mapped_column(Text)
    details_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (Index("ix_audit_entity", "entity_type", "entity_id"), Index("ix_audit_ts", "ts"))


class JobRun(Base):
    __tablename__ = "job_runs"
    id: Mapped[str] = _pk()
    job_name: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[str] = mapped_column(Text, nullable=False)
    finished_at: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    stats_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        CheckConstraint("status IN ('RUNNING','SUCCESS','FAILED')", name="ck_job_status"),
        Index("ix_job_runs_name_started", "job_name", "started_at"),
    )


class TradingBook(Base):
    __tablename__ = "trading_books"
    id: Mapped[str] = _pk()
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    strategy_id: Mapped[str | None] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    initial_capital: Mapped[str | None] = mapped_column(Text)
    base_currency: Mapped[str] = mapped_column(Text, nullable=False, default="USDC")
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    __table_args__ = (CheckConstraint("mode IN ('READ_ONLY','PAPER','LIVE')", name="ck_book_mode"),)


class SchedulerLock(Base):
    __tablename__ = "scheduler_lock"
    lock_name: Mapped[str] = mapped_column(Text, primary_key=True)
    owner_id: Mapped[str] = mapped_column(Text, nullable=False)
    acquired_at: Mapped[str] = mapped_column(Text, nullable=False)
    heartbeat_at: Mapped[str] = mapped_column(Text, nullable=False)


class LlmUsageLog(Base):
    __tablename__ = "llm_usage_log"
    id: Mapped[str] = _pk()
    ts: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    model_name: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str | None] = mapped_column(Text)
    config_hash: Mapped[str | None] = mapped_column(Text)
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    market_id: Mapped[str | None] = mapped_column(Text)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    cached_input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    search_requests: Mapped[int | None] = mapped_column(Integer)
    estimated_cost: Mapped[str] = mapped_column(Text, nullable=False, default="0")
    currency: Mapped[str] = mapped_column(Text, nullable=False, default="CNY")
    cost_source: Mapped[str] = mapped_column(Text, nullable=False, default="PRICING_TABLE")
    pricing_version: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        CheckConstraint("purpose IN ('SCAN','PREDICTION','RULE_READ','NEWS','OTHER')", name="ck_llm_purpose"),
        CheckConstraint("cost_source IN ('PRICING_TABLE','API_REPORT')", name="ck_llm_cost_source"),
        CheckConstraint("status IN ('SUCCESS','ERROR')", name="ck_llm_status"),
        Index("ix_llm_ts", "ts"),
        Index("ix_llm_provider_model_ts", "provider", "model_name", "ts"),
        Index("ix_llm_market", "market_id"),
    )


class CostEntry(Base):
    __tablename__ = "cost_entries"
    id: Mapped[str] = _pk()
    ts: Mapped[str] = mapped_column(Text, nullable=False)
    book_id: Mapped[str | None] = mapped_column(Text, ForeignKey("trading_books.id"))
    category: Mapped[str] = mapped_column(Text, nullable=False)
    amount: Mapped[str] = mapped_column(Text, nullable=False)
    currency: Mapped[str] = mapped_column(Text, nullable=False, default="USDC")
    ref_type: Mapped[str | None] = mapped_column(Text)
    ref_id: Mapped[str | None] = mapped_column(Text)
    details_json: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        CheckConstraint(
            "category IN ('TRADE_FEE','CHAIN_GAS','ONRAMP','OFFRAMP','SEARCH_API','LLM_API','OTHER')",
            name="ck_cost_category",
        ),
        CheckConstraint("source IN ('ACTUAL','DOCUMENTED','ESTIMATED')", name="ck_cost_source"),
        Index("ix_cost_book_ts", "book_id", "ts"),
        Index("ix_cost_cat_ts", "category", "ts"),
        Index("ix_cost_ref", "ref_type", "ref_id"),
    )


class Account(Base):
    __tablename__ = "accounts"
    id: Mapped[str] = _pk()
    address: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    account_type: Mapped[str] = mapped_column(Text, nullable=False)
    signature_type: Mapped[int | None] = mapped_column(Integer)
    funder_address: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)


class Market(Base):
    __tablename__ = "markets"
    id: Mapped[str] = mapped_column(Text, primary_key=True)  # condition_id
    event_id: Mapped[str | None] = mapped_column(Text)
    slug: Mapped[str | None] = mapped_column(Text)
    question: Mapped[str | None] = mapped_column(Text)
    question_zh: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(Text)
    neg_risk: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tick_size: Mapped[str | None] = mapped_column(Text)
    min_order_size: Mapped[str | None] = mapped_column(Text)
    end_date_utc: Mapped[str | None] = mapped_column(Text)
    rules_text: Mapped[str | None] = mapped_column(Text)
    resolution_source: Mapped[str | None] = mapped_column(Text)
    fees_enabled: Mapped[int | None] = mapped_column(Integer)
    fee_rate: Mapped[str | None] = mapped_column(Text)
    fee_type: Mapped[str | None] = mapped_column(Text)
    fee_schedule_json: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="UNKNOWN")
    resolved_outcome: Mapped[str | None] = mapped_column(Text)
    is_archived: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    raw_json: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        CheckConstraint("status IN ('OPEN','CLOSED','RESOLVED','UNKNOWN')", name="ck_market_status"),
        Index("ix_markets_status", "status"),
        Index("ix_markets_end", "end_date_utc"),
        Index("ix_markets_event", "event_id"),
        Index("ix_markets_category", "category"),
    )


class MarketToken(Base):
    __tablename__ = "market_tokens"
    token_id: Mapped[str] = mapped_column(Text, primary_key=True)
    market_id: Mapped[str] = mapped_column(Text, ForeignKey("markets.id"), nullable=False)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    outcome_index: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        CheckConstraint("outcome IN ('YES','NO')", name="ck_token_outcome"),
        Index("ix_tokens_market", "market_id"),
    )


class Order(Base):
    __tablename__ = "orders"
    id: Mapped[str] = _pk()
    client_order_id: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    exchange_order_id: Mapped[str | None] = mapped_column(Text, unique=True)
    local_order_hash: Mapped[str | None] = mapped_column(Text)
    book_id: Mapped[str] = mapped_column(Text, ForeignKey("trading_books.id"), nullable=False)
    market_id: Mapped[str] = mapped_column(Text, ForeignKey("markets.id"), nullable=False)
    token_id: Mapped[str] = mapped_column(Text, ForeignKey("market_tokens.token_id"), nullable=False)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    order_type: Mapped[str] = mapped_column(Text, nullable=False)
    price: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[str] = mapped_column(Text, nullable=False)
    filled_size: Mapped[str] = mapped_column(Text, nullable=False, default="0")
    avg_fill_price: Mapped[str | None] = mapped_column(Text)
    fee_paid: Mapped[str] = mapped_column(Text, nullable=False, default="0")
    expiration_utc: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False, default="APP")
    simulated: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    submitted_at: Mapped[str | None] = mapped_column(Text)
    last_error: Mapped[str | None] = mapped_column(Text)
    raw_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        UniqueConstraint("client_order_id", name="uq_orders_client_order_id"),
        UniqueConstraint("exchange_order_id", name="uq_orders_exchange_order_id"),
        CheckConstraint("side IN ('BUY','SELL')", name="ck_order_side"),
        CheckConstraint("order_type IN ('GTC','GTD','FOK','FAK')", name="ck_order_type"),
        CheckConstraint("source IN ('APP','WEB_EXTERNAL','SYSTEM')", name="ck_order_source"),
        Index("ix_orders_status", "status"),
        Index("ix_orders_market", "market_id"),
        Index("ix_orders_token", "token_id"),
        Index("ix_orders_created", "created_at"),
    )


class OrderEvent(Base):
    __tablename__ = "order_events"
    id: Mapped[str] = _pk()
    order_id: Mapped[str] = mapped_column(Text, ForeignKey("orders.id"), nullable=False)
    from_status: Mapped[str | None] = mapped_column(Text)
    to_status: Mapped[str] = mapped_column(Text, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    exchange_payload_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (Index("ix_order_events_order_created", "order_id", "created_at"),)


class Trade(Base):
    __tablename__ = "trades"
    id: Mapped[str] = _pk()
    exchange_trade_id: Mapped[str | None] = mapped_column(Text, unique=True)
    order_id: Mapped[str | None] = mapped_column(Text, ForeignKey("orders.id"))
    book_id: Mapped[str] = mapped_column(Text, ForeignKey("trading_books.id"), nullable=False)
    market_id: Mapped[str] = mapped_column(Text, ForeignKey("markets.id"), nullable=False)
    token_id: Mapped[str] = mapped_column(Text, ForeignKey("market_tokens.token_id"), nullable=False)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    price: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[str] = mapped_column(Text, nullable=False)
    fee: Mapped[str] = mapped_column(Text, nullable=False)
    fee_asset: Mapped[str | None] = mapped_column(Text)
    liquidity_role: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False, default="APP")
    simulated: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    traded_at: Mapped[str] = mapped_column(Text, nullable=False)
    raw_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        CheckConstraint("side IN ('BUY','SELL')", name="ck_trade_side"),
        CheckConstraint("liquidity_role IN ('TAKER','MAKER','UNKNOWN')", name="ck_trade_role"),
        CheckConstraint("source IN ('APP','WEB_EXTERNAL','SYSTEM')", name="ck_trade_source"),
        Index("ix_trades_market_traded", "market_id", "traded_at"),
        Index("ix_trades_token_traded", "token_id", "traded_at"),
        Index("ix_trades_order", "order_id"),
    )


class PositionLot(Base):
    __tablename__ = "position_lots"
    id: Mapped[str] = _pk()
    book_id: Mapped[str] = mapped_column(Text, ForeignKey("trading_books.id"), nullable=False)
    token_id: Mapped[str] = mapped_column(Text, ForeignKey("market_tokens.token_id"), nullable=False)
    open_trade_id: Mapped[str] = mapped_column(Text, ForeignKey("trades.id"), nullable=False)
    qty_opened: Mapped[str] = mapped_column(Text, nullable=False)
    qty_remaining: Mapped[str] = mapped_column(Text, nullable=False)
    unit_cost: Mapped[str] = mapped_column(Text, nullable=False)
    opened_at: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (Index("ix_lots_book_token_opened", "book_id", "token_id", "opened_at"),)


class Position(Base):
    __tablename__ = "positions"
    book_id: Mapped[str] = mapped_column(Text, ForeignKey("trading_books.id"), primary_key=True)
    token_id: Mapped[str] = mapped_column(Text, ForeignKey("market_tokens.token_id"), primary_key=True)
    market_id: Mapped[str] = mapped_column(Text, ForeignKey("markets.id"), nullable=False)
    outcome: Mapped[str] = mapped_column(Text, nullable=False)
    qty: Mapped[str] = mapped_column(Text, nullable=False, default="0")
    avg_cost: Mapped[str | None] = mapped_column(Text)
    cost_basis_total: Mapped[str] = mapped_column(Text, nullable=False, default="0")
    market_price: Mapped[str | None] = mapped_column(Text)
    unrealized_pnl: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)


class RealizedTrade(Base):
    __tablename__ = "realized_trades"
    id: Mapped[str] = _pk()
    book_id: Mapped[str] = mapped_column(Text, ForeignKey("trading_books.id"), nullable=False)
    token_id: Mapped[str] = mapped_column(Text, ForeignKey("market_tokens.token_id"), nullable=False)
    open_lot_id: Mapped[str] = mapped_column(Text, ForeignKey("position_lots.id"), nullable=False)
    close_trade_id: Mapped[str | None] = mapped_column(Text, ForeignKey("trades.id"))
    qty: Mapped[str] = mapped_column(Text, nullable=False)
    proceeds: Mapped[str] = mapped_column(Text, nullable=False)
    cost_basis: Mapped[str] = mapped_column(Text, nullable=False)
    close_fee: Mapped[str] = mapped_column(Text, nullable=False, default="0")
    realized_pnl: Mapped[str] = mapped_column(Text, nullable=False)
    close_type: Mapped[str] = mapped_column(Text, nullable=False)
    closed_at: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        CheckConstraint("close_type IN ('SELL','RESOLUTION','REDEEM')", name="ck_realized_close_type"),
        Index("ix_realized_book_closed", "book_id", "closed_at"),
        Index("ix_realized_token", "token_id"),
    )


class CashLedger(Base):
    __tablename__ = "cash_ledger"
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    id: Mapped[str] = _pk()
    book_id: Mapped[str] = mapped_column(Text, ForeignKey("trading_books.id"), nullable=False)
    entry_type: Mapped[str] = mapped_column(Text, nullable=False)
    amount: Mapped[str] = mapped_column(Text, nullable=False)
    balance_after: Mapped[str] = mapped_column(Text, nullable=False)
    ref_type: Mapped[str | None] = mapped_column(Text)
    ref_id: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        UniqueConstraint("book_id", "seq", name="uq_ledger_book_seq"),
        CheckConstraint(
            "entry_type IN ('INITIAL_CAPITAL','BUY_PRINCIPAL','BUY_FEE','SELL_PROCEEDS','SELL_FEE',"
            "'SETTLEMENT_PAYOUT','REDEEM_PAYOUT','REDEEM_FEE','FEE_REFUND','ADJUSTMENT')",
            name="ck_ledger_entry_type",
        ),
        Index("ix_ledger_book_seq", "book_id", "seq"),
        Index("ix_ledger_ref", "ref_type", "ref_id"),
    )


class Redemption(Base):
    __tablename__ = "redemptions"
    id: Mapped[str] = _pk()
    account_id: Mapped[str | None] = mapped_column(Text, ForeignKey("accounts.id"))
    market_id: Mapped[str] = mapped_column(Text, ForeignKey("markets.id"), nullable=False)
    token_id: Mapped[str] = mapped_column(Text, ForeignKey("market_tokens.token_id"), nullable=False)
    qty: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    tx_hash: Mapped[str | None] = mapped_column(Text)
    amount_received: Mapped[str | None] = mapped_column(Text)
    detected_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)
    raw_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        CheckConstraint("status IN ('DETECTED','REDEEMABLE','SUBMITTED','CONFIRMED','FAILED')", name="ck_redemption_status"),
    )


class ConditionalOrder(Base):
    __tablename__ = "conditional_orders"
    id: Mapped[str] = _pk()
    book_id: Mapped[str] = mapped_column(Text, ForeignKey("trading_books.id"), nullable=False)
    market_id: Mapped[str] = mapped_column(Text, ForeignKey("markets.id"), nullable=False)
    token_id: Mapped[str] = mapped_column(Text, ForeignKey("market_tokens.token_id"), nullable=False)
    type: Mapped[str] = mapped_column(Text, nullable=False)
    trigger_price: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[str] = mapped_column(Text, nullable=False)
    slippage_cap: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    triggered_at: Mapped[str | None] = mapped_column(Text)
    linked_order_id: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        CheckConstraint("type IN ('TAKE_PROFIT','STOP_LOSS')", name="ck_cond_type"),
        CheckConstraint("status IN ('ACTIVE','TRIGGERED','COMPLETED','CANCELED','EXPIRED','FAILED')", name="ck_cond_status"),
    )


class Prediction(Base):
    __tablename__ = "predictions"
    id: Mapped[str] = _pk()
    market_id: Mapped[str] = mapped_column(Text, ForeignKey("markets.id"), nullable=False)
    outcome_side: Mapped[str] = mapped_column(Text, nullable=False)
    prediction_type: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str] = mapped_column(Text, nullable=False)
    model_name: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str | None] = mapped_column(Text)
    config_hash: Mapped[str | None] = mapped_column(Text)
    prompt_version: Mapped[str] = mapped_column(Text, nullable=False)
    probability_yes: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[str] = mapped_column(Text, nullable=False)
    rationale: Mapped[str | None] = mapped_column(Text)
    sources_json: Mapped[str | None] = mapped_column(Text)
    rule_ambiguity_json: Mapped[str | None] = mapped_column(Text)
    payload_json: Mapped[str | None] = mapped_column(Text)
    market_price_at_prediction: Mapped[str | None] = mapped_column(Text)
    resolves_at: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="PENDING")
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        CheckConstraint("outcome_side IN ('YES','NO')", name="ck_pred_side"),
        CheckConstraint("confidence IN ('HIGH','MEDIUM','LOW')", name="ck_pred_conf"),
        CheckConstraint("status IN ('PENDING','SCORED','VOID')", name="ck_pred_status"),
        Index("ix_pred_market_created", "market_id", "created_at"),
        Index("ix_pred_status", "status"),
        Index("ix_pred_model", "provider", "model_name"),
    )


class PredictionScore(Base):
    __tablename__ = "prediction_scores"
    prediction_id: Mapped[str] = mapped_column(Text, ForeignKey("predictions.id"), primary_key=True)
    resolved_outcome: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome_source: Mapped[str | None] = mapped_column(Text)
    brier: Mapped[str] = mapped_column(Text, nullable=False)
    log_loss: Mapped[str] = mapped_column(Text, nullable=False)
    scored_at: Mapped[str] = mapped_column(Text, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)


class Wallet(Base):
    __tablename__ = "wallets"
    address: Mapped[str] = mapped_column(Text, primary_key=True)
    first_seen_at: Mapped[str] = mapped_column(Text, nullable=False)
    last_seen_at: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(Text, nullable=False)
    is_candidate: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)


class WalletTrade(Base):
    __tablename__ = "wallet_trades"
    id: Mapped[str] = _pk()
    wallet_address: Mapped[str] = mapped_column(Text, ForeignKey("wallets.address"), nullable=False)
    source_trade_id: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    market_id: Mapped[str | None] = mapped_column(Text)
    event_id: Mapped[str | None] = mapped_column(Text)
    token_id: Mapped[str | None] = mapped_column(Text)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    price: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[str] = mapped_column(Text, nullable=False)
    notional: Mapped[str] = mapped_column(Text, nullable=False)
    fee: Mapped[str | None] = mapped_column(Text)
    traded_at: Mapped[str] = mapped_column(Text, nullable=False)
    raw_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        Index("ix_wt_wallet_traded", "wallet_address", "traded_at"),
        Index("ix_wt_market", "market_id"),
    )


class WalletPosition(Base):
    __tablename__ = "wallet_positions"
    wallet_address: Mapped[str] = mapped_column(Text, ForeignKey("wallets.address"), primary_key=True)
    token_id: Mapped[str] = mapped_column(Text, primary_key=True)
    market_id: Mapped[str | None] = mapped_column(Text)
    event_id: Mapped[str | None] = mapped_column(Text)
    qty: Mapped[str] = mapped_column(Text, nullable=False)
    avg_cost: Mapped[str | None] = mapped_column(Text)
    realized_pnl: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    snapshot_at: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)


class WalletProfile(Base):
    __tablename__ = "wallet_profiles"
    address: Mapped[str] = mapped_column(Text, ForeignKey("wallets.address"), primary_key=True)
    computed_at: Mapped[str] = mapped_column(Text, nullable=False)
    sample_status: Mapped[str] = mapped_column(Text, nullable=False)
    data_completeness_json: Mapped[str | None] = mapped_column(Text)
    metrics_json: Mapped[str | None] = mapped_column(Text)
    params_hash: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)


class SmartMoneySignal(Base):
    __tablename__ = "smart_money_signals"
    id: Mapped[str] = _pk()
    signal_type: Mapped[str] = mapped_column(Text, nullable=False)
    wallet_address: Mapped[str | None] = mapped_column(Text)
    market_id: Mapped[str] = mapped_column(Text, nullable=False)
    event_id: Mapped[str | None] = mapped_column(Text)
    token_id: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    details_json: Mapped[str | None] = mapped_column(Text)
    detected_at: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)


class StrategySignal(Base):
    __tablename__ = "strategy_signals"
    id: Mapped[str] = _pk()
    strategy_id: Mapped[str] = mapped_column(Text, nullable=False)
    strategy_version: Mapped[str] = mapped_column(Text, nullable=False)
    book_id: Mapped[str | None] = mapped_column(Text)
    market_id: Mapped[str] = mapped_column(Text, ForeignKey("markets.id"), nullable=False)
    token_id: Mapped[str] = mapped_column(Text, nullable=False)
    side: Mapped[str] = mapped_column(Text, nullable=False)
    signal_time: Mapped[str] = mapped_column(Text, nullable=False)
    ref_price: Mapped[str] = mapped_column(Text, nullable=False)
    model_probability: Mapped[str | None] = mapped_column(Text)
    net_edge: Mapped[str | None] = mapped_column(Text)
    factors_json: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False, default="NEW")
    created_at: Mapped[str] = mapped_column(Text, nullable=False)


class BacktestRun(Base):
    __tablename__ = "backtest_runs"
    id: Mapped[str] = _pk()
    strategy_id: Mapped[str] = mapped_column(Text, nullable=False)
    strategy_version: Mapped[str] = mapped_column(Text, nullable=False)
    params_json: Mapped[str] = mapped_column(Text, nullable=False)
    data_start: Mapped[str | None] = mapped_column(Text)
    data_end: Mapped[str | None] = mapped_column(Text)
    assumptions_json: Mapped[str | None] = mapped_column(Text)
    metrics_json: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    finished_at: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (Index("ix_backtest_strategy_created", "strategy_id", "created_at"),)


class MarketSnapshot(Base):
    __tablename__ = "market_snapshots"
    id: Mapped[str] = _pk()
    market_id: Mapped[str] = mapped_column(Text, ForeignKey("markets.id"), nullable=False)
    token_id: Mapped[str] = mapped_column(Text, nullable=False)
    ts: Mapped[str] = mapped_column(Text, nullable=False)
    best_bid: Mapped[str | None] = mapped_column(Text)
    best_ask: Mapped[str | None] = mapped_column(Text)
    midpoint: Mapped[str | None] = mapped_column(Text)
    last_trade_price: Mapped[str | None] = mapped_column(Text)
    spread: Mapped[str | None] = mapped_column(Text)
    volume_24h: Mapped[str | None] = mapped_column(Text)
    liquidity: Mapped[str | None] = mapped_column(Text)
    raw_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (Index("ix_msnap_token_ts", "token_id", "ts"),)


class OrderbookSnapshot(Base):
    __tablename__ = "orderbook_snapshots"
    id: Mapped[str] = _pk()
    token_id: Mapped[str] = mapped_column(Text, nullable=False)
    ts: Mapped[str] = mapped_column(Text, nullable=False)
    bids_json: Mapped[str] = mapped_column(Text, nullable=False)
    asks_json: Mapped[str] = mapped_column(Text, nullable=False)
    best_bid: Mapped[str | None] = mapped_column(Text)
    best_ask: Mapped[str | None] = mapped_column(Text)
    spread: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (Index("ix_obsnap_token_ts", "token_id", "ts"),)


class RiskEvent(Base):
    __tablename__ = "risk_events"
    id: Mapped[str] = _pk()
    event_type: Mapped[str] = mapped_column(Text, nullable=False)
    severity: Mapped[str] = mapped_column(Text, nullable=False)
    market_id: Mapped[str | None] = mapped_column(Text)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details_json: Mapped[str | None] = mapped_column(Text)
    resolved_at: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        CheckConstraint("severity IN ('INFO','WARN','CRITICAL')", name="ck_risk_severity"),
        Index("ix_risk_created", "created_at"),
        Index("ix_risk_event_type", "event_type"),
    )


class Alert(Base):
    __tablename__ = "alerts"
    id: Mapped[str] = _pk()
    alert_type: Mapped[str] = mapped_column(Text, nullable=False)
    level: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    dedupe_key: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    read_at: Mapped[str | None] = mapped_column(Text)
    hidden_at: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (
        CheckConstraint("level IN ('INFO','WARN','CRITICAL')", name="ck_alert_level"),
    )



class AiTradeAccount(Base):
    """AI 自动交易授权账户（首版只支持 PAPER，独立子账本）。"""
    __tablename__ = "ai_trade_accounts"
    id: Mapped[str] = _pk()
    strategy_id: Mapped[str] = mapped_column(Text, nullable=False, default="value_exit")
    name: Mapped[str] = mapped_column(Text, nullable=False, default="AI 交易")
    mode: Mapped[str] = mapped_column(Text, nullable=False, default="PAPER")
    status: Mapped[str] = mapped_column(Text, nullable=False, default="ACTIVE")
    book_id: Mapped[str] = mapped_column(Text, ForeignKey("trading_books.id"), nullable=False)
    budget_cap: Mapped[str] = mapped_column(Text, nullable=False)
    max_loss_cap: Mapped[str] = mapped_column(Text, nullable=False)
    authorized_at: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[str] = mapped_column(Text, nullable=False)
    config_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (
        CheckConstraint("mode IN ('PAPER','SHADOW','LIVE')", name="ck_ai_account_mode"),
        Index("ix_ai_account_status", "status"),
    )


class AiTradePlan(Base):
    """AI 提交的结构化交易计划（含被风控拒绝的计划，便于事后复盘）。"""
    __tablename__ = "ai_trade_plans"
    id: Mapped[str] = _pk()
    account_id: Mapped[str] = mapped_column(Text, ForeignKey("ai_trade_accounts.id"), nullable=False)
    market_id: Mapped[str] = mapped_column(Text, nullable=False)
    token_id: Mapped[str | None] = mapped_column(Text)
    outcome: Mapped[str | None] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text, nullable=False, default="BUY")
    limit_price: Mapped[str | None] = mapped_column(Text)
    size: Mapped[str | None] = mapped_column(Text)
    entry_price: Mapped[str | None] = mapped_column(Text)
    target_price: Mapped[str | None] = mapped_column(Text)
    stop_loss: Mapped[str | None] = mapped_column(Text)
    deadline_utc: Mapped[str | None] = mapped_column(Text)
    fair_low: Mapped[str | None] = mapped_column(Text)
    fair_high: Mapped[str | None] = mapped_column(Text)
    invalidation_text: Mapped[str | None] = mapped_column(Text)
    reason_text: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    reject_reasons_json: Mapped[str | None] = mapped_column(Text)
    plan_json: Mapped[str | None] = mapped_column(Text)
    model_provider: Mapped[str | None] = mapped_column(Text)
    model_name: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    executed_at: Mapped[str | None] = mapped_column(Text)
    closed_at: Mapped[str | None] = mapped_column(Text)
    hidden_at: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (Index("ix_ai_plan_account_created", "account_id", "created_at"),
                      Index("ix_ai_plan_status", "status"))


class AiTradeDecision(Base):
    """AI 交易决策日志：计划、拒单原因、成交、止盈/止损/到期退出、暂停与过期。"""
    __tablename__ = "ai_trade_decisions"
    id: Mapped[str] = _pk()
    account_id: Mapped[str] = mapped_column(Text, ForeignKey("ai_trade_accounts.id"), nullable=False)
    ts: Mapped[str] = mapped_column(Text, nullable=False)
    decision_type: Mapped[str] = mapped_column(Text, nullable=False)
    market_id: Mapped[str | None] = mapped_column(Text)
    token_id: Mapped[str | None] = mapped_column(Text)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details_json: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[str] = mapped_column(Text, nullable=False)
    hidden_at: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (Index("ix_ai_decision_account_ts", "account_id", "ts"),
                      Index("ix_ai_decision_type", "decision_type"))
