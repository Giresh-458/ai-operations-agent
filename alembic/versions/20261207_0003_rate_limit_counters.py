"""Shared rate-limit counters.

Revision ID: 20261207_0003
Revises: 20261206_0002
Create Date: 2026-12-07
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261207_0003"
down_revision = "20261206_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if inspect(op.get_bind()).has_table("rate_limit_counters"):
        return
    op.create_table(
        "rate_limit_counters",
        sa.Column("identity", sa.String(64), primary_key=True),
        sa.Column("bucket", sa.String(32), primary_key=True),
        sa.Column("window_start", sa.BigInteger(), primary_key=True),
        sa.Column("count", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("rate_limit_counters")
