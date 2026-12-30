"""add markets.question_zh

Revision ID: a1b2c3d4e5f6
Revises: 64e453bbfab0
Create Date: 2026-12-19
"""
from alembic import op
import sqlalchemy as sa

revision = "a1b2c3d4e5f6"
down_revision = "64e453bbfab0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("markets") as batch:
        batch.add_column(sa.Column("question_zh", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("markets") as batch:
        batch.drop_column("question_zh")
