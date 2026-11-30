"""Revision cache of the public date search (S14).

``TribunalDiaRevisado``: a tribunal+day whose search finished completely (cap not hit, no error).
``CausaRevisada``: a C causa whose modal was already opened, with or without a defendant lawyer.
Deliberately NO FK to ``cases`` (only the optional link to ``pjud_demandas_publicas``).
"""

from datetime import datetime

from sqlalchemy import Boolean, Column, Date, DateTime, ForeignKey, Integer, String, UniqueConstraint

from app.core.database import Base


class TribunalDiaRevisado(Base):
    __tablename__ = "pjud_tribunal_dia_revisado"
    __table_args__ = (UniqueConstraint("tribunal_value", "fecha", name="uq_pjud_tribunal_dia_revisado"),)

    id = Column(Integer, primary_key=True)
    tribunal_value = Column(String(32), nullable=False)
    fecha = Column(Date, nullable=False)
    revisado_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class CausaRevisada(Base):
    __tablename__ = "pjud_causas_revisadas"
    __table_args__ = (UniqueConstraint("rol", "tribunal", name="uq_pjud_causas_revisadas_rol_tribunal"),)

    id = Column(Integer, primary_key=True)
    rol = Column(String(64), nullable=False)
    tribunal = Column(String(255), nullable=False)
    tiene_abogado = Column(Boolean, nullable=False, default=False)
    revisada_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    demanda_id = Column(Integer, ForeignKey("pjud_demandas_publicas.id"), nullable=True)
