"""Reconciliation by tribunal (S5): backup of removed rows and per-case counters.

``ReconciliacionRespaldo`` keeps a full JSON copy of every row the reconciliation removed (a
litigante or movement absent from a verified PJUD detail, plus the alerts, plazos and documents
that depended on such a movement), so it can be restored. Written in the same transaction as the
delete. No foreign key to ``cases``: a backup must outlive the case.

``ReconciliacionConteo`` holds the latest reconciliation outcome per case (dry run or applied):
what would be / was removed (counts and a bounded list of the rows), and whether the brake stopped
it. A later clean verified fetch clears it to zeros. Read by the admin endpoint. Also no
foreign key: case merges re-point every FK to ``cases`` and these counters are only a report.
"""

from datetime import datetime

from sqlalchemy import JSON, Boolean, Column, DateTime, Integer, String, text

from app.core.database import Base


class ReconciliacionRespaldo(Base):
    __tablename__ = "reconciliacion_respaldos"

    id = Column(Integer, primary_key=True, index=True)
    case_id = Column(Integer, nullable=False, index=True)
    tabla = Column(String(40), nullable=False)  # source table of the removed row
    fila_id = Column(Integer, nullable=False)  # its primary key
    motivo = Column(String(60), nullable=False)
    datos = Column(JSON, nullable=False)  # every column of the removed row
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class ReconciliacionConteo(Base):
    __tablename__ = "reconciliacion_conteos"

    id = Column(Integer, primary_key=True, index=True)
    case_id = Column(Integer, nullable=False, unique=True, index=True)
    modo = Column(String(10), nullable=False)  # dry_run | on
    litigantes = Column(Integer, nullable=False, default=0, server_default=text("0"))
    movimientos = Column(Integer, nullable=False, default=0, server_default=text("0"))
    # Alerts, plazos and documents that depended on the removed movements.
    dependientes = Column(Integer, nullable=False, default=0, server_default=text("0"))
    # Absent movements kept because a hito points at them.
    movimientos_retenidos = Column(Integer, nullable=False, default=0, server_default=text("0"))
    # Absent movements of a multi-cuaderno detail (not verifiable, never removed).
    movimientos_sin_verificar = Column(Integer, nullable=False, default=0, server_default=text("0"))
    # Movements kept because the detail has a same-folio, same-date twin with other text (S6.1).
    movimientos_deriva = Column(Integer, nullable=False, default=0, server_default=text("0"))
    # Rows that would be / were removed (S6.2), bounded: {"movimientos": [{id, folio, fecha}],
    # "litigantes": [{id, participante}], "truncado": bool}. NULL when there is none.
    filas = Column(JSON(none_as_null=True), nullable=True)
    frenado = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    motivo_freno = Column(String(60), nullable=True)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)
