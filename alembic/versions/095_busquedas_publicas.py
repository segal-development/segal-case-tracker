"""busquedas publicas a pedido: busquedas, vínculo con demandas, catálogo de tribunales

Revision ID: 095
Revises: 094
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "095"
down_revision: Union[str, None] = "094"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "pjud_busquedas",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("desde", sa.Date(), nullable=False),
        sa.Column("hasta", sa.Date(), nullable=False),
        sa.Column("tribunales", sa.JSON(), nullable=False),
        sa.Column("estado", sa.String(length=16), nullable=False),
        sa.Column("tribunales_total", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tribunales_revisados", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("encontradas", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("guardadas", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ultimo_error", sa.Text(), nullable=True),
        sa.Column("creada_at", sa.DateTime(), nullable=False),
        sa.Column("iniciada_at", sa.DateTime(), nullable=True),
        sa.Column("terminada_at", sa.DateTime(), nullable=True),
        sa.Column("busquedas_ok", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("busquedas_fallidas", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_index("ix_pjud_busquedas_id", "pjud_busquedas", ["id"])
    op.create_index("ix_pjud_busquedas_estado", "pjud_busquedas", ["estado"])

    op.create_table(
        "pjud_busqueda_demandas",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("busqueda_id", sa.Integer(), nullable=False),
        sa.Column("demanda_id", sa.Integer(), nullable=False),
        sa.UniqueConstraint("busqueda_id", "demanda_id", name="uq_pjud_busqueda_demandas_pair"),
    )
    op.create_index("ix_pjud_busqueda_demandas_busqueda_id", "pjud_busqueda_demandas", ["busqueda_id"])
    op.create_index("ix_pjud_busqueda_demandas_demanda_id", "pjud_busqueda_demandas", ["demanda_id"])

    op.create_table(
        "pjud_tribunales_publicos",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("value", sa.String(length=32), nullable=False),
        sa.Column("nombre", sa.String(length=255), nullable=False),
        sa.Column("actualizado_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("value", name="uq_pjud_tribunales_publicos_value"),
    )


def downgrade() -> None:
    op.drop_table("pjud_tribunales_publicos")
    op.drop_index("ix_pjud_busqueda_demandas_demanda_id", table_name="pjud_busqueda_demandas")
    op.drop_index("ix_pjud_busqueda_demandas_busqueda_id", table_name="pjud_busqueda_demandas")
    op.drop_table("pjud_busqueda_demandas")
    op.drop_index("ix_pjud_busquedas_estado", table_name="pjud_busquedas")
    op.drop_index("ix_pjud_busquedas_id", table_name="pjud_busquedas")
    op.drop_table("pjud_busquedas")
