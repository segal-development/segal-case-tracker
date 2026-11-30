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
from app.models.revision_publica import CausaRevisada, TribunalDiaRevisado
from app.models.tribunal_publico import TribunalPublico
from app.scrapper.pjud import publico_fecha as pf
from app.services import demanda_estructura as de
from app.services.pdf_text import extraer_texto_pdf

logger = logging.getLogger(__name__)

_LEDGER = "detalles_por_dia"  # {iso day: modal opens made that Chile day}
CORTE_TODOS = "0"  # PJUD "Todos": the corte is always all of them (S10)
CATALOGO_MAX_EDAD = timedelta(days=7)
DIAS_CERRADO = 3  # a tribunal+day older than this (Chile days) and fully reviewed is served from the DB
RECHEQUEO_SIN_ABOGADO = timedelta(days=7)  # a causa without lawyer is reopened only after this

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


def _dias(desde: date, hasta: date) -> list[date]:
    return [desde + timedelta(days=i) for i in range((hasta - desde).days + 1)]


def _tramos(dias: list[date]) -> list[tuple[date, date]]:
    """Contiguous runs of (sorted) days as (first, last)."""
    out: list[tuple[date, date]] = []
    for d in dias:
        if out and d - out[-1][1] == timedelta(days=1):
            out[-1] = (out[-1][0], d)
        else:
            out.append((d, d))
    return out


def _servir_desde_cache(db: Session, b: BusquedaPublica, trib: str, nombre: str | None, hoy: date) -> list[date]:
    """Link the stored causas of closed (reviewed, older than 3 days) days; return the days served.

    Needs the tribunal name (the stored causas carry the name, not the PJUD value): without it
    nothing is served and PJUD is queried.
    """
    if not nombre:
        return []
    candidatos = [d for d in _dias(b.desde, b.hasta) if (hoy - d).days > DIAS_CERRADO]
    if not candidatos:
        return []
    revisados = {
        f
        for (f,) in db.query(TribunalDiaRevisado.fecha).filter(
            TribunalDiaRevisado.tribunal_value == trib, TribunalDiaRevisado.fecha.in_(candidatos)
        )
    }
    if not revisados:
        return []
    ids = (
        db.query(DemandaPublica.id)
        .outerjoin(
            CausaRevisada,
            (CausaRevisada.rol == DemandaPublica.rol) & (CausaRevisada.tribunal == DemandaPublica.tribunal),
        )
        .filter(
            func.lower(func.trim(DemandaPublica.tribunal)) == nombre.strip().lower(),
            DemandaPublica.fecha_ingreso.in_(revisados),
            (CausaRevisada.id.is_(None)) | (CausaRevisada.tiene_abogado.is_(False)),
        )
        .all()
    )
    for (demanda_id,) in ids:
        _vincular(db, b, demanda_id)
    db.commit()
    return sorted(revisados)


def _upsert_revision(db: Session, fila, *, tiene_abogado: bool, demanda_id: int | None, at: datetime | None = None) -> None:
    rev = db.query(CausaRevisada).filter_by(rol=fila.rol, tribunal=fila.tribunal).one_or_none()
    if rev is None:
        rev = CausaRevisada(rol=fila.rol, tribunal=fila.tribunal)
        db.add(rev)
    rev.tiene_abogado = tiene_abogado
    rev.revisada_at = at or datetime.utcnow()
    rev.demanda_id = demanda_id


def _marcar_dias(db: Session, trib: str, dias: list[date]) -> None:
    ahora = datetime.utcnow()
    existentes = {
        r.fecha: r
        for r in db.query(TribunalDiaRevisado).filter(
            TribunalDiaRevisado.tribunal_value == trib, TribunalDiaRevisado.fecha.in_(dias)
        )
    }
    for d in dias:
        if d in existentes:
            existentes[d].revisado_at = ahora
        else:
            db.add(TribunalDiaRevisado(tribunal_value=trib, fecha=d, revisado_at=ahora))
    db.commit()


async def _procesar_filas(db, driver, b, filas, desde: date, hasta: date, courts: dict, hoy: date, cap: list[int]) -> bool:
    """Handle the C rows of one PJUD answer. Returns False when the cap left rows pending."""
    pendiente = False
    for fila in filas:
        if fila.fecha is None or not (desde <= fila.fecha <= hasta) or not pf.solo_civiles([fila]):
            continue
        rev = db.query(CausaRevisada).filter_by(rol=fila.rol, tribunal=fila.tribunal).one_or_none()
        if rev is not None and rev.tiene_abogado:
            continue
        existente = db.query(DemandaPublica.id).filter_by(rol=fila.rol, tribunal=fila.tribunal).first()
        if rev is None and existente is not None:  # stored before the revision cache existed
            _vincular(db, b, existente[0])
            _upsert_revision(db, fila, tiene_abogado=False, demanda_id=existente[0], at=None)
            db.commit()
            continue
        if rev is not None and rev.demanda_id is not None and datetime.utcnow() - rev.revisada_at <= RECHEQUEO_SIN_ABOGADO:
            _vincular(db, b, rev.demanda_id)
            db.commit()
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
                _upsert_revision(db, fila, tiene_abogado=True, demanda_id=None)
                db.commit()
                continue
            if existente is not None:  # rechecked after 7 days: still no lawyer
                _vincular(db, b, existente[0])
                _upsert_revision(db, fila, tiene_abogado=False, demanda_id=existente[0])
                db.commit()
                continue
            modal = pf.parse_modal(html)
            texto = await _leer_texto(driver, pf.extraer_valor_demanda(html))
            d = DemandaPublica(
                procedimiento=modal.procedimiento,
                materia=modal.materia or de.extraer_materia(texto),
                documento_codigo=de.extraer_documento_codigo(texto),
                petitorio=de.separar_petitorio(texto),
                rol=fila.rol,
                tribunal=fila.tribunal,
                court_id=courts.get(fila.tribunal.strip().lower()),
                corte=pf.CORTES.get(CORTE_TODOS, "Todas las cortes"),
                caratulado=modal.caratulado or fila.caratulado,
                fecha_ingreso=fila.fecha,
                texto_demanda=de.limpiar_texto(texto) or None,
                litigantes=_litigantes_json(litigantes),
                encontrada_at=datetime.utcnow(),
            )
            db.add(d)
            db.flush()
            _vincular(db, b, d.id)
            _upsert_revision(db, fila, tiene_abogado=False, demanda_id=d.id)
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


async def _buscar_tribunal(db, driver, b, trib: str, courts: dict, hoy: date, cap: list[int]) -> bool:
    """Search one tribunal over the days not already closed in the cache.

    Returns False when the daily cap left rows pending. Raises when the search itself fails.
    Only when every queried day was fully processed are those days marked as reviewed.
    ``cap`` is a one-item list with the opens left today.
    """
    nombre = db.query(TribunalPublico.nombre).filter_by(value=trib).scalar()
    servidos = set(_servir_desde_cache(db, b, trib, nombre, hoy))
    faltan = [d for d in _dias(b.desde, b.hasta) if d not in servidos]
    completo = True
    for desde, hasta in _tramos(faltan):
        filas = await driver.buscar(CORTE_TODOS, trib, desde, hasta)
        if not await _procesar_filas(db, driver, b, filas, desde, hasta, courts, hoy, cap):
            completo = False
    if completo and faltan:
        _marcar_dias(db, trib, faltan)
    return completo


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
