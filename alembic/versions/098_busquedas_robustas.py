"""busquedas publicas robustas: tribunales fallidos y pausa

Revision ID: 098
Revises: 097
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "098"
down_revision: Union[str, None] = "097"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "pjud_busquedas"


def upgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.add_column(sa.Column("tribunales_fallidos_detalle", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("tribunales_fallidos", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("pausa_hasta", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("pausa_hasta")
        batch.drop_column("tribunales_fallidos")
        batch.drop_column("tribunales_fallidos_detalle")
