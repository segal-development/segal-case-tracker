"""TribunalPublico — civil tribunal catalogue read from PJUD's public page (S10)."""

from datetime import datetime

from sqlalchemy import Column, DateTime, Integer, String

from app.core.database import Base


class TribunalPublico(Base):
    __tablename__ = "pjud_tribunales_publicos"

    id = Column(Integer, primary_key=True)
    value = Column(String(32), nullable=False, unique=True)
    nombre = Column(String(255), nullable=False)
    actualizado_at = Column(DateTime, nullable=False, default=datetime.utcnow)
