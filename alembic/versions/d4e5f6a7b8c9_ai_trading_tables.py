"""add AI trading account / plans / decisions tables (Phase 6)

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-12-20
"""
from alembic import op
import sqlalchemy as sa

revision = "d4e5f6a7b8c9"
down_revision = "c3d4e5f6a7b8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ai_trade_accounts",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("strategy_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("book_id", sa.Text(), sa.ForeignKey("trading_books.id"), nullable=False),
        sa.Column("budget_cap", sa.Text(), nullable=False),
        sa.Column("max_loss_cap", sa.Text(), nullable=False),
        sa.Column("authorized_at", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.Text(), nullable=False),
        sa.Column("config_json", sa.Text()),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("mode IN ('PAPER','SHADOW','LIVE')", name="ck_ai_account_mode"),
    )
    op.create_index("ix_ai_account_status", "ai_trade_accounts", ["status"])
    op.create_table(
        "ai_trade_plans",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("account_id", sa.Text(), sa.ForeignKey("ai_trade_accounts.id"), nullable=False),
        sa.Column("market_id", sa.Text(), nullable=False),
        sa.Column("token_id", sa.Text()),
        sa.Column("outcome", sa.Text()),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("limit_price", sa.Text()),
        sa.Column("size", sa.Text()),
        sa.Column("entry_price", sa.Text()),
        sa.Column("target_price", sa.Text()),
        sa.Column("stop_loss", sa.Text()),
        sa.Column("deadline_utc", sa.Text()),
        sa.Column("fair_low", sa.Text()),
        sa.Column("fair_high", sa.Text()),
        sa.Column("invalidation_text", sa.Text()),
        sa.Column("reason_text", sa.Text()),
        sa.Column("confidence", sa.Text()),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("reject_reasons_json", sa.Text()),
        sa.Column("plan_json", sa.Text()),
        sa.Column("model_provider", sa.Text()),
        sa.Column("model_name", sa.Text()),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("executed_at", sa.Text()),
        sa.Column("closed_at", sa.Text()),
    )
    op.create_index("ix_ai_plan_account_created", "ai_trade_plans", ["account_id", "created_at"])
    op.create_index("ix_ai_plan_status", "ai_trade_plans", ["status"])
    op.create_table(
        "ai_trade_decisions",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("account_id", sa.Text(), sa.ForeignKey("ai_trade_accounts.id"), nullable=False),
        sa.Column("ts", sa.Text(), nullable=False),
        sa.Column("decision_type", sa.Text(), nullable=False),
        sa.Column("market_id", sa.Text()),
        sa.Column("token_id", sa.Text()),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("details_json", sa.Text()),
        sa.Column("created_at", sa.Text(), nullable=False),
    )
    op.create_index("ix_ai_decision_account_ts", "ai_trade_decisions", ["account_id", "ts"])
    op.create_index("ix_ai_decision_type", "ai_trade_decisions", ["decision_type"])


def downgrade() -> None:
    op.drop_index("ix_ai_decision_type", table_name="ai_trade_decisions")
    op.drop_index("ix_ai_decision_account_ts", table_name="ai_trade_decisions")
    op.drop_table("ai_trade_decisions")
    op.drop_index("ix_ai_plan_status", table_name="ai_trade_plans")
    op.drop_index("ix_ai_plan_account_created", table_name="ai_trade_plans")
    op.drop_table("ai_trade_plans")
    op.drop_index("ix_ai_account_status", table_name="ai_trade_accounts")
    op.drop_table("ai_trade_accounts")
