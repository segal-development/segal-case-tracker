"""movements.resumen: rule-based summary served by the Sysgal feed (S7)

Nullable text. Computed only for movements stored after the ``sysgal_feed_desde``
setting (app_text_settings); existing rows stay NULL (no backfill here: the one-off
``scripts/recalcular_resumenes.py`` can fill a date range).

Revision ID: 110
Revises: 109
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "110"
down_revision: str | None = "109"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("movements") as batch:
        batch.add_column(sa.Column("resumen", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("movements") as batch:
        batch.drop_column("resumen")
