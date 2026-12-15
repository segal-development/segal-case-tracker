"""BusquedaPublica — a "Búsqueda por Fecha" requested from the public page (S8).

``tribunales`` is a JSON list of PJUD tribunal values or ``["todos"]``. The station processes
the oldest ``pendiente``/``en_curso`` one. ``BusquedaPublicaDemanda`` links it to the causas it
found; deliberately NO FK to ``cases`` (and none to the other tables, so merges never touch it).
"""

from datetime import datetime

from sqlalchemy import JSON, BigInteger, Column, Date, DateTime, Integer, String, Text, UniqueConstraint

from app.core.database import Base

ESTADOS = ("pendiente", "en_curso", "lista", "fallida", "incompleta")
ESTADOS_ACTIVOS = ("pendiente", "en_curso")
TODOS = "todos"


class BusquedaPublica(Base):
    __tablename__ = "pjud_busquedas"

    id = Column(Integer, primary_key=True, index=True)
    desde = Column(Date, nullable=False)
    hasta = Column(Date, nullable=False)
    tribunales = Column(JSON, nullable=False)
    estado = Column(String(16), nullable=False, default="pendiente", index=True)
    tribunales_total = Column(Integer, nullable=False, default=0)
    tribunales_revisados = Column(Integer, nullable=False, default=0)
    encontradas = Column(Integer, nullable=False, default=0)
    guardadas = Column(Integer, nullable=False, default=0)
    ultimo_error = Column(Text, nullable=True)
    creada_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    iniciada_at = Column(DateTime, nullable=True)
    terminada_at = Column(DateTime, nullable=True)
    # Internal diagnostics (not exposed by the API): decide `fallida` across resumed days.
    busquedas_ok = Column(Integer, nullable=False, default=0)
    busquedas_fallidas = Column(Integer, nullable=False, default=0)
    # S21: tribunals that failed and are still to retry: {value: {intentos, ultimo_error}}.
    tribunales_fallidos_detalle = Column(JSON, nullable=True)
    tribunales_fallidos = Column(Integer, nullable=False, default=0, server_default="0")
    # S21: brake. While in the future the station skips this search.
    pausa_hasta = Column(DateTime, nullable=True)
    # S28.3: confirmation priority. PJUD tribunal values, and demandante texts matched case-insensitively
    # on the carátula of the causas linked to this search. NULL / [] = no priority.
    prioridad_tribunales = Column(JSON, nullable=True)
    prioridad_demandantes = Column(JSON, nullable=True)
    # S32.3: when this search was chosen as the active one through the secret link (naive UTC). At most
    # one search keeps a value; NULL everywhere = the oldest search that still has work is the active one.
    activa_elegida_at = Column(DateTime, nullable=True)
    # S33.4: the ZIP of this search's stored PDFs + listado.xlsx, built in the background on the API side.
    # ``zip_estado``: NULL (never asked) | "preparando" | "lista" | "error". ``zip_generado_at`` (naive UTC):
    # when the build started while "preparando", when it ended otherwise. ``zip_bytes`` / ``zip_pdfs``: size
    # and PDF count of the ready ZIP. ``zip_storage_key``: its private storage key (never exposed).
    zip_estado = Column(String(16), nullable=True)
    zip_generado_at = Column(DateTime, nullable=True)
    zip_bytes = Column(BigInteger, nullable=True)
    zip_pdfs = Column(Integer, nullable=True)
    zip_storage_key = Column(Text, nullable=True)


class BusquedaPublicaDemanda(Base):
    __tablename__ = "pjud_busqueda_demandas"
    __table_args__ = (UniqueConstraint("busqueda_id", "demanda_id", name="uq_pjud_busqueda_demandas_pair"),)

    id = Column(Integer, primary_key=True)
    busqueda_id = Column(Integer, nullable=False, index=True)
    demanda_id = Column(Integer, nullable=False, index=True)
