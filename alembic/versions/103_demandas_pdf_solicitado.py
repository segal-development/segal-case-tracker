"""demandas publicas: PDF on request (S29.2)

``pjud_demandas_publicas.pdf_solicitado_at`` (nullable timestamp, naive UTC): when the demand PDF was
requested from the page. The confirmation no longer reads the PDF (S29.1); the station reads the
requested ones first, oldest request first, and clears the column once the PDF is stored or marked
unreadable (S29.3). Existing rows stay NULL (not requested).

Revision ID: 103
Revises: 102
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "103"
down_revision: str | None = "102"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DEMANDAS = "pjud_demandas_publicas"


def upgrade() -> None:
    with op.batch_alter_table(DEMANDAS) as batch:
        batch.add_column(sa.Column("pdf_solicitado_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(DEMANDAS) as batch:
        batch.drop_column("pdf_solicitado_at")
