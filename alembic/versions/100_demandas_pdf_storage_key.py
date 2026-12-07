"""demandas publicas: storage key of the demand PDF (S27)

NULL = no PDF stored yet (the backfill retries it once); "" = PJUD no longer returns the causa or
its PDF stayed unreadable (never retried); otherwise ``demandas-publicas/<id>.pdf``.

Revision ID: 100
Revises: 099
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "100"
down_revision: str | None = "099"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "pjud_demandas_publicas"


def upgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.add_column(sa.Column("pdf_storage_key", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("pdf_storage_key")
