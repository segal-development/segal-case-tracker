"""reconciliation by tribunal: backup table and per-case counters (S5)

``reconciliacion_respaldos``: full JSON copy of every row removed by the reconciliation (case id,
source table, row id, reason, timestamp), written in the same transaction as the delete.
``reconciliacion_conteos``: latest outcome per case (dry run or applied, brake). Both new; no data
is touched. Neither has a foreign key to ``cases`` (a backup outlives the case; case merges only
re-point real FKs).

Revision ID: 105
Revises: 104
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "105"
down_revision: str | None = "104"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RESPALDOS = "reconciliacion_respaldos"
CONTEOS = "reconciliacion_conteos"


def upgrade() -> None:
    op.create_table(
        RESPALDOS,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("case_id", sa.Integer(), nullable=False),
        sa.Column("tabla", sa.String(40), nullable=False),
        sa.Column("fila_id", sa.Integer(), nullable=False),
        sa.Column("motivo", sa.String(60), nullable=False),
        sa.Column("datos", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_reconciliacion_respaldos_id", RESPALDOS, ["id"])
    op.create_index("ix_reconciliacion_respaldos_case_id", RESPALDOS, ["case_id"])

    op.create_table(
        CONTEOS,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("case_id", sa.Integer(), nullable=False),
        sa.Column("modo", sa.String(10), nullable=False),
        sa.Column("litigantes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("movimientos", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("dependientes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("movimientos_retenidos", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("movimientos_sin_verificar", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("frenado", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("motivo_freno", sa.String(60), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_reconciliacion_conteos_id", CONTEOS, ["id"])
    op.create_index("ix_reconciliacion_conteos_case_id", CONTEOS, ["case_id"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_reconciliacion_conteos_case_id", table_name=CONTEOS)
    op.drop_index("ix_reconciliacion_conteos_id", table_name=CONTEOS)
    op.drop_table(CONTEOS)
    op.drop_index("ix_reconciliacion_respaldos_case_id", table_name=RESPALDOS)
    op.drop_index("ix_reconciliacion_respaldos_id", table_name=RESPALDOS)
    op.drop_table(RESPALDOS)
