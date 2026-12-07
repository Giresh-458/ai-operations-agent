"""Hold sensitive task parameters while a task waits for approval.

Revision ID: 20261206_0002
Revises: 20261015_0001
Create Date: 2026-12-06
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261206_0002"
down_revision = "20261015_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if inspect(op.get_bind()).has_table("task_sensitive_values"):
        return
    op.create_table(
        "task_sensitive_values",
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("tasks.id"), primary_key=True),
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("task_sensitive_values")
