"""PJUD public "Búsqueda por Fecha" on request: keep C causas whose demandado has no lawyer.

The driver (``PublicoFechaDriver`` or a fake) does all the browsing; this module owns the
rules (S3 C-only, S4/L8 no defendant lawyer, S5 what is stored, S7 daily cap), the tribunal
catalogue and the processing of one ``BusquedaPublica`` (S8-S12). The demand PDF is read in
memory and never stored. The daily modal cap is a ledger kept in a ``BusquedaFechaRun`` row
per Chile day (corte ``"0"``).
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.models.busqueda_fecha_run import BusquedaFechaRun
from app.models.busqueda_publica import ESTADOS_ACTIVOS, TODOS, BusquedaPublica, BusquedaPublicaDemanda
from app.models.court import Court
from app.models.demanda_publica import DemandaPublica
from app.models.tribunal_publico import TribunalPublico
from app.scrapper.pjud import publico_fecha as pf
from app.services.pdf_text import extraer_texto_pdf

logger = logging.getLogger(__name__)

_LEDGER = "detalles_por_dia"  # {iso day: modal opens made that Chile day}
CORTE_TODOS = "0"  # PJUD "Todos": the corte is always all of them (S10)
CATALOGO_MAX_EDAD = timedelta(days=7)

_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}")  # JWT-like detalle token


def _error_text(exc: BaseException) -> str:
    """``"<Class>: <first 200 chars of the message>"`` with token-looking strings removed."""
    msg = _TOKEN_RE.sub("[token]", str(exc))[:200]
    return f"{type(exc).__name__}: {msg}"


def _litigantes_json(litigantes: list[pf.Litigante]) -> list[dict]:
    """participante / persona / nombre only — never the RUT."""
    return [{"participante": x.participante, "persona": x.persona, "nombre": x.nombre} for x in litigantes]


def _chile_today() -> date:
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo("America/Santiago")).date()


def detalles_usados_hoy(db: Session, hoy: date) -> int:
    """Modal opens already made on Chile day ``hoy``, summed from the persisted run counters."""
    key = hoy.isoformat()
    total = 0
    for (cont,) in db.query(BusquedaFechaRun.contadores).all():
        total += int(((cont or {}).get(_LEDGER) or {}).get(key, 0))
    return total


def presupuesto_restante(db: Session, hoy: date) -> int:
    return max(0, int(settings.PUBLICO_FECHA_MAX_DETALLES) - detalles_usados_hoy(db, hoy))


async def _leer_texto(driver, valor: str | None) -> str | None:
    if not valor:
        return None
    try:
        data = await driver.descargar_demanda(valor)
        return (extraer_texto_pdf(data) or None) if data else None
    except Exception:
        logger.warning("Publico fecha: demand PDF read failed (non-fatal)")
        return None


def _registrar_detalle(db: Session, hoy: date) -> None:
    """Count one modal open on Chile day ``hoy`` (committed before the work, so a crash keeps it)."""
    run = db.query(BusquedaFechaRun).filter_by(fecha=hoy, corte=CORTE_TODOS).one_or_none()
    if run is None:
        run = BusquedaFechaRun(
            fecha=hoy, corte=CORTE_TODOS, status="done", contadores={}, started_at=datetime.utcnow()
        )
        db.add(run)
    ledger = dict((run.contadores or {}).get(_LEDGER) or {})
    key = hoy.isoformat()
    ledger[key] = int(ledger.get(key, 0)) + 1
    run.contadores = {**(run.contadores or {}), _LEDGER: ledger}
    db.commit()


def _descartes_run(db: Session, b: BusquedaPublica) -> BusquedaFechaRun:
    """Per-search memo of causas already opened and rejected (a defendant lawyer), so a search
    resumed on a later day never spends the daily cap re-opening them."""
    corte = f"busqueda:{b.id}"
    run = db.query(BusquedaFechaRun).filter_by(fecha=b.desde, corte=corte).one_or_none()
    if run is None:
        run = BusquedaFechaRun(fecha=b.desde, corte=corte, status="done", contadores={}, started_at=datetime.utcnow())
        db.add(run)
        db.flush()
    return run


def _descartada(run: BusquedaFechaRun, fila) -> bool:
    return f"{fila.rol}|{fila.tribunal}" in ((run.contadores or {}).get("descartadas") or [])


def _descartar(db: Session, run: BusquedaFechaRun, fila) -> None:
    lista = list((run.contadores or {}).get("descartadas") or [])
    lista.append(f"{fila.rol}|{fila.tribunal}")
    run.contadores = {**(run.contadores or {}), "descartadas": lista}
    db.commit()


# --- tribunal catalogue (S10) ------------------------------------------------------------------
def catalogo_vencido(db: Session, ahora: datetime | None = None) -> bool:
    """True when the catalogue is empty or its newest row is older than 7 days."""
    ultimo = db.query(func.max(TribunalPublico.actualizado_at)).scalar()
    return ultimo is None or (ahora or datetime.utcnow()) - ultimo > CATALOGO_MAX_EDAD


async def refrescar_catalogo(db: Session, driver) -> int:
    """Read every civil tribunal (corte "0") and upsert ``(value, nombre)``; returns how many."""
    pares = [(str(v).strip(), str(n).strip()) for v, n in await driver.listar_tribunales(CORTE_TODOS)]
    pares = [(v, n) for v, n in pares if v]
    if not pares:
        raise RuntimeError("PJUD returned no tribunals")
    ahora = datetime.utcnow()
    existentes = {t.value: t for t in db.query(TribunalPublico).all()}
    for v, n in pares:
        t = existentes.get(v)
        if t is None:
            db.add(TribunalPublico(value=v, nombre=n, actualizado_at=ahora))
        else:
            t.nombre, t.actualizado_at = n, ahora
    db.commit()
    return len(pares)


# --- on-request searches (S8-S12) --------------------------------------------------------------
def siguiente_busqueda(db: Session) -> BusquedaPublica | None:
    """Oldest pendiente / en_curso search."""
    return (
        db.query(BusquedaPublica)
        .filter(BusquedaPublica.estado.in_(ESTADOS_ACTIVOS))
        .order_by(BusquedaPublica.id)
        .first()
    )


def _tribunales_de(db: Session, b: BusquedaPublica) -> list[str]:
    if list(b.tribunales or []) == [TODOS]:
        return [v for (v,) in db.query(TribunalPublico.value).order_by(TribunalPublico.id).all()]
    return [str(v) for v in (b.tribunales or [])]


def _vincular(db: Session, b: BusquedaPublica, demanda_id: int) -> None:
    exists = db.query(BusquedaPublicaDemanda.id).filter_by(busqueda_id=b.id, demanda_id=demanda_id).first()
    if exists is None:
        db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=demanda_id))
        db.flush()
    b.encontradas = db.query(BusquedaPublicaDemanda).filter_by(busqueda_id=b.id).count()


async def _buscar_tribunal(db, driver, b, trib: str, courts: dict, hoy: date, cap: list[int]) -> bool:
    """Search one tribunal for the whole range. Returns False when the daily cap left rows pending.

    Raises when the search itself fails. ``cap`` is a one-item list with the opens left today.
    """
    filas = await driver.buscar(CORTE_TODOS, trib, b.desde, b.hasta)
    memo = _descartes_run(db, b)
    pendiente = False
    for fila in filas:
        if fila.fecha is None or not (b.desde <= fila.fecha <= b.hasta) or not pf.solo_civiles([fila]):
            continue
        existente = db.query(DemandaPublica.id).filter_by(rol=fila.rol, tribunal=fila.tribunal).first()
        if existente is not None:
            _vincular(db, b, existente[0])
            db.commit()
            continue
        if _descartada(memo, fila):
            continue
        if cap[0] <= 0:
            pendiente = True
            continue
        cap[0] -= 1
        _registrar_detalle(db, hoy)
        try:
            html = await driver.abrir_detalle(fila)
            litigantes = pf.parse_litigantes(html)
            if not pf.sin_abogado_demandado(litigantes):
                _descartar(db, memo, fila)
                continue
            modal = pf.parse_modal(html)
            texto = await _leer_texto(driver, pf.extraer_valor_demanda(html))
            d = DemandaPublica(
                rol=fila.rol,
                tribunal=fila.tribunal,
                court_id=courts.get(fila.tribunal.strip().lower()),
                corte=pf.CORTES.get(CORTE_TODOS, "Todas las cortes"),
                caratulado=modal.caratulado or fila.caratulado,
                fecha_ingreso=fila.fecha,
                texto_demanda=texto,
                litigantes=_litigantes_json(litigantes),
                encontrada_at=datetime.utcnow(),
            )
            db.add(d)
            db.flush()
            _vincular(db, b, d.id)
            b.guardadas += 1
        except IntegrityError:
            db.rollback()  # stored concurrently: same causa, never twice
            b = db.get(BusquedaPublica, b.id)
            otro = db.query(DemandaPublica.id).filter_by(rol=fila.rol, tribunal=fila.tribunal).first()
            if otro is not None:
                _vincular(db, b, otro[0])
        except Exception:
            db.rollback()
            b = db.get(BusquedaPublica, b.id)
            logger.exception("Publico fecha: row failed (%s)", fila.rol)
        db.commit()
    return not pendiente


async def procesar_busqueda(db: Session, driver, b: BusquedaPublica, *, hoy: date | None = None) -> dict:
    """Run (or resume) one search with corte "0" over its tribunals, desde..hasta in one call each.

    Resumes from ``tribunales_revisados`` and persists after every tribunal. Stops for today when
    the daily modal cap is exhausted (the search stays ``en_curso``). Ends ``lista`` or, when every
    search failed, ``fallida`` with ``ultimo_error``.
    """
    hoy = hoy or _chile_today()
    tribunales = _tribunales_de(db, b)
    b.estado = "en_curso"
    b.iniciada_at = b.iniciada_at or datetime.utcnow()
    b.tribunales_total = len(tribunales)
    db.commit()
    resumen = {"tope": False}
    if not tribunales:
        b.estado, b.ultimo_error, b.terminada_at = "fallida", "No hay tribunales para buscar.", datetime.utcnow()
        db.commit()
        return resumen
    courts = {c.name.strip().lower(): c.id for c in db.query(Court).all()}
    cap = [presupuesto_restante(db, hoy)]
    for trib in tribunales[b.tribunales_revisados :]:
        try:
            completo = await _buscar_tribunal(db, driver, b, trib, courts, hoy, cap)
        except Exception as exc:
            db.rollback()
            b = db.get(BusquedaPublica, b.id)
            logger.exception("Publico fecha: search failed (tribunal=%s)", trib)
            b.busquedas_fallidas += 1
            b.ultimo_error = _error_text(exc)
            completo = True
        else:
            b.busquedas_ok += 1
        if not completo:
            b.busquedas_ok -= 1  # re-searched on the next day: count it once
            db.commit()
            resumen["tope"] = True
            return resumen
        b.tribunales_revisados += 1
        db.commit()
    todo_fallo = b.busquedas_ok == 0 and b.busquedas_fallidas > 0
    b.estado = "fallida" if todo_fallo else "lista"
    b.terminada_at = datetime.utcnow()
    db.commit()
    return resumen
