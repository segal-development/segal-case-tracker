"""cache de revisiones de la busqueda publica: tribunal+dia revisado, causas revisadas

Revision ID: 096
Revises: 095
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "096"
down_revision: Union[str, None] = "095"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "pjud_tribunal_dia_revisado",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tribunal_value", sa.String(length=32), nullable=False),
        sa.Column("fecha", sa.Date(), nullable=False),
        sa.Column("revisado_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("tribunal_value", "fecha", name="uq_pjud_tribunal_dia_revisado"),
    )
    op.create_table(
        "pjud_causas_revisadas",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("rol", sa.String(length=64), nullable=False),
        sa.Column("tribunal", sa.String(length=255), nullable=False),
        sa.Column("tiene_abogado", sa.Boolean(), nullable=False),
        sa.Column("revisada_at", sa.DateTime(), nullable=False),
        sa.Column("demanda_id", sa.Integer(), sa.ForeignKey("pjud_demandas_publicas.id"), nullable=True),
        sa.UniqueConstraint("rol", "tribunal", name="uq_pjud_causas_revisadas_rol_tribunal"),
    )


def downgrade() -> None:
    op.drop_table("pjud_causas_revisadas")
    op.drop_table("pjud_tribunal_dia_revisado")
