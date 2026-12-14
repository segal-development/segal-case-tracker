"""demandas publicas: backoff of the automatic PDF queue (S30.4)

``pjud_demandas_publicas.pdf_intentos`` (integer, NOT NULL, server default 0): consecutive failed
automatic PDF reads of the causa. ``pdf_reintento_at`` (nullable timestamp, naive UTC): the automatic
queue does not retry the causa before this. Both are reset once the PDF is stored. Existing rows get
0 / NULL, so every confirmed causa without a PDF enters the queue at once (S30.1 backfill).

Revision ID: 104
Revises: 103
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "104"
down_revision: str | None = "103"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DEMANDAS = "pjud_demandas_publicas"


def upgrade() -> None:
    with op.batch_alter_table(DEMANDAS) as batch:
        batch.add_column(sa.Column("pdf_intentos", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("pdf_reintento_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(DEMANDAS) as batch:
        batch.drop_column("pdf_reintento_at")
        batch.drop_column("pdf_intentos")
