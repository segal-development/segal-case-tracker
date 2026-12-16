"""movements.actualizado_at: Sysgal feed replays a movement once its text arrives

Nullable, naive UTC. Set by the document downloader when a document linked to the
movement stores a non-empty ``texto``; NULL otherwise. Existing rows stay NULL (no
backfill: Sysgal only consumes movements from its activation onward).

Revision ID: 109
Revises: 108
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "109"
down_revision: str | None = "108"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("movements") as batch:
        batch.add_column(sa.Column("actualizado_at", sa.DateTime(), nullable=True))
    op.create_index("ix_movements_actualizado_at", "movements", ["actualizado_at"])


def downgrade() -> None:
    op.drop_index("ix_movements_actualizado_at", table_name="movements")
    with op.batch_alter_table("movements") as batch:
        batch.drop_column("actualizado_at")
