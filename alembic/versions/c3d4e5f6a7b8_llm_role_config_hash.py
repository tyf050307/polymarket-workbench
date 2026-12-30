"""add role/config_hash to predictions and llm_usage_log (Phase 2)

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
Create Date: 2026-12-19
"""
from alembic import op
import sqlalchemy as sa

revision = "c3d4e5f6a7b8"
down_revision = "b2c3d4e5f6a7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("predictions") as batch:
        batch.add_column(sa.Column("role", sa.Text(), nullable=True))
        batch.add_column(sa.Column("config_hash", sa.Text(), nullable=True))
    with op.batch_alter_table("llm_usage_log") as batch:
        batch.add_column(sa.Column("role", sa.Text(), nullable=True))
        batch.add_column(sa.Column("config_hash", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("predictions") as batch:
        batch.drop_column("config_hash")
        batch.drop_column("role")
    with op.batch_alter_table("llm_usage_log") as batch:
        batch.drop_column("config_hash")
        batch.drop_column("role")
