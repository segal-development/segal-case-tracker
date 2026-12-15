"""busquedas publicas: ZIP per search (S33.4); con_abogado causas get their PDF (S33.3)

``pjud_busquedas`` gains the ZIP state, all nullable: ``zip_estado`` (``preparando`` | ``lista`` |
``error``), ``zip_generado_at`` (naive UTC), ``zip_bytes``, ``zip_pdfs`` and ``zip_storage_key``.
Existing searches get NULL everywhere (no ZIP asked yet).

S33.3 reads the PDF of every C causa, with or without a lawyer. Before it, a ``con_abogado`` causa was
discarded with the done markers ``pdf_storage_key`` "" and ``partes_rut`` [] (L27), which the station
never retries. Those rows get NULL in both, so the active search reads their PDF (still no RUTs). No
other marker is touched: on other rows "" / [] keep meaning "no disponible" or "PDF unreadable".
The downgrade puts the markers back on ``con_abogado`` rows that still have no PDF.

Revision ID: 108
Revises: 107
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "108"
down_revision: str | None = "107"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BUSQUEDAS = "pjud_busquedas"


def upgrade() -> None:
    with op.batch_alter_table(BUSQUEDAS) as batch:
        batch.add_column(sa.Column("zip_estado", sa.String(16), nullable=True))
        batch.add_column(sa.Column("zip_generado_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("zip_bytes", sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column("zip_pdfs", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("zip_storage_key", sa.Text(), nullable=True))
    op.execute(
        "UPDATE pjud_demandas_publicas SET pdf_storage_key = NULL, partes_rut = NULL"
        " WHERE estado_confirmacion = 'con_abogado' AND pdf_storage_key = ''"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE pjud_demandas_publicas SET pdf_storage_key = '', partes_rut = '[]'"
        " WHERE estado_confirmacion = 'con_abogado' AND pdf_storage_key IS NULL"
    )
    with op.batch_alter_table(BUSQUEDAS) as batch:
        batch.drop_column("zip_storage_key")
        batch.drop_column("zip_pdfs")
        batch.drop_column("zip_bytes")
        batch.drop_column("zip_generado_at")
        batch.drop_column("zip_estado")
