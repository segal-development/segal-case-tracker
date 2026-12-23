"""movements.motivo_reemision: why a movement was re-emitted to the Sysgal feed (S11)

Nullable String(20): "gana_causa" | "pierde_causa" | NULL. Set by
``mark_movement_content_updated`` (the causas sync passes the reason; every other
re-emission resets it to NULL). No backfill: existing rows were emitted without a
reason.

Revision ID: 113
Revises: 112
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "113"
down_revision: str | None = "112"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("movements") as batch:
        batch.add_column(sa.Column("motivo_reemision", sa.String(length=20), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("movements") as batch:
        batch.drop_column("motivo_reemision")
