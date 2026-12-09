"""demandas publicas: list first, confirm later (S28)

``pjud_demandas_publicas.estado_confirmacion``: ``por_confirmar`` | ``confirmada_sin_abogado`` |
``con_abogado``. Every existing row was saved only after its modal showed no defendant lawyer, so
they all become ``confirmada_sin_abogado`` (the server default fills them). ``pjud_busquedas`` gains
the optional confirmation priorities ``prioridad_tribunales`` / ``prioridad_demandantes`` (JSON lists).

Revision ID: 102
Revises: 101
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "102"
down_revision: str | None = "101"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DEMANDAS = "pjud_demandas_publicas"
BUSQUEDAS = "pjud_busquedas"
INDEX = "ix_pjud_demandas_publicas_estado_confirmacion"


def upgrade() -> None:
    with op.batch_alter_table(DEMANDAS) as batch:
        batch.add_column(
            sa.Column(
                "estado_confirmacion",
                sa.String(32),
                nullable=False,
                server_default="confirmada_sin_abogado",
            )
        )
        batch.create_index(INDEX, ["estado_confirmacion"])
    with op.batch_alter_table(BUSQUEDAS) as batch:
        batch.add_column(sa.Column("prioridad_tribunales", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("prioridad_demandantes", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(BUSQUEDAS) as batch:
        batch.drop_column("prioridad_demandantes")
        batch.drop_column("prioridad_tribunales")
    with op.batch_alter_table(DEMANDAS) as batch:
        batch.drop_index(INDEX)
        batch.drop_column("estado_confirmacion")
