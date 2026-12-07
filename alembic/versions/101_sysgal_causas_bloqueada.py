"""sysgal_causas.bloqueada / motivo_bloqueo (S9: a blocked causa is not a finished one)

Revision ID: 101
Revises: 100
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "101"
down_revision: str | None = "100"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "sysgal_causas"


def upgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.add_column(sa.Column("bloqueada", sa.Boolean(), nullable=False, server_default=sa.text("false")))
        batch.add_column(sa.Column("motivo_bloqueo", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("motivo_bloqueo")
        batch.drop_column("bloqueada")
