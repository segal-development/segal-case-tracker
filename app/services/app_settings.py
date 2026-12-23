"""Integer server-side settings stored in the existing ``goals`` key/value table.

Used for knobs that must be changeable without touching the station's environment
(the station reads them from the DB each time it runs).
"""

import logging
import threading
import time
from datetime import UTC, datetime
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.models.app_text_setting import AppTextSetting
from app.models.goal import Goal

KEY_POR_DIA = "sysgal_incorporacion_por_dia"
KEY_POR_HORA = "sysgal_incorporacion_por_hora"
#: yyyymmdd (Chile) of the day the incorporation was braked; 0/absent = not braked.
KEY_FRENO_DIA = "sysgal_incorporacion_freno_dia"

#: 1 = no e-mail leaves, from ANY process (VM or station); read by app/services/email_gate.py.
KEY_CORREOS_APAGADOS = "correos_apagados"

#: 1 = Sysgal's responsible lawyer decides case ownership (override > Sysgal > PJUD); 0 = PJUD only.
#: Read through app/services/sysgal_owner.py (short cache). Default OFF.
KEY_SYSGAL_DUENIO = "sysgal_es_fuente_duenio"
DEFAULT_SYSGAL_DUENIO = 0

#: 1 = the patrocinio API reports ``bloqueado_por_mora`` to ITDS; 0 = it always reports false
#: (the internal estado de pago is still computed). Default OFF until Carla answers (S10).
KEY_SYSGAL_BLOQUEO_POR_MORA = "sysgal_bloqueo_por_mora_activo"
DEFAULT_SYSGAL_BLOQUEO_POR_MORA = 0

#: Remote soft reset of the scraping station (epoch seconds; pending when solicitado > hecho).
#: Read/written through app/services/estacion_reinicio.py.
KEY_REINICIO_SOLICITADO = "estacion_reinicio_solicitado_at"
KEY_REINICIO_HECHO = "estacion_reinicio_hecho_at"

#: Egress allow-list (comma-separated IPs/CIDRs; text setting, ``app_text_settings``). Absent =
#: fall back to env ``ALLOWED_EGRESS_IPS``; present but empty = allow-list off.
#: Read by app/services/egress_guard.py, written by the admin endpoint.
KEY_IPS_PERMITIDAS = "estacion_ips_permitidas"

#: Audit trail of IPs the egress guard added to the allow-list by itself (S9): JSON list of
#: ``{"ip", "at" (ISO-8601 UTC), "via": "auto"}``. Written only by app/services/egress_guard.py.
KEY_IPS_AUTO = "estacion_ips_auto"

#: 1 = the public demandas Excel export fills the two RUT columns (S24.1); absent/0 = empty. Default OFF
#: until Carla confirms the data use. Never affects the screen endpoints (they never return RUTs).
KEY_DEMANDAS_RUT_EN_EXCEL = "demandas_publicas_rut_en_excel"

#: S32.6: 1 (default, absent) = the station reads the PDF + extractor of every confirmed public causa
#: (S30/S32.2); 0 = that automatic step is skipped and a search is done once every causa is confirmed.
#: Manual "Traer PDF" requests (S29) are served either way. Read by app/services/pjud_busqueda_fecha.py.
KEY_DEMANDAS_PDF_AUTOMATICO = "demandas_publicas_pdf_automatico"
DEFAULT_DEMANDAS_PDF_AUTOMATICO = 1

#: Reconciliation by tribunal (S5; text setting): "on" removes the rows a verified PJUD detail
#: lacks; absent or anything else = dry run (count only). Read through
#: app/services/reconciliacion_tribunal.py, written by the admin endpoint.
KEY_RECONCILIAR_POR_TRIBUNAL = "reconciliar_por_tribunal"
#: ISO time (UTC) the one-shot S5.3 re-prioritization of Sysgal-incorporated cases ran; absent = never.
KEY_INCORPORADAS_PRIORIZADAS = "reconciliar_incorporadas_priorizadas_at"

