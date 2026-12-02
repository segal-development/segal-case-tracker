"""DemandaPublica — civil causa found via PJUD's public "Búsqueda por Fecha" with no demandado lawyer.

Only the extracted demand text is stored, never the PDF. UNIQUE(rol, tribunal).
Deliberately has NO FK to ``cases`` (only the optional ``courts``).
"""

from datetime import datetime

from sqlalchemy import JSON, BigInteger, Column, Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint

from app.core.database import Base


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
    # opens the demand (never the PDF) and the claimed amount (CLP).
    partes_rut = Column(JSON(none_as_null=True), nullable=True)
    pjud_doc_token = Column(Text, nullable=True)
    monto = Column(BigInteger, nullable=True)
