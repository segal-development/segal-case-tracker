"""DemandaPublica — civil causa found via PJUD's public "Búsqueda por Fecha" with no demandado lawyer.

The extracted demand text is stored here; the PDF itself lives in the storage service under
``demandas-publicas/<id>.pdf`` (S27, deleted by the bucket lifecycle after 90 days). UNIQUE(rol, tribunal).
Deliberately has NO FK to ``cases`` (only the optional ``courts``).
"""

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from app.core.database import Base

# S28 confirmation states. ``por_confirmar``: listed (ROL, tribunal, fecha, carátula), modal not opened
# yet. ``confirmada_sin_abogado``: the modal showed no defendant lawyer (every row stored before S28).
# ``con_abogado``: the modal showed one; kept as reviewed but never listed, exported or counted.
POR_CONFIRMAR = "por_confirmar"
CONFIRMADA = "confirmada_sin_abogado"
CON_ABOGADO = "con_abogado"
ESTADOS_CONFIRMACION = (POR_CONFIRMAR, CONFIRMADA, CON_ABOGADO)

# S29.4 ``pdf_estado`` of an item: stored / requested, not stored yet / marked unreadable / not requested.
PDF_DISPONIBLE = "disponible"
PDF_PEDIDO = "pedido"
PDF_NO_DISPONIBLE = "no_disponible"


def pdf_estado(d: "DemandaPublica") -> str | None:
    """S29.4: "disponible" (stored), "no_disponible" (marked ``""``), "pedido" (requested) or None."""
    if d.pdf_storage_key:
        return PDF_DISPONIBLE
    if d.pdf_storage_key == "":
        return PDF_NO_DISPONIBLE
    if d.pdf_solicitado_at is not None:
        return PDF_PEDIDO
    return None


class DemandaPublica(Base):
    __tablename__ = "pjud_demandas_publicas"
    __table_args__ = (UniqueConstraint("rol", "tribunal", name="uq_pjud_demandas_publicas_rol_tribunal"),)

    id = Column(Integer, primary_key=True, index=True)
    rol = Column(String(64), nullable=False)
    tribunal = Column(String(255), nullable=False)
    court_id = Column(Integer, ForeignKey("courts.id"), nullable=True)
    corte = Column(String(255), nullable=True)
    caratulado = Column(Text, nullable=False, default="")
    fecha_ingreso = Column(Date, nullable=True, index=True)
    texto_demanda = Column(Text, nullable=True)
    litigantes = Column(JSON, nullable=False, default=list)
    encontrada_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    procedimiento = Column(Text, nullable=True)
    materia = Column(Text, nullable=True)
    documento_codigo = Column(Text, nullable=True)
    petitorio = Column(JSON, nullable=True, default=list)
    vista_at = Column(DateTime, nullable=True)
    # S24: RUTs of the parties ([{rol, nombre, rut}]; Excel only, NEVER returned by the screen
    # endpoints; SQL NULL = not captured yet, [] = reviewed, nothing readable), the PJUD token that
    # opened the demand (expires after 1 h; kept for reference only) and the claimed amount (CLP).
    partes_rut = Column(JSON(none_as_null=True), nullable=True)
    pjud_doc_token = Column(Text, nullable=True)
    monto = Column(BigInteger, nullable=True)
    # S27: storage key of the demand PDF. NULL = not stored yet (the backfill retries it once);
    # "" = PJUD no longer returns the causa or its PDF stayed unreadable: never retried.
    pdf_storage_key = Column(Text, nullable=True)
    # S28 (see the constants above). "No disponible" is not a state: a ``por_confirmar`` row that PJUD no
    # longer returns keeps its state and gets the done markers ``partes_rut`` [] + ``pdf_storage_key`` "",
    # so the confirmation queue never retries it.
    estado_confirmacion = Column(
        String(32), nullable=False, default=CONFIRMADA, server_default=CONFIRMADA, index=True
    )
    # S29.2: when the PDF was requested from the page (naive UTC). The confirmation no longer reads the
    # PDF (S29.1); the station reads requested ones first, oldest first, and clears this once the PDF is
    # stored or marked "" (S29.3). NULL = not requested (or the request was served).
    pdf_solicitado_at = Column(DateTime, nullable=True)
    # S30.4: backoff of the automatic PDF queue. ``pdf_intentos`` = consecutive failed automatic reads;
    # ``pdf_reintento_at`` (naive UTC) = not retried automatically before this. Both reset once stored.
    pdf_intentos = Column(Integer, nullable=False, default=0, server_default="0")
    pdf_reintento_at = Column(DateTime, nullable=True)
    # S32.4: backoff of a failed confirmation (same schedule as S30.4). ``confirmacion_intentos`` =
    # consecutive failed confirmations of a ``por_confirmar`` causa; ``confirmacion_reintento_at`` (naive
    # UTC) = not retried before this. Both reset once the causa is confirmed either way.
    confirmacion_intentos = Column(Integer, nullable=False, default=0, server_default="0")
    confirmacion_reintento_at = Column(DateTime, nullable=True)
