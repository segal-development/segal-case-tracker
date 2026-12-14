"""reconciliation by tribunal: drift counter and recorded rows on the counters (S6)

``reconciliacion_conteos`` gains ``movimientos_deriva`` (stored movements kept because the verified
detail has a same-folio, same-date twin with other text, S6.1) and ``filas`` (bounded JSON list of
the rows that would be / were removed, S6.2). Existing counters keep their values; deriva starts
at 0 and filas at NULL.

Revision ID: 106
Revises: 105
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "106"
down_revision: str | None = "105"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CONTEOS = "reconciliacion_conteos"


def upgrade() -> None:
    op.add_column(
        CONTEOS,
        sa.Column("movimientos_deriva", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(CONTEOS, sa.Column("filas", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column(CONTEOS, "filas")
    op.drop_column(CONTEOS, "movimientos_deriva")
