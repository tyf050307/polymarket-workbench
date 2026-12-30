"""为工作台可清理记录增加隐藏时间，保留账本和去重键。"""
from alembic import op
import sqlalchemy as sa

revision = "e5f6a7b8c9d0"
down_revision = "d4e5f6a7b8c9"
branch_labels = None
depends_on = None

TABLES = ("alerts", "ai_trade_plans", "ai_trade_decisions")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column("hidden_at", sa.Text(), nullable=True))


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_column(table, "hidden_at")
