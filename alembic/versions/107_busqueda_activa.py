"""busquedas publicas: one active search, confirmation backoff (S32)

``pjud_busquedas.activa_elegida_at`` (nullable timestamp, naive UTC): when the search was chosen as
the active one through the secret link (S32.3). At most one row keeps a value; NULL = not chosen,
and the station then works the oldest search that still has work.
``pjud_demandas_publicas.confirmacion_intentos`` (integer, NOT NULL, server default 0) and
``confirmacion_reintento_at`` (nullable timestamp, naive UTC): consecutive failed confirmations of a
``por_confirmar`` causa and the time before which it is not retried (S32.4, the S30.4 schedule).
Existing rows get NULL / 0 / NULL, so nothing is chosen and nothing is backed off.

Revision ID: 107
Revises: 106
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "107"
down_revision: str | None = "106"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BUSQUEDAS = "pjud_busquedas"
DEMANDAS = "pjud_demandas_publicas"


def upgrade() -> None:
    with op.batch_alter_table(BUSQUEDAS) as batch:
        batch.add_column(sa.Column("activa_elegida_at", sa.DateTime(), nullable=True))
    with op.batch_alter_table(DEMANDAS) as batch:
        batch.add_column(sa.Column("confirmacion_intentos", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("confirmacion_reintento_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(DEMANDAS) as batch:
        batch.drop_column("confirmacion_reintento_at")
        batch.drop_column("confirmacion_intentos")
    with op.batch_alter_table(BUSQUEDAS) as batch:
        batch.drop_column("activa_elegida_at")
