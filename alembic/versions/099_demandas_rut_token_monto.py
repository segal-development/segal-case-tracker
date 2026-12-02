"""demandas publicas: RUT de partes (solo Excel), token PJUD de la demanda, monto

Revision ID: 099
Revises: 098
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "099"
down_revision: Union[str, None] = "098"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "pjud_demandas_publicas"


def upgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.add_column(sa.Column("partes_rut", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("pjud_doc_token", sa.Text(), nullable=True))
        batch.add_column(sa.Column("monto", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_column("monto")
        batch.drop_column("pjud_doc_token")
        batch.drop_column("partes_rut")
