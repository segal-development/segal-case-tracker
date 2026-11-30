"""visor estructurado de demandas: procedimiento, materia, codigo, petitorio, vista_at

Revision ID: 097
Revises: 096
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "097"
down_revision: Union[str, None] = "096"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "pjud_demandas_publicas"


def upgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.add_column(sa.Column("procedimiento", sa.Text(), nullable=True))
        batch.add_column(sa.Column("materia", sa.Text(), nullable=True))
        batch.add_column(sa.Column("documento_codigo", sa.Text(), nullable=True))
        batch.add_column(sa.Column("petitorio", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("vista_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("vista_at")
        batch.drop_column("petitorio")
        batch.drop_column("documento_codigo")
        batch.drop_column("materia")
        batch.drop_column("procedimiento")
