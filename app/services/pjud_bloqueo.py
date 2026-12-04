"""S1: global pause when PJUD answers with the F5 rejection page.

The pause is the ``pjud_bloqueo_hasta`` goal (epoch seconds, UTC). Every PJUD job checks
``en_pausa`` before opening a browser. One Telegram alert per block: a rejection seen while
a pause is already active changes nothing; one after it ended starts a new block.
"""

import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.config import settings
from app.services import app_settings
from app.services.telegram_notifier import send_telegram

logger = logging.getLogger(__name__)

KEY_BLOQUEO_HASTA = "pjud_bloqueo_hasta"

_MARCADORES = ("la url solicitada ha sido rechazada", "su numero de soporte es")
_ACENTOS = str.maketrans("áéíóúüñÁÉÍÓÚÜÑ", "aeiouunaeiouun")

# Set by the scraper when it sees the page, consumed by the scheduler (the detail phase
# swallows the exception into its batch errors, so the marker is the reliable signal).
_pendiente = False


# The F5 page is a few hundred bytes (216 seen live 04/12); a real PJUD page is tens of KB.
_MAX_LARGO_RECHAZO = 3000


def es_pagina_rechazo(contenido) -> bool:
    """True when *contenido* is the F5 "request rejected" page: both phrases on a tiny page.

    A single phrase, or both inside a normal-size page (e.g. a resolution quoting them), is
    not a rejection: a false positive would pause all tracking for hours.
    """
    if not isinstance(contenido, str) or not contenido or len(contenido) > _MAX_LARGO_RECHAZO:
        return False
    texto = " ".join(contenido.translate(_ACENTOS).lower().split())
    return all(m in texto for m in _MARCADORES)


def marcar_rechazo() -> None:
    global _pendiente
    _pendiente = True


def consumir_rechazo() -> bool:
    """True once per ``marcar_rechazo`` (clears the marker)."""
    global _pendiente
    visto, _pendiente = _pendiente, False
    return visto


def bloqueado_hasta(db: Session) -> int:
    return app_settings.get_int(db, KEY_BLOQUEO_HASTA, 0)


def en_pausa(db: Session, ahora: float | None = None) -> bool:
    return (time.time() if ahora is None else ahora) < bloqueado_hasta(db)


def registrar_bloqueo(db: Session, *, ahora: float | None = None, ip: str | None = None) -> bool:
    """Start the pause and send ONE alert. False (and nothing changed) if already paused."""
    ahora = time.time() if ahora is None else ahora
    if en_pausa(db, ahora):
        return False
    hasta = int(ahora + settings.PJUD_BLOQUEO_PAUSA_HORAS * 3600)
    app_settings.set_int(db, KEY_BLOQUEO_HASTA, hasta)
    db.commit()
    hora = datetime.fromtimestamp(hasta, ZoneInfo("America/Santiago")).strftime("%H:%M")
    donde = f" (IP {ip})" if ip else ""
    send_telegram(f"El PJUD rechazó la conexión de la estación{donde}. Pausa hasta las {hora}.")
    logger.error("PJUD rejection: all PJUD activity paused until %s", hora)
    return True