#: Sysgal feed activation (S7.5; text setting): ISO date ("2026-12-17", Chile midnight) or ISO
#: datetime. Movements stored from then on get a rule-based ``movements.resumen``. Absent, empty
#: or unparsable = no summary is computed. Read through :func:`sysgal_feed_desde` (short cache).
KEY_SYSGAL_FEED_DESDE = "sysgal_feed_desde"
#: How long a process trusts its last read of ``sysgal_feed_desde``: the per-case sync reads it
#: from memory, so inserting movements costs no extra round-trip.
FEED_DESDE_CACHE_SECONDS = 60

DEFAULT_POR_DIA = 0  # 0 = OFF

_logger = logging.getLogger(__name__)
_CHILE_TZ = ZoneInfo("America/Santiago")
_clock = time.monotonic
_feed_desde_cache: tuple[float, datetime | None] | None = None  # (expires_at, value)
_feed_desde_lock = threading.Lock()
DEFAULT_POR_HORA = 10


def _row(db: Session, key: str) -> Optional[Goal]:
    return db.query(Goal).filter_by(key=key).first()


def get_int(db: Session, key: str, default: int) -> int:
    row = _row(db, key)
    return row.value if row is not None and isinstance(row.value, int) else default


def set_int(db: Session, key: str, value: int) -> None:
    """Upsert without committing; the caller owns the transaction."""
    row = _row(db, key)
    if row is None:
        db.add(Goal(key=key, value=value))
    else:
        row.value = value
    db.flush()


def get_text(
    db: Session, key: str, default: Optional[str] = None, for_update: bool = False
) -> Optional[str]:
    """Text value or ``default``; ``for_update`` row-locks it until the caller's transaction ends."""
    query = db.query(AppTextSetting).filter_by(key=key)
    if for_update:
        query = query.with_for_update()
    row = query.first()
    return row.value if row is not None and isinstance(row.value, str) else default


def ensure_text(db: Session, key: str, default: str = "") -> None:
    """Insert-if-absent of a text setting, COMMITTED on its own.

    Gives ``get_text(..., for_update=True)`` a row to lock, so a check-and-set on
    the key is atomic even the first time. A concurrent insert of the same key
    loses on the unique constraint and is simply rolled back.
    """
    from sqlalchemy.exc import IntegrityError

    if db.query(AppTextSetting.id).filter_by(key=key).first() is not None:
        return
    db.add(AppTextSetting(key=key, value=default))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()


def set_text(db: Session, key: str, value: str) -> None:
    """Upsert without committing; the caller owns the transaction."""
    row = db.query(AppTextSetting).filter_by(key=key).first()
    if row is None:
        db.add(AppTextSetting(key=key, value=value))
    else:
        row.value = value
    db.flush()


def parse_feed_desde(value: str | None) -> datetime | None:
    """ISO date/datetime -> naive UTC instant; a bare date or naive time is Chile local.

    ``None`` for an absent, empty or unparsable value.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        _logger.warning("%s is not an ISO date: %r", KEY_SYSGAL_FEED_DESDE, value)
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_CHILE_TZ)
    return parsed.astimezone(UTC).replace(tzinfo=None)


def clear_sysgal_feed_desde_cache() -> None:
    global _feed_desde_cache
    with _feed_desde_lock:
        _feed_desde_cache = None


def sysgal_feed_desde(db: Session) -> datetime | None:
    """Activation instant of the Sysgal feed summaries (naive UTC), or ``None`` when unset."""
    global _feed_desde_cache
    with _feed_desde_lock:
        entry = _feed_desde_cache
        if entry is not None and _clock() < entry[0]:
            return entry[1]
    value = parse_feed_desde(get_text(db, KEY_SYSGAL_FEED_DESDE))
    with _feed_desde_lock:
        _feed_desde_cache = (_clock() + FEED_DESDE_CACHE_SECONDS, value)
    return value


def get_ritmo(db: Session) -> dict:
    return {
        "por_dia": get_int(db, KEY_POR_DIA, DEFAULT_POR_DIA),
        "por_hora": get_int(db, KEY_POR_HORA, DEFAULT_POR_HORA),
    }


def set_ritmo(db: Session, por_dia: Optional[int] = None, por_hora: Optional[int] = None) -> None:
    for value in (por_dia, por_hora):
        if value is not None and value < 0:
            raise ValueError("el ritmo no puede ser negativo")
    if por_dia is not None:
        set_int(db, KEY_POR_DIA, por_dia)
    if por_hora is not None:
        set_int(db, KEY_POR_HORA, por_hora)
