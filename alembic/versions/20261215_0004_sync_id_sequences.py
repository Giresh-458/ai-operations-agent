"""Resynchronise PostgreSQL id sequences with existing rows.

Demo rows are inserted with explicit ids (for example notifications 1 and 2).
Unless the sequence is advanced afterwards, the next application insert is
handed id 1 again and fails with an IntegrityError. ``scripts/seed_database.py``
already advances the sequences, but databases seeded any other way (or before
that step existed) were left behind. This migration repairs them once and is
safe to run on a database that is already in sync.

It does nothing on SQLite, which derives the next id from the table itself.

Revision ID: 20261215_0004
Revises: 20261207_0003
Create Date: 2026-12-15
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect

revision = "20261215_0004"
down_revision = "20261207_0003"
branch_labels = None
depends_on = None

# Fixed, trusted table names (never user input), so interpolation below is safe.
_TABLES = (
    "customers",
    "orders",
    "support_tickets",
    "notifications",
    "tasks",
    "audit_logs",
    "knowledge_articles",
)


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    inspector = inspect(bind)
    for table in _TABLES:
        if not inspector.has_table(table):
            continue
        # setval(NULL, ...) is a no-op, so a table without a serial id is skipped.
        bind.execute(sa.text(
            f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
            f"COALESCE((SELECT MAX(id) FROM {table}), 1), "
            f"EXISTS (SELECT 1 FROM {table}))"
        ))


def downgrade() -> None:
    # Moving a sequence forward is harmless; there is nothing to undo.
    pass
