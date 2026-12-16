"""PJUD public "Búsqueda por Fecha" on request: keep C causas whose demandado has no lawyer.

The driver (``PublicoFechaDriver`` or a fake) does all the browsing; this module owns the
rules (S3 C-only, S4/L8 no defendant lawyer, S5 what is stored, S7 daily cap), the tribunal
catalogue and the processing of one ``BusquedaPublica`` (S8-S12).

S28, two phases: the listing (``procesar_busqueda``) saves every C row of PJUD's answer as a
``por_confirmar`` candidate without opening any modal; the confirmation queue
(``confirmar_pendientes``) then opens each candidate's modal. S29: the confirmation never reads the
PDF; a PDF requested from the page (``pdf_solicitado_at``) is read right after a fresh modal (its PJUD
token expires in 1 h, S27) and stored privately through the storage service, before any confirmation.
S30: once nothing is left to confirm or request, the automatic PDF queue (``descargar_pdfs_automaticos``)
reads the PDF of every confirmed causa without one through the same modal + PDF + storage + extractor
steps, with a backoff for the ones that fail.
S32: the station works ONE search at a time (``trabajar_busqueda_activa``): the one chosen through the
link, else the oldest search that still has work. Each of its causas is completed in one pass (modal,
confirmation, then the PDF + extractor with that same modal's token) before the next search starts.
Manual PDF requests of any search still go first; a failed confirmation backs off like a failed PDF.
The S28/S30 queues above keep serving what no search owns (causas linked to no search).
S33 (supersedes S32.2's two phases): only ROLs that start with "C-" (``pf.es_rol_c`` / ``rol_c_sql``) are
stored, worked or counted. Each C causa of the active search is opened ONCE: the modal gives the abogado
result, and its "Texto Demanda" PDF is read right away with that modal's token, with or without a lawyer
(a ``con_abogado`` causa keeps its PDF but no RUTs nor text). A causa without Texto Demanda is marked.
The daily modal cap is a ledger kept in a ``BusquedaFechaRun`` row per Chile day (corte ``"0"``).
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import Text, and_, cast, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.models.busqueda_fecha_run import BusquedaFechaRun
from app.models.busqueda_publica import ESTADOS_ACTIVOS, TODOS, BusquedaPublica, BusquedaPublicaDemanda
from app.models.court import Court
from app.models.demanda_publica import CON_ABOGADO, CONFIRMADA, POR_CONFIRMAR, DemandaPublica, pdf_estado
from app.models.revision_publica import CausaRevisada, TribunalDiaRevisado
from app.models.tribunal_publico import TribunalPublico
from app.scrapper.pjud import publico_fecha as pf
from app.scrapper.pjud.exceptions import PJUDBlockedError
from app.services import demanda_estructura as de
from app.services import storage_service
from app.services.pdf_text import extraer_texto_pdf

logger = logging.getLogger(__name__)

_LEDGER = "detalles_por_dia"  # {iso day: modal opens made that Chile day}
_LEDGER_HORA = "acciones_por_hora"  # {"YYYY-MM-DDTHH" Chile hour: public PJUD actions made that hour} (S22.2)
_LEDGER_LISTADO_HORA = "listado_por_hora"  # {Chile hour: the listing's share of those actions} (S34.1)
_LEDGER_PDF = "pdf_ilegibles"  # {demanda id: unreadable reads of its requested PDF} (S29.3)

__all__ = ["pdf_estado"]  # S29.4, re-exported for the station code and its tests
JITTER = 0.25
CORTE_TODOS = "0"  # PJUD "Todos": the corte is always all of them (S10)
CATALOGO_MAX_EDAD = timedelta(days=7)
DIAS_CERRADO = 3  # a tribunal+day older than this (Chile days) and fully reviewed is served from the DB
MAX_INTENTOS_TRIBUNAL = 3  # attempts per failed tribunal before it is given up (S21.4)
FRENO_FALLOS_SEGUIDOS = 3  # consecutive failed tribunals that stop a run (S21.3)
PAUSA_FRENO = timedelta(minutes=30)
RECHEQUEO_SIN_ABOGADO = timedelta(days=7)  # a causa without lawyer is reopened only after this

_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}")  # JWT-like detalle token


def rol_c_sql():
    """S33.1: SQL twin of ``pf.es_rol_c`` (case-sensitive in SQLite and PostgreSQL, unlike LIKE)."""
    return func.substr(func.trim(DemandaPublica.rol), 1, 2) == "C-"


def _error_text(exc: BaseException) -> str:
    """``"<Class>: <first 200 chars of the message>"`` with token-looking strings removed."""
    msg = _TOKEN_RE.sub("[token]", str(exc))[:200]
    return f"{type(exc).__name__}: {msg}"


def _litigantes_json(litigantes: list[pf.Litigante]) -> list[dict]:
    """participante / persona / nombre only — never the RUT."""
    return [{"participante": x.participante, "persona": x.persona, "nombre": x.nombre} for x in litigantes]


def _partes_rut_json(litigantes: list[pf.Litigante]) -> list[dict]:
    """S24.1: rol / nombre / rut of every party. Excel only; never returned by the screen endpoints."""
    return [
        {"rol": (x.participante or "").strip(), "nombre": (x.nombre or "").strip(), "rut": (x.rut or "").strip()}
        for x in litigantes
    ]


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


SIN_TOPE_DIARIO = 10**9  # what is "left" when PUBLICO_FECHA_MAX_DETALLES is 0 (no daily cap, S3.1)


def presupuesto_restante(db: Session, hoy: date) -> int:
    """Modal opens left on Chile day ``hoy``; a cap of 0 (or less) means no daily cap."""
    tope = int(settings.PUBLICO_FECHA_MAX_DETALLES)
    if tope <= 0:
        return SIN_TOPE_DIARIO
    return max(0, tope - detalles_usados_hoy(db, hoy))


class _SinPresupuestoHora(Exception):
    """The hour's budget of PJUD actions is spent: stop the run cleanly (not a failure)."""


class _SinPresupuestoListado(_SinPresupuestoHora):
    """S34.1: the listing's own share of the hour is spent; the rest of the hour stays for the active search."""


def _hora_chile(t: datetime) -> datetime:
    """Naive UTC ``t`` → naive Chile wall-clock time."""
    from zoneinfo import ZoneInfo

    return t.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("America/Santiago")).replace(tzinfo=None)


def _clave_hora(t: datetime) -> str:
    return _hora_chile(t).strftime("%Y-%m-%dT%H")


def _acciones_hora(db: Session, t: datetime, ledger: str) -> int:
    key = _clave_hora(t)
    total = 0
    for (cont,) in db.query(BusquedaFechaRun.contadores).all():
        total += int(((cont or {}).get(ledger) or {}).get(key, 0))
    return total


def acciones_usadas_hora(db: Session, t: datetime) -> int:
    """Public PJUD actions already made in the Chile hour of ``t``, summed from the persisted runs."""
    return _acciones_hora(db, t, _LEDGER_HORA)


def acciones_listado_hora(db: Session, t: datetime) -> int:
    """S34.1: the listing's searches among those actions (already counted in ``acciones_usadas_hora``)."""
    return _acciones_hora(db, t, _LEDGER_LISTADO_HORA)


def _registrar_accion(db: Session, hoy: date, t: datetime, *, listado: bool = False) -> None:
    """Count one public PJUD action in the Chile hour of ``t`` (committed, so a crash keeps it); a
    listing search is also counted in the listing's own share (S34.1)."""
    run = db.query(BusquedaFechaRun).filter_by(fecha=hoy, corte=CORTE_TODOS).one_or_none()
    if run is None:
        run = BusquedaFechaRun(
            fecha=hoy, corte=CORTE_TODOS, status="done", contadores={}, started_at=datetime.utcnow()
        )
        db.add(run)
    key = _clave_hora(t)
    contadores = dict(run.contadores or {})
    for nombre in (_LEDGER_HORA, _LEDGER_LISTADO_HORA) if listado else (_LEDGER_HORA,):
        ledger = dict(contadores.get(nombre) or {})
        ledger[key] = int(ledger.get(key, 0)) + 1
        contadores[nombre] = ledger
    run.contadores = contadores
    db.commit()


class _Ritmo:
    """Injectable pace: sleep, jitter source and clock, plus the hourly action budget."""

    def __init__(self, hoy: date, sleep=None, rng=None, reloj=None):
        self.hoy = hoy
        self.sleep = sleep or asyncio.sleep
        self.rng = rng or random
        self.reloj = reloj or datetime.utcnow

    async def pausar(self, base: int) -> None:
        if int(base) > 0:
            await self.sleep(base * self.rng.uniform(1 - JITTER, 1 + JITTER))

    def reservar(self, db: Session, *, bloquear: bool = True, listado: bool = False) -> None:
        """Count one action; raise when the hour's budget is already spent (``bloquear``). A listing search
        (``listado``) also needs room in the listing's own share (S34.1), checked after the total."""
        t = self.reloj()
        tope = int(settings.PUBLICO_MAX_ACCIONES_HORA)
        if bloquear and tope > 0 and acciones_usadas_hora(db, t) >= tope:
            raise _SinPresupuestoHora
        tope_listado = int(settings.PUBLICO_LISTADO_MAX_ACCIONES_HORA)
        if listado and tope_listado > 0 and acciones_listado_hora(db, t) >= tope_listado:
            raise _SinPresupuestoListado
        _registrar_accion(db, self.hoy, t, listado=listado)

    def proxima_hora(self) -> datetime:
        return self.reloj().replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)

    def proxima_medianoche(self) -> datetime:
        """Next 00:00 America/Santiago after now, as naive UTC (DST-safe through zoneinfo)."""
        from zoneinfo import ZoneInfo

        chile = ZoneInfo("America/Santiago")
        local = self.reloj().replace(tzinfo=UTC).astimezone(chile)
        manana = datetime.combine(local.date() + timedelta(days=1), time.min, tzinfo=chile)
        return manana.astimezone(UTC).replace(tzinfo=None)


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
#: S2: the search waits while this many of the latest sync runs ended ``failed``.
SEGUIMIENTO_FALLOS_SEGUIDOS = 3


def seguimiento_fallando(db: Session) -> bool:
    """True when the last 3 sync runs of the last 6 hours all ended ``failed`` or cut by timeouts.

    A ``partial`` run stopped by per-case timeouts counts too (L10): the background search then
    yields so it never takes pace from tracking. Only recent runs count, so stale failures never
    stall the search forever.
    """
    from app.models.sync_history import SyncHistory

    desde = datetime.utcnow() - timedelta(hours=6)
    ultimos = (
        db.query(SyncHistory.status, SyncHistory.error_message)
        .filter(SyncHistory.started_at >= desde)
        .order_by(SyncHistory.started_at.desc(), SyncHistory.id.desc())
        .limit(SEGUIMIENTO_FALLOS_SEGUIDOS)
        .all()
    )
    return len(ultimos) == SEGUIMIENTO_FALLOS_SEGUIDOS and all(_en_problemas(s, e) for s, e in ultimos)


def _en_problemas(estado: str, error: str | None) -> bool:
    return estado == "failed" or (estado == "partial" and "per-case timeout" in (error or ""))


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
def siguiente_busqueda(db: Session, ahora: datetime | None = None) -> BusquedaPublica | None:
    """Oldest pendiente / en_curso search that is not paused by the brake (S21.3)."""
    ahora = ahora or datetime.utcnow()
    return (
        db.query(BusquedaPublica)
        .filter(
            BusquedaPublica.estado.in_(ESTADOS_ACTIVOS),
            or_(BusquedaPublica.pausa_hasta.is_(None), BusquedaPublica.pausa_hasta <= ahora),
        )
        .order_by(BusquedaPublica.id)
        .first()
    )


def _tribunales_de(db: Session, b: BusquedaPublica) -> list[str]:
    if list(b.tribunales or []) == [TODOS]:
        return [v for (v,) in db.query(TribunalPublico.value).order_by(TribunalPublico.id).all()]
    return [str(v) for v in (b.tribunales or [])]


def _contar_encontradas(db: Session, busqueda_id: int) -> int:
    """Linked causas that are not ``con_abogado`` (S28.2: those never count as encontradas)."""
    return (
        db.query(func.count(BusquedaPublicaDemanda.id))
        .join(DemandaPublica, DemandaPublica.id == BusquedaPublicaDemanda.demanda_id)
        .filter(
            BusquedaPublicaDemanda.busqueda_id == busqueda_id,
            DemandaPublica.estado_confirmacion != CON_ABOGADO,
            rol_c_sql(),
        )
        .scalar()
        or 0
    )


def _vincular(db: Session, b: BusquedaPublica, demanda_id: int) -> None:
    exists = db.query(BusquedaPublicaDemanda.id).filter_by(busqueda_id=b.id, demanda_id=demanda_id).first()
    if exists is None:
        db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=demanda_id))
    db.flush()
    b.encontradas = _contar_encontradas(db, b.id)


def _recontar_busquedas(db: Session, demanda_id: int) -> None:
    """Refresh ``encontradas`` of every search linked to a causa whose state just changed."""
    db.flush()
    ids = [i for (i,) in db.query(BusquedaPublicaDemanda.busqueda_id).filter_by(demanda_id=demanda_id)]
    for b in db.query(BusquedaPublica).filter(BusquedaPublica.id.in_(ids)) if ids else []:
        b.encontradas = _contar_encontradas(db, b.id)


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
            DemandaPublica.estado_confirmacion != CON_ABOGADO,
            rol_c_sql(),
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


def _listar_fila(db: Session, b: BusquedaPublica, fila, courts: dict) -> None:
    """S28.1: one C row of the listing. New → ``por_confirmar`` candidate; stored → linked.

    A causa known with a lawyer is never saved nor linked. A confirmed causa reviewed more than
    7 days ago goes back to ``por_confirmar`` (S14.3 re-check, done by the confirmation queue).
    """
    rev = db.query(CausaRevisada).filter_by(rol=fila.rol, tribunal=fila.tribunal).one_or_none()
    d = db.query(DemandaPublica).filter_by(rol=fila.rol, tribunal=fila.tribunal).one_or_none()
    if d is None:
        if rev is not None and rev.tiene_abogado:
            return
        d = DemandaPublica(
            rol=fila.rol,
            tribunal=fila.tribunal,
            court_id=courts.get(fila.tribunal.strip().lower()),
            corte=pf.CORTES.get(CORTE_TODOS, "Todas las cortes"),
            caratulado=fila.caratulado,  # PJUD's listing carátula (cut at ~25 chars); the modal completes it
            fecha_ingreso=fila.fecha,
            texto_demanda=None,
            litigantes=[],
            estado_confirmacion=POR_CONFIRMAR,
            encontrada_at=datetime.utcnow(),
        )
        db.add(d)
        db.flush()
        _vincular(db, b, d.id)
        b.guardadas += 1
        return
    if d.estado_confirmacion == CON_ABOGADO or (rev is not None and rev.tiene_abogado):
        return
    _vincular(db, b, d.id)
    if d.estado_confirmacion != CONFIRMADA:
        return
    if rev is None:  # stored before the revision cache existed
        _upsert_revision(db, fila, tiene_abogado=False, demanda_id=d.id)
    elif datetime.utcnow() - rev.revisada_at > RECHEQUEO_SIN_ABOGADO and not _marcada(d):
        d.estado_confirmacion = POR_CONFIRMAR


def _listar_filas(db: Session, b: BusquedaPublica, filas, desde: date, hasta: date, courts: dict) -> None:
    """S28.1: save the C rows of one PJUD answer as candidates and link them. Never opens a modal."""
    for fila in filas:
        if fila.fecha is None or not (desde <= fila.fecha <= hasta) or not pf.solo_civiles([fila]):
            continue
        try:
            _listar_fila(db, b, fila, courts)
            db.commit()
        except IntegrityError:
            db.rollback()  # stored concurrently: same causa, never twice
            b = db.get(BusquedaPublica, b.id)
            otro = db.query(DemandaPublica).filter_by(rol=fila.rol, tribunal=fila.tribunal).first()
            if otro is not None and otro.estado_confirmacion != CON_ABOGADO:
                _vincular(db, b, otro.id)
                db.commit()


async def _buscar_tribunal(db, driver, b, trib: str, courts: dict, hoy: date, ritmo: _Ritmo) -> None:
    """List one tribunal over the days not already closed in the cache. Raises when the search fails.

    Every queried day is marked reviewed (listed) once all its rows are saved as candidates.
    """
    nombre = db.query(TribunalPublico.nombre).filter_by(value=trib).scalar()
    servidos = set(_servir_desde_cache(db, b, trib, nombre, hoy))
    faltan = [d for d in _dias(b.desde, b.hasta) if d not in servidos]
    for desde, hasta in _tramos(faltan):
        ritmo.reservar(db, listado=True)
        filas = await driver.buscar(CORTE_TODOS, trib, desde, hasta)
        _listar_filas(db, b, filas, desde, hasta, courts)
    if faltan:
        _marcar_dias(db, trib, faltan)


def _registrar_fallo(b: BusquedaPublica, trib: str, exc: BaseException) -> None:
    detalle = dict(b.tribunales_fallidos_detalle or {})
    previo = detalle.get(trib) or {}
    err = _error_text(exc)
    detalle[trib] = {"intentos": int(previo.get("intentos", 0)) + 1, "ultimo_error": err}
    b.tribunales_fallidos_detalle = detalle
    b.tribunales_fallidos = len(detalle)
    b.busquedas_fallidas += 1
    b.ultimo_error = err


def _registrar_exito(b: BusquedaPublica, trib: str) -> None:
    detalle = dict(b.tribunales_fallidos_detalle or {})
    detalle.pop(trib, None)
    b.tribunales_fallidos_detalle = detalle
    b.tribunales_fallidos = len(detalle)
    b.busquedas_ok += 1
    b.tribunales_revisados += 1


def _reintentables(b: BusquedaPublica, tribunales: list[str]) -> list[str]:
    return [
        v
        for v, d in (b.tribunales_fallidos_detalle or {}).items()
        if int((d or {}).get("intentos", 0)) < MAX_INTENTOS_TRIBUNAL and v in tribunales
    ]


# --- estacion-resiliencia S3.3: one search per date range ----------------------------------------
_UNICA = "busqueda_unica"  # {busqueda id: True (single search used) / False (refused, per-tribunal loop)}
#: A single-search answer whose row count is a multiple of this looks cut by a PJUD result cap.
UNICA_CONTEO_REDONDO = 100


def _unica_estado(db: Session, busqueda_id: int) -> bool | None:
    """What the single search did for this search so far (None = never answered)."""
    estado = None
    for (cont,) in db.query(BusquedaFechaRun.contadores).all():
        valor = ((cont or {}).get(_UNICA) or {}).get(str(busqueda_id))
        if valor is not None:
            estado = bool(valor) if estado is None else (estado and bool(valor))
    return estado


def _registrar_unica(db: Session, hoy: date, busqueda_id: int, usada: bool) -> None:
    """Record in the day's run counters whether the single search was used (observability)."""
    run = db.query(BusquedaFechaRun).filter_by(fecha=hoy, corte=CORTE_TODOS).one_or_none()
    if run is None:
        run = BusquedaFechaRun(
            fecha=hoy, corte=CORTE_TODOS, status="done", contadores={}, started_at=datetime.utcnow()
        )
        db.add(run)
    marcas = dict((run.contadores or {}).get(_UNICA) or {})
    marcas[str(busqueda_id)] = bool(usada)
    run.contadores = {**(run.contadores or {}), _UNICA: marcas}
    db.commit()


def _unica_sospechosa(filas: list, catalogo: int) -> str | None:
    """Why a single-search answer cannot be trusted as complete, or None.

    No PJUD result cap is documented, so a round count (multiple of 100, including 0) or rows
    from a single tribunal while the catalogue has several are treated as refused: the
    per-tribunal loop then covers the range with no loss.
    """
    if len(filas) % UNICA_CONTEO_REDONDO == 0:
        return f"{len(filas)} rows (possible PJUD result cap)"
    if catalogo > 1 and len({(f.tribunal or "").strip().lower() for f in filas}) <= 1:
        return "rows from a single tribunal"
    return None


class _UnicaRechazada(Exception):
    """PJUD refused (or cut) the single search: fall back to the per-tribunal loop."""


def _esperar_proxima_hora(db: Session, busqueda_id: int, ritmo: _Ritmo, resumen: dict,
                          exc: _SinPresupuestoHora) -> None:
    """The hour's budget (``tope_hora``) or the listing's own share of it (``tope_listado``, S34.1) is
    spent: the search stays ``en_curso`` and waits for the next hour. Not a failure."""
    db.rollback()
    b = db.get(BusquedaPublica, busqueda_id)
    b.estado = "en_curso"
    b.pausa_hasta = ritmo.proxima_hora()
    db.commit()
    resumen["tope_listado" if isinstance(exc, _SinPresupuestoListado) else "tope_hora"] = True


async def _busqueda_unica(db, driver, b, tribunales: list[str], courts: dict, hoy: date, ritmo: _Ritmo) -> None:
    """S3.3: corte "Todos" and no tribunal, one call per run of days not closed in the cache.

    Raises ``_UnicaRechazada`` when PJUD refused it (validation popup, error, no response) or the
    answer looks cut. Once every row is saved as a candidate the days are marked reviewed for every
    catalogue tribunal.
    """
    nombres = dict(db.query(TribunalPublico.value, TribunalPublico.nombre).all())
    servidos = [set(_servir_desde_cache(db, b, t, nombres.get(t), hoy)) for t in tribunales]
    cerrados = set.intersection(*servidos) if servidos else set()
    faltan = [d for d in _dias(b.desde, b.hasta) if d not in cerrados]
    for desde, hasta in _tramos(faltan):
        ritmo.reservar(db, listado=True)
        try:
            filas = await driver.buscar_todos(desde, hasta)
        except (PJUDBlockedError, _SinPresupuestoHora):
            raise
        except Exception as exc:
            raise _UnicaRechazada(_error_text(exc)) from exc
        motivo = _unica_sospechosa(filas, len(tribunales))
        if motivo:
            raise _UnicaRechazada(motivo)
        if _unica_estado(db, b.id) is not True:
            _registrar_unica(db, hoy, b.id, True)
        _listar_filas(db, b, filas, desde, hasta, courts)
    if faltan:
        for t in tribunales:
            _marcar_dias(db, t, faltan)


async def procesar_busqueda(
    db: Session,
    driver,
    b: BusquedaPublica,
    *,
    hoy: date | None = None,
    ahora: datetime | None = None,
    sleep=None,
    rng=None,
    reloj=None,
    entre_tribunales=None,
) -> dict:
    """S28.1 listing phase: run (or resume) one search with corte "0" over its tribunals.

    Each tribunal is searched over desde..hasta in one call and every C row is saved right away as a
    ``por_confirmar`` candidate linked to the search (no modal: the confirmation queue opens them,
    ``confirmar_pendientes``). ``tribunales_revisados`` counts the tribunals listed. Failed ones are
    recorded in ``tribunales_fallidos_detalle`` and retried in later runs (max 3 attempts each);
    because every tribunal is either listed or failed once processed, ``revisados + len(fallidos)`` is
    the position of the first never-attempted tribunal. After 3 consecutive failures the run stops
    and the search waits 30 minutes (``pausa_hasta``). Ends ``lista`` when every tribunal is listed;
    ``incompleta`` when the rest exhausted their attempts. Slow pace (S22): a jittered pause between
    tribunals and one hourly-budget action per search; when the budget is spent the search stays
    ``en_curso`` with ``pausa_hasta`` at the start of the next hour.

    S3.3: a "todos" search first tries ONE search with corte "Todos" and no tribunal
    (``driver.buscar_todos``). If PJUD refuses it, the per-tribunal loop runs instead (and the
    refusal is remembered for this search); on success every catalogue tribunal is listed.
    ``resumen["busqueda_unica"]`` says whether the single search was used. ``resumen["tope"]`` is
    always False: the daily modal cap only applies to the confirmation queue.

    S34.1: the listing's searches also count in its own hourly share (``PUBLICO_LISTADO_MAX_ACCIONES_HORA``);
    when that share is spent the search waits for the next hour like above, but with
    ``resumen["tope_listado"]`` (the hour's total budget still has room for the active search).
    ``entre_tribunales(base)`` replaces the plain pause between tribunals: the station spends it on the
    active search (``TrabajoActivo.entre_tribunales``). It runs outside the tribunal's error handling, so
    nothing it does is ever recorded as a failed tribunal; a PJUD block still propagates.
    """
    hoy = hoy or _chile_today()
    ahora_dado = ahora is not None
    ahora = ahora or datetime.utcnow()
    ritmo = _Ritmo(hoy, sleep, rng, reloj or ((lambda: ahora) if ahora_dado else None))
    pausa = entre_tribunales or ritmo.pausar
    tribunales = _tribunales_de(db, b)
    b.estado = "en_curso"
    b.iniciada_at = b.iniciada_at or datetime.utcnow()
    b.tribunales_total = len(tribunales)
    b.pausa_hasta = None
    db.commit()
    resumen = {"tope": False, "busqueda_unica": False}
    if not tribunales:
        b.estado, b.ultimo_error, b.terminada_at = "fallida", "No hay tribunales para buscar.", datetime.utcnow()
        db.commit()
        return resumen
    courts = {c.name.strip().lower(): c.id for c in db.query(Court).all()}
    posicion = b.tribunales_revisados + len(b.tribunales_fallidos_detalle or {})
    cola = tribunales[posicion:] + [v for v in _reintentables(b, tribunales) if v not in tribunales[posicion:]]
    if (
        list(b.tribunales or []) == [TODOS]
        and posicion == 0
        and hasattr(driver, "buscar_todos")
        and _unica_estado(db, b.id) is not False
    ):
        try:
            await _busqueda_unica(db, driver, b, tribunales, courts, hoy, ritmo)
        except _SinPresupuestoHora as exc:
            _esperar_proxima_hora(db, b.id, ritmo, resumen, exc)
            resumen["busqueda_unica"] = _unica_estado(db, b.id) is True
            return resumen
        except PJUDBlockedError:
            db.rollback()  # PJUD block (S1): not a refusal; the scheduler pauses
            raise
        except _UnicaRechazada as exc:
            db.rollback()
            b = db.get(BusquedaPublica, b.id)
            logger.warning("Publico fecha: single search refused, per-tribunal loop (%s)", exc)
            _registrar_unica(db, hoy, b.id, False)
        else:
            resumen["busqueda_unica"] = True
            b.tribunales_fallidos_detalle = {}
            b.tribunales_fallidos = 0
            b.tribunales_revisados = len(tribunales)
            b.busquedas_ok += 1
            db.commit()
            cola = []
    seguidos = 0
    for i, trib in enumerate(cola):
        if i > 0:
            await pausa(settings.PUBLICO_PAUSA_TRIBUNAL_S)
        try:
            await _buscar_tribunal(db, driver, b, trib, courts, hoy, ritmo)
        except _SinPresupuestoHora as exc:
            _esperar_proxima_hora(db, b.id, ritmo, resumen, exc)
            return resumen
        except PJUDBlockedError:
            db.rollback()  # PJUD block (S1): not the search's fault; the scheduler pauses
            raise
        except Exception as exc:
            db.rollback()
            b = db.get(BusquedaPublica, b.id)
            logger.exception("Publico fecha: search failed (tribunal=%s)", trib)
            _registrar_fallo(b, trib, exc)
            db.commit()
            seguidos += 1
            if seguidos >= FRENO_FALLOS_SEGUIDOS:
                break
            continue
        seguidos = 0
        _registrar_exito(b, trib)
        db.commit()
    fallidos = dict(b.tribunales_fallidos_detalle or {})
    quedan_nuevos = b.tribunales_revisados + len(fallidos) < len(tribunales)
    if not quedan_nuevos and not _reintentables(b, tribunales):
        b.estado = "incompleta" if fallidos else "lista"
        if not fallidos:
            b.ultimo_error = None
        b.terminada_at = datetime.utcnow()
    else:
        b.pausa_hasta = ahora + PAUSA_FRENO
        resumen["pausa"] = True
    db.commit()
    return resumen


# --- S27.1 demand PDF: read right after its modal, stored privately ----------------------------
def _como_pdf(data: bytes | None) -> bytes | None:
    """The bytes when they are a PDF (``%PDF`` header in the first KB), else ``None``."""
    if not data or b"%PDF" not in data[:1024]:
        return None
    return data


def _subir_pdf(d: DemandaPublica, data: bytes) -> bool:
    """Upload the PDF under ``demandas-publicas/<id>.pdf`` and keep its key. False when it failed."""
    clave = storage_service.demanda_publica_pdf_key(d.id)
    try:
        storage_service.get_storage_backend().upload(data, clave, "application/pdf")
    except Exception as exc:
        logger.warning("Publico fecha: PDF upload failed, causa kept without PDF (demanda %s, %s)", d.id, _error_text(exc))
        return False
    d.pdf_storage_key = clave
    return True


async def _leer_pdf(db: Session, driver, ritmo: _Ritmo, valor: str) -> bytes | None:
    """Read the demand PDF with a fresh modal token. ``None`` when it failed or is not a PDF.

    The read is counted in the hourly ledger but never blocks: its modal is already paid and the
    token expires in 1 h. A PJUD block propagates.
    """
    ritmo.reservar(db, bloquear=False)
    try:
        return _como_pdf(await driver.descargar_demanda(valor))
    except PJUDBlockedError:
        raise
    except Exception as exc:
        logger.warning("Publico fecha: PDF read failed (%s)", _error_text(exc))
        return None


def _guardar_pdf(d: DemandaPublica, data: bytes) -> bool:
    """Store the PDF and parse its text, structure and monto (parsed even when the upload failed)."""
    subido = _subir_pdf(d, data)
    _aplicar_texto(d, _texto_pdf(data))
    return subido


# --- S28.2 confirmation queue (merges the S24.4 + S27.4 backfill) ----------------------------------
#: Done markers, never retried: ``pdf_storage_key`` "" (PJUD no longer returns the causa, or its PDF
#: stayed unreadable after its one retry) and ``partes_rut`` [] (PJUD no longer returned it; a saved
#: causa always has at least one DDO., so [] never means "no parties"). On a ``por_confirmar`` row
#: they mean "no disponible" (``no_disponible``).
SIN_PDF = ""
#: One tribunal search of the queue covers the older candidates of that tribunal up to this far back
#: (a PJUD range is at most 31 days, both ends included).
VENTANA_BUSQUEDA = timedelta(days=30)


def _valor_tribunal(db: Session) -> dict[str, str]:
    """Lower-cased tribunal name -> PJUD value, from the catalogue."""
    return {n.strip().lower(): v for v, n in db.query(TribunalPublico.value, TribunalPublico.nombre).all()}


def _marcada(d: DemandaPublica) -> bool:
    return d.pdf_storage_key == SIN_PDF or d.partes_rut == []


def no_disponible(d: DemandaPublica) -> bool:
    """S28.2: a candidate PJUD no longer returns. It stays ``por_confirmar`` and is never retried."""
    return d.estado_confirmacion == POR_CONFIRMAR and _marcada(d)


def _pedido(d: DemandaPublica) -> bool:
    """S29.3: the PDF was requested from the page and is neither stored nor marked yet."""
    return d.pdf_solicitado_at is not None and d.pdf_storage_key is None and d.estado_confirmacion != CON_ABOGADO


def _pendiente(d: DemandaPublica) -> bool:
    """Work of the one confirmation queue.

    A requested PDF → modal + PDF (S29.3). ``por_confirmar`` → open its modal (S29.1: no PDF).
    ``confirmada_sin_abogado`` lacking RUTs → complete them by its modal only. A confirmed row lacking
    only its PDF is not work until it is requested. ``con_abogado`` and marked rows → never.
    """
    if _pedido(d):
        return True
    if d.estado_confirmacion == CON_ABOGADO or _marcada(d):
        return False
    if d.estado_confirmacion == POR_CONFIRMAR:
        return True
    return d.partes_rut is None


def _en_espera(reintento_at: datetime | None, ahora: datetime) -> bool:
    """S30.4/S32.4: inside its backoff, the causa is not work yet."""
    return reintento_at is not None and reintento_at > ahora


def _cola(db: Session, ahora: datetime | None = None) -> list[tuple[DemandaPublica, str]]:
    """Pending causas (``_pendiente``) with a day and a searchable tribunal, unordered.

    S32.4: a candidate whose confirmation failed is left out until its backoff ends (a requested PDF
    never waits: S29 keeps its priority).
    """
    ahora = ahora or datetime.utcnow()
    valores = _valor_tribunal(db)
    filas = (
        db.query(DemandaPublica)
        .filter(
            DemandaPublica.estado_confirmacion != CON_ABOGADO,
            DemandaPublica.fecha_ingreso.isnot(None),
            or_(
                DemandaPublica.estado_confirmacion == POR_CONFIRMAR,
                DemandaPublica.partes_rut.is_(None),
                and_(DemandaPublica.pdf_solicitado_at.isnot(None), DemandaPublica.pdf_storage_key.is_(None)),
            ),
        )
        .all()
    )
    return [
        (d, valores[d.tribunal.strip().lower()])
        for d in filas
        if _pendiente(d)
        and pf.es_rol_c(d.rol)  # S33.1
        and d.tribunal.strip().lower() in valores
        and (_pedido(d) or not _en_espera(d.confirmacion_reintento_at, ahora))
    ]


def _prioritarias(db: Session) -> set[int]:
    """S28.3: ids of causas linked to a search whose priority tribunals or demandantes they match.

    A demandante matches as case-insensitive text on the carátula (the listing one, and the full one
    rebuilt from the litigantes once confirmed).
    """
    valores = _valor_tribunal(db)
    out: set[int] = set()
    for b in db.query(BusquedaPublica).all():
        tribs = {str(v) for v in (b.prioridad_tribunales or [])}
        textos = [str(t).strip().lower() for t in (b.prioridad_demandantes or []) if str(t or "").strip()]
        if not tribs and not textos:
            continue
        filas = (
            db.query(DemandaPublica.id, DemandaPublica.tribunal, DemandaPublica.caratulado, DemandaPublica.litigantes)
            .join(BusquedaPublicaDemanda, BusquedaPublicaDemanda.demanda_id == DemandaPublica.id)
            .filter(BusquedaPublicaDemanda.busqueda_id == b.id)
            .all()
        )
        for did, trib, car, lit in filas:
            caratula = f"{car or ''} {de.caratula_completa(car, lit)}".lower()
            if valores.get((trib or "").strip().lower()) in tribs or any(t in caratula for t in textos):
                out.add(did)
    return out


def _pendientes_pjud(db: Session, ahora: datetime | None = None) -> list[tuple[DemandaPublica, str]]:
    """The queue in order: requested PDFs first, oldest request first (S29.3); then the confirmation,
    priority matches first (S28.3), then newest fecha de ingreso."""
    cola = _cola(db, ahora)
    prio = _prioritarias(db) if cola else set()

    def orden(x: tuple[DemandaPublica, str]) -> tuple:
        d, valor = x
        if _pedido(d):
            return (0, d.pdf_solicitado_at, False, 0, "", d.id)
        return (1, datetime.min, d.id not in prio, -d.fecha_ingreso.toordinal(), valor, d.id)

    cola.sort(key=orden)
    return cola


def hay_por_confirmar(db: Session, ahora: datetime | None = None) -> bool:
    return bool(_cola(db, ahora))


def _hay_presupuesto(db: Session, hoy: date, ahora: datetime | None = None) -> bool:
    """Both the daily modal cap and the hourly action budget have room."""
    tope = int(settings.PUBLICO_MAX_ACCIONES_HORA)
    if presupuesto_restante(db, hoy) <= 0:
        return False
    return not (tope > 0 and acciones_usadas_hora(db, ahora or datetime.utcnow()) >= tope)


def confirmacion_con_presupuesto(db: Session, hoy: date, ahora: datetime | None = None) -> bool:
    """True when the queue has work and both the daily and the hourly budgets have room."""
    return _hay_presupuesto(db, hoy, ahora) and hay_por_confirmar(db, ahora)


# Former names of the S24.4/S27.4 backfill, now the one confirmation queue.
hay_pendientes_backfill = hay_por_confirmar
backfill_con_presupuesto = confirmacion_con_presupuesto


def _completar_montos(db: Session) -> None:
    """Monto from the stored text: no PJUD call. Never guesses (None stays None)."""
    for d in db.query(DemandaPublica).filter(DemandaPublica.monto.is_(None), DemandaPublica.texto_demanda.isnot(None)):
        monto = de.extraer_monto(d.texto_demanda)
        if monto is not None:
            d.monto = monto
    db.commit()


def _aplicar_texto(d: DemandaPublica, texto: str | None) -> None:
    """Store the read PDF text and what is derived from it (never overwrites modal data)."""
    texto = texto or None
    d.texto_demanda = de.limpiar_texto(texto) or ""  # "" = PDF read, no text in it
    d.materia = d.materia or de.extraer_materia(texto)
    d.documento_codigo = d.documento_codigo or de.extraer_documento_codigo(texto)
    if not d.petitorio:
        d.petitorio = de.separar_petitorio(texto)
    if d.monto is None:
        d.monto = de.extraer_monto(texto)


def _texto_pdf(data: bytes | None) -> str | None:
    """Text of the PDF bytes; ``None`` when there was no PDF. Extraction errors read as empty."""
    if not data:
        return None
    try:
        return extraer_texto_pdf(data) or ""
    except Exception:
        logger.warning("Publico fecha: PDF text extraction failed")
        return ""


def _fallo_backfill(db: Session, resumen: dict, estado: dict, exc: BaseException, que: str) -> None:
    db.rollback()
    logger.warning("Publico fecha backfill: %s failed (%s)", que, _error_text(exc))
    resumen["fallos"] += 1
    estado["seguidos"] += 1


#: How long a search answer (its ~30 min detalle tokens) is reused inside one confirmation run.
VIGENCIA_BUSQUEDA = timedelta(minutes=20)


async def _filas_para(db, driver, ritmo: _Ritmo, cache: dict, valor: str, d: DemandaPublica, cola: list) -> list:
    """Search the causa's tribunal right before opening it, reusing a fresh answer of this run.

    The range ends at the causa's day and goes back to the oldest queued causa of that tribunal within
    ``VENTANA_BUSQUEDA``, so the next (older) causas of that tribunal are served by the same answer.
    """
    hit = cache.get(valor)
    fecha = d.fecha_ingreso
    if hit is not None and hit[1] <= fecha <= hit[2] and ritmo.reloj() - hit[0] <= VIGENCIA_BUSQUEDA:
        return hit[3]
    piso = fecha - VENTANA_BUSQUEDA
    desde = min((x.fecha_ingreso for x, v in cola if v == valor and piso <= x.fecha_ingreso <= fecha), default=fecha)
    ritmo.reservar(db)
    filas = await driver.buscar(CORTE_TODOS, valor, desde, fecha)
    cache[valor] = (ritmo.reloj(), desde, fecha, filas)
    return filas


def _marcar_no_devuelta(d: DemandaPublica) -> bool:
    """PJUD no longer returns the causa: never retried. True when it is a "no disponible" candidate.

    A confirmed causa queued again for its 7-day re-check keeps its earlier confirmation.
    """
    if d.estado_confirmacion == POR_CONFIRMAR and d.litigantes:
        d.estado_confirmacion = CONFIRMADA
    if d.partes_rut is None:
        d.partes_rut = []
    if d.pdf_storage_key is None:
        d.pdf_storage_key = SIN_PDF
    d.pdf_solicitado_at = None  # S29.3: a request is cleared once its PDF is marked
    return d.estado_confirmacion == POR_CONFIRMAR


async def confirmar_pendientes(
    db: Session, driver, *, hoy: date | None = None, ahora: datetime | None = None, sleep=None, rng=None, reloj=None
) -> dict:
    """S28.2/S29 queue, inside the S22 hourly budget and the daily modal cap.

    In ``_pendientes_pjud`` order, each causa's tribunal is searched (the answer is reused within the
    run while fresh) and its modal opened. Requested PDFs go first (S29.3): right after the modal the
    PDF is read with the fresh token, uploaded and parsed (S27); the request is cleared once the PDF
    is stored or marked ``""`` (unreadable after its one retry). Then the confirmation (S29.1, modal
    only, never the PDF): a candidate becomes ``confirmada_sin_abogado`` or ``con_abogado``; one PJUD
    no longer returns is "no disponible" (marked, never retried). Confirmed causas lacking RUTs are
    completed by their modal. Resumable and idempotent. Monto of causas that already have text comes
    from that text, with no PJUD call. 3 consecutive failures stop the run.
    """
    hoy = hoy or _chile_today()
    ritmo = _Ritmo(hoy, sleep, rng, reloj or ((lambda: ahora) if ahora is not None else None))
    resumen = {"confirmadas": 0, "con_abogado": 0, "no_disponibles": 0, "completadas": 0, "fallos": 0, "pdfs": 0}
    estado = {"seguidos": 0}
    _completar_montos(db)
    cap = [presupuesto_restante(db, hoy)]
    cola = _pendientes_pjud(db, ritmo.reloj())
    cache: dict = {}
    for d, valor in cola:
        if cap[0] <= 0:
            resumen["tope"] = True
            return resumen
        pedido = _pedido(d)
        try:
            filas = await _filas_para(db, driver, ritmo, cache, valor, d, cola)
        except _SinPresupuestoHora:
            resumen["tope_hora"] = True
            return resumen
        except PJUDBlockedError:
            db.rollback()
            raise
        except Exception as exc:
            _fallo_backfill(db, resumen, estado, exc, "search")
            _aplazar_si_candidata(db, d, ritmo, pedido)
            if estado["seguidos"] >= FRENO_FALLOS_SEGUIDOS:
                return resumen
            continue
        clave = (d.rol, d.tribunal.strip().lower())
        fila = next((f for f in filas if (f.rol, f.tribunal.strip().lower()) == clave), None)
        if fila is None:
            if _marcar_no_devuelta(d):
                resumen["no_disponibles"] += 1
            db.commit()
            continue
        try:
            await _confirmar_una(db, driver, ritmo, hoy, cap, d, fila, resumen, estado, pedido=pedido)
        except _SinPresupuestoHora:
            db.rollback()
            resumen["tope_hora"] = True
            return resumen
        except PJUDBlockedError:
            db.rollback()
            raise
        except Exception as exc:
            _fallo_backfill(db, resumen, estado, exc, "row")
            _aplazar_si_candidata(db, d, ritmo, pedido)
        if estado["seguidos"] >= FRENO_FALLOS_SEGUIDOS:
            return resumen
    return resumen


def _aplazar_confirmacion(db: Session, d: DemandaPublica, ritmo: _Ritmo) -> None:
    """S32.4: back a failed candidate off with the S30.4 schedule; the queue goes on with the next one."""
    d.confirmacion_intentos = int(d.confirmacion_intentos or 0) + 1
    d.confirmacion_reintento_at = ritmo.reloj() + _espera_pdf(d.confirmacion_intentos)
    db.commit()


def _aplazar_si_candidata(db: Session, d: DemandaPublica, ritmo: _Ritmo, pedido: bool) -> None:
    """After a rolled-back failure: a ``por_confirmar`` candidate backs off (a requested PDF keeps S29.3)."""
    if not pedido and d.estado_confirmacion == POR_CONFIRMAR:
        _aplazar_confirmacion(db, d, ritmo)


#: Former name of the S24.4/S27.4 backfill, now the one confirmation queue.
completar_pendientes = confirmar_pendientes


def _resultado(resumen: dict, estado: dict, subido: bool) -> None:
    if subido:
        estado["seguidos"] = 0
    else:  # the storage failed, not PJUD: the row stays pending and the run brakes after 3
        resumen["fallos"] += 1
        estado["seguidos"] += 1


async def _confirmar_una(db, driver, ritmo: _Ritmo, hoy: date, cap: list[int], d: DemandaPublica, fila,
                         resumen: dict, estado: dict, *, pedido: bool = False) -> str:
    """Open one causa's modal (one hourly action, one daily-cap detail) and act on it; returns its html.

    ``pedido`` (S29.3): its PDF was requested, so it is read right after this modal.
    """
    html = await _abrir_modal(db, driver, ritmo, hoy, cap, fila)
    if d.estado_confirmacion == POR_CONFIRMAR:
        await _confirmar_candidata(db, driver, ritmo, d, fila, html, resumen, estado, pedido=pedido)
    else:
        await _completar_confirmada(db, driver, ritmo, d, html, resumen, estado, pedido=pedido)
    return html


async def _abrir_modal(db, driver, ritmo: _Ritmo, hoy: date, cap: list[int], fila) -> str:
    """One modal open: one hourly action, one daily-cap detail, the detail pause, then the modal."""
    ritmo.reservar(db)  # raises _SinPresupuestoHora before anything is spent
    cap[0] -= 1
    _registrar_detalle(db, hoy)
    await ritmo.pausar(settings.PUBLICO_PAUSA_DETALLE_S)
    return await driver.abrir_detalle(fila)


def _descartar_datos_personales(d: DemandaPublica) -> None:
    """Drop what a con_abogado causa must not keep; ``pdf_storage_key=""`` so it is never fetched again.

    The stored PDF object itself expires with the bucket's 90-day rule; ``/pdf`` refuses it anyway.
    """
    d.partes_rut = []
    d.texto_demanda = None
    d.monto = None
    d.pjud_doc_token = None
    d.pdf_storage_key = ""
    d.pdf_solicitado_at = None  # S29.3: a request for it is cleared too


def _descartar_sin_marcar(d: DemandaPublica) -> None:
    """S33.3: a con_abogado causa of a search keeps no RUTs, text nor monto (L27), but it is not marked:
    its PDF is still read (``pdf_storage_key`` stays NULL until stored)."""
    d.partes_rut = None
    d.texto_demanda = None
    d.monto = None
    d.pjud_doc_token = None


async def _confirmar_candidata(db, driver, ritmo: _Ritmo, d: DemandaPublica, fila, html: str,
                               resumen: dict, estado: dict, *, pedido: bool = False,
                               conservar_pdf: bool = False) -> None:
    """S28.2: ``con_abogado`` (kept as reviewed, never listed) or ``confirmada_sin_abogado``.

    S29.1: the PDF is never read here unless it was requested (S29.3, ``pedido``). ``conservar_pdf``
    (S33.3, the active search): a con_abogado causa is not marked, so its PDF is still read.
    """
    litigantes = pf.parse_litigantes(html)
    d.litigantes = _litigantes_json(litigantes)
    d.confirmacion_intentos, d.confirmacion_reintento_at = 0, None  # S32.4: confirmed either way
    if not pf.sin_abogado_demandado(litigantes):
        d.estado_confirmacion = CON_ABOGADO
        if conservar_pdf:
            _descartar_sin_marcar(d)
        else:
            _descartar_datos_personales(d)  # L27: a con_abogado causa keeps no RUTs, text nor PDF
        _upsert_revision(db, fila, tiene_abogado=True, demanda_id=d.id)
        _recontar_busquedas(db, d.id)
        db.commit()
        resumen["con_abogado"] += 1
        estado["seguidos"] = 0
        return
    modal = pf.parse_modal(html)
    valor = pf.extraer_valor_demanda(html)
    d.estado_confirmacion = CONFIRMADA
    d.procedimiento = d.procedimiento or modal.procedimiento
    d.materia = d.materia or modal.materia
    d.caratulado = modal.caratulado or d.caratulado
    d.partes_rut = _partes_rut_json(litigantes)
    d.pjud_doc_token = valor or d.pjud_doc_token
    _upsert_revision(db, fila, tiene_abogado=False, demanda_id=d.id)
    db.commit()  # confirmed before its PDF is read: a PDF problem never loses it
    resumen["confirmadas"] += 1
    if pedido:
        await _pdf_pedido(db, driver, ritmo, d, valor, resumen, estado)
    else:
        estado["seguidos"] = 0


async def _completar_confirmada(db, driver, ritmo: _Ritmo, d: DemandaPublica, html: str,
                                resumen: dict, estado: dict, *, pedido: bool = False) -> None:
    """S24.4: RUTs from the modal (S29.1: modal only); a requested PDF at once with the fresh token.
    A con_abogado causa never gets RUTs (L27), only its PDF (S33.3)."""
    if d.partes_rut is None and d.estado_confirmacion != CON_ABOGADO:
        d.partes_rut = _partes_rut_json(pf.parse_litigantes(html))
    nuevo = pf.extraer_valor_demanda(html)
    d.pjud_doc_token = nuevo or d.pjud_doc_token
    db.commit()
    resumen["completadas"] += 1
    if pedido:
        await _pdf_pedido(db, driver, ritmo, d, nuevo, resumen, estado)
    else:
        estado["seguidos"] = 0


#: S29.3: reads of a requested PDF that may come back unreadable before it is marked ``""`` (one retry).
INTENTOS_PDF = 2


def _registrar_pdf_ilegible(db: Session, hoy: date, demanda_id: int) -> int:
    """Count one unreadable read of a requested PDF; returns its total over every run (committed)."""
    run = db.query(BusquedaFechaRun).filter_by(fecha=hoy, corte=CORTE_TODOS).one_or_none()
    if run is None:
        run = BusquedaFechaRun(
            fecha=hoy, corte=CORTE_TODOS, status="done", contadores={}, started_at=datetime.utcnow()
        )
        db.add(run)
    ledger = dict((run.contadores or {}).get(_LEDGER_PDF) or {})
    key = str(demanda_id)
    ledger[key] = int(ledger.get(key, 0)) + 1
    run.contadores = {**(run.contadores or {}), _LEDGER_PDF: ledger}
    db.flush()
    total = 0
    for (cont,) in db.query(BusquedaFechaRun.contadores).all():
        total += int(((cont or {}).get(_LEDGER_PDF) or {}).get(key, 0))
    db.commit()
    return total


async def _pdf_pedido(db, driver, ritmo: _Ritmo, d: DemandaPublica, valor: str | None,
                      resumen: dict, estado: dict) -> None:
    """S29.3: read the requested PDF with this modal's fresh token, store it and parse it (S27 code).

    Stored → the request is cleared. Unreadable → kept for its one retry, then marked ``""`` and
    cleared. An upload failure keeps the request and counts as a failure (the run brakes after 3).
    """
    data = await _leer_pdf(db, driver, ritmo, valor) if valor else None
    if data is None:
        if _registrar_pdf_ilegible(db, ritmo.hoy, d.id) >= INTENTOS_PDF:
            d.pdf_storage_key = SIN_PDF
            d.pdf_solicitado_at = None
        db.commit()
        estado["seguidos"] = 0  # PJUD answered the modal: an unreadable PDF is not a run failure
        return
    subido = _guardar_pdf(d, data)
    if subido:
        d.pdf_solicitado_at = None
        resumen["pdfs"] += 1
    db.commit()
    _resultado(resumen, estado, subido)


# --- S30 automatic PDF queue: lowest priority, after the confirmation and the requests ------------
#: S30.4: wait before a failed automatic PDF is retried: 1 h, doubled per consecutive failure, 7 days max.
PDF_AUTO_ESPERA = timedelta(hours=1)
PDF_AUTO_ESPERA_MAX = timedelta(days=7)


def _espera_pdf(intentos: int) -> timedelta:
    """Backoff after ``intentos`` consecutive failures (1 → 1 h, 2 → 2 h, 3 → 4 h, …, capped)."""
    n = max(1, int(intentos))
    if n > 16:  # 2**15 h is already far past the cap; avoids a huge timedelta
        return PDF_AUTO_ESPERA_MAX
    return min(PDF_AUTO_ESPERA * 2 ** (n - 1), PDF_AUTO_ESPERA_MAX)


def _confirmacion_pendiente(db: Session, ahora: datetime | None = None) -> bool:
    """S30.3: a ``por_confirmar`` candidate or a manual PDF request (S29) is still queued."""
    return any(d.estado_confirmacion == POR_CONFIRMAR or _pedido(d) for d, _ in _cola(db, ahora))


def _automaticas(db: Session, ahora: datetime) -> list[tuple[DemandaPublica, str]]:
    """S30.1: confirmed causas without a stored PDF, not requested, not marked, outside their backoff,
    with a day and a searchable tribunal. Unordered."""
    valores = _valor_tribunal(db)
    filas = (
        db.query(DemandaPublica)
        .filter(
            DemandaPublica.estado_confirmacion == CONFIRMADA,
            DemandaPublica.pdf_storage_key.is_(None),
            DemandaPublica.pdf_solicitado_at.is_(None),
            DemandaPublica.fecha_ingreso.isnot(None),
            or_(DemandaPublica.pdf_reintento_at.is_(None), DemandaPublica.pdf_reintento_at <= ahora),
            rol_c_sql(),  # S33.1
        )
        .all()
    )
    out = []
    for d in filas:
        clave = d.tribunal.strip().lower()
        if not _marcada(d) and clave in valores:
            out.append((d, valores[clave]))
    return out


def _automaticas_en_orden(db: Session, ahora: datetime) -> list[tuple[DemandaPublica, str]]:
    """S30.3: priority tribunals/demandantes first (S28.3), then the newest fecha de ingreso."""
    cola = _automaticas(db, ahora)
    prio = _prioritarias(db) if cola else set()
    cola.sort(key=lambda x: (x[0].id not in prio, -x[0].fecha_ingreso.toordinal(), x[1], x[0].id))
    return cola


def pdf_automatico_activo(db: Session) -> bool:
    """S32.6: the automatic PDF step is on unless the setting ``demandas_publicas_pdf_automatico`` is 0."""
    from app.services import app_settings

    clave, defecto = app_settings.KEY_DEMANDAS_PDF_AUTOMATICO, app_settings.DEFAULT_DEMANDAS_PDF_AUTOMATICO
    return app_settings.get_int(db, clave, defecto) != 0


def hay_pdf_automatico(db: Session, ahora: datetime | None = None) -> bool:
    """S30.3: the automatic queue has work and nothing is left to confirm or request (S32.6: and it is on)."""
    if not pdf_automatico_activo(db):
        return False
    ahora = ahora or datetime.utcnow()
    return bool(_automaticas(db, ahora)) and not _confirmacion_pendiente(db, ahora)


def pdf_automatico_con_presupuesto(db: Session, hoy: date, ahora: datetime | None = None) -> bool:
    """True when the automatic queue may run and both the daily and the hourly budgets have room."""
    return _hay_presupuesto(db, hoy, ahora) and hay_pdf_automatico(db, ahora)


def _aplazar_pdf(db: Session, d: DemandaPublica, ritmo: _Ritmo, resumen: dict) -> None:
    """S30.4: back the causa off (``_espera_pdf``); the queue goes on with the next one."""
    d.pdf_intentos = int(d.pdf_intentos or 0) + 1
    d.pdf_reintento_at = ritmo.reloj() + _espera_pdf(d.pdf_intentos)
    db.commit()
    resumen["fallos"] += 1


def _fallo_pdf_auto(db: Session, d: DemandaPublica, ritmo: _Ritmo, resumen: dict, estado: dict,
                    exc: BaseException, que: str) -> None:
    db.rollback()
    logger.warning("Publico fecha PDF automático: %s failed (demanda %s, %s)", que, d.id, _error_text(exc))
    estado["seguidos"] += 1
    _aplazar_pdf(db, d, ritmo, resumen)


async def _pdf_automatico(db, driver, ritmo: _Ritmo, hoy: date, cap: list[int], d: DemandaPublica, fila,
                          resumen: dict, estado: dict) -> None:
    """S30.2: a fresh modal (RUTs when missing, token: S24.4 code), then the PDF read with that token,
    stored and parsed (S27 code). An unreadable PDF or a failed upload backs the causa off."""
    html = await _abrir_modal(db, driver, ritmo, hoy, cap, fila)
    await _completar_confirmada(db, driver, ritmo, d, html, resumen, estado)
    await _pdf_con_modal(db, driver, ritmo, d, html, resumen, estado)


async def _pdf_con_modal(db, driver, ritmo: _Ritmo, d: DemandaPublica, html: str, resumen: dict,
                         estado: dict) -> None:
    """S30.2: the PDF read with the token of the modal just opened, stored and parsed (S27 code). An
    unreadable PDF or a failed upload backs the causa off (S30.4).

    S33.3: a modal without a "Texto Demanda" document is marked ``""`` (never retried, no PJUD action,
    not a failure). A con_abogado causa's PDF is stored but never parsed (L27: no text kept).
    """
    valor = pf.extraer_valor_demanda(html)
    if not valor:
        d.pdf_storage_key = SIN_PDF
        d.pdf_intentos, d.pdf_reintento_at = 0, None
        db.commit()
        resumen["sin_texto_demanda"] = resumen.get("sin_texto_demanda", 0) + 1
        estado["seguidos"] = 0
        return
    data = await _leer_pdf(db, driver, ritmo, valor)
    if data is None:  # PJUD answered the modal: an unreadable PDF is not a run failure
        _aplazar_pdf(db, d, ritmo, resumen)
        return
    guardado = _subir_pdf(d, data) if d.estado_confirmacion == CON_ABOGADO else _guardar_pdf(d, data)
    if guardado:
        d.pdf_intentos, d.pdf_reintento_at = 0, None
        db.commit()
        resumen["pdfs"] += 1
        return
    db.commit()  # the text is parsed even when the upload failed
    estado["seguidos"] += 1  # the storage failed, not PJUD: the run brakes after 3
    _aplazar_pdf(db, d, ritmo, resumen)


async def descargar_pdfs_automaticos(
    db: Session, driver, *, hoy: date | None = None, ahora: datetime | None = None, sleep=None, rng=None, reloj=None
) -> dict:
    """S30 automatic PDF queue, the lowest-priority PJUD work of the station.

    Does nothing (``espera``) while a ``por_confirmar`` candidate or a manual request is queued: those
    belong to ``confirmar_pendientes`` (S30.3). Otherwise, in ``_automaticas_en_orden`` order, each
    causa's tribunal is searched (the answer reused while fresh, S28), its modal opened and its PDF
    read with the fresh token, stored and parsed: the same steps as a requested PDF (S29.3). Inside the
    hourly budget and the daily modal cap; a PJUD block propagates. A causa that fails (search, modal,
    unreadable PDF, upload, or PJUD no longer returning it) backs off and the next one proceeds
    (S30.4); 3 consecutive PJUD or storage failures stop the run.
    """
    hoy = hoy or _chile_today()
    ritmo = _Ritmo(hoy, sleep, rng, reloj or ((lambda: ahora) if ahora is not None else None))
    resumen = {"pdfs": 0, "fallos": 0, "completadas": 0}
    if not pdf_automatico_activo(db):  # S32.6: switched off, the step is skipped entirely
        resumen["apagado"] = True
        return resumen
    if _confirmacion_pendiente(db, ritmo.reloj()):
        resumen["espera"] = True
        return resumen
    estado = {"seguidos": 0}
    cap = [presupuesto_restante(db, hoy)]
    cola = _automaticas_en_orden(db, ritmo.reloj())
    cache: dict = {}
    for d, valor in cola:
        if cap[0] <= 0:
            resumen["tope"] = True
            return resumen
        try:
            filas = await _filas_para(db, driver, ritmo, cache, valor, d, cola)
        except _SinPresupuestoHora:
            resumen["tope_hora"] = True
            return resumen
        except PJUDBlockedError:
            db.rollback()
            raise
        except Exception as exc:
            _fallo_pdf_auto(db, d, ritmo, resumen, estado, exc, "search")
            if estado["seguidos"] >= FRENO_FALLOS_SEGUIDOS:
                return resumen
            continue
        clave = (d.rol, d.tribunal.strip().lower())
        fila = next((f for f in filas if (f.rol, f.tribunal.strip().lower()) == clave), None)
        if fila is None:  # not marked "" (a bulk queue must not lose a causa to one odd answer)
            _aplazar_pdf(db, d, ritmo, resumen)
            continue
        try:
            await _pdf_automatico(db, driver, ritmo, hoy, cap, d, fila, resumen, estado)
        except _SinPresupuestoHora:
            db.rollback()
            resumen["tope_hora"] = True
            return resumen
        except PJUDBlockedError:
            db.rollback()
            raise
        except Exception as exc:
            _fallo_pdf_auto(db, d, ritmo, resumen, estado, exc, "row")
        if estado["seguidos"] >= FRENO_FALLOS_SEGUIDOS:
            return resumen
    return resumen


# --- S32 one search at a time, complete ------------------------------------------------------------
def sin_marca_sql():
    """SQL twin of ``not _marcada(d)``, NULL-safe: ``pdf_storage_key`` is not "" and ``partes_rut`` is
    not ``[]``. The has-work filter, the queue and the page's ``pendientes`` all use it, so a row the
    queue skips is never counted as work (B1, PR #524)."""
    return and_(
        or_(DemandaPublica.pdf_storage_key.is_(None), DemandaPublica.pdf_storage_key != SIN_PDF),
        func.coalesce(cast(DemandaPublica.partes_rut, Text), "") != "[]",
    )


def _filtro_trabajo(ahora: datetime, con_pdf: bool):
    """S32.3 work of a search: a C causa (S33.1) still to confirm (not "no disponible", outside its S32.4
    backoff) or, while the automatic PDF step is on (S32.6), a reviewed causa without a stored PDF, with
    or without a lawyer (S33.3), outside its S30.4 backoff. Never a marked row (``sin_marca_sql``). A
    requested PDF is S29 work, not the search's."""
    candidata = and_(
        DemandaPublica.estado_confirmacion == POR_CONFIRMAR,
        or_(DemandaPublica.confirmacion_reintento_at.is_(None), DemandaPublica.confirmacion_reintento_at <= ahora),
    )
    sin_pdf = and_(
        DemandaPublica.estado_confirmacion.in_((CONFIRMADA, CON_ABOGADO)),
        DemandaPublica.pdf_storage_key.is_(None),
        or_(DemandaPublica.pdf_reintento_at.is_(None), DemandaPublica.pdf_reintento_at <= ahora),
    )
    return and_(
        rol_c_sql(),
        DemandaPublica.fecha_ingreso.isnot(None),
        DemandaPublica.pdf_solicitado_at.is_(None),
        sin_marca_sql(),
        or_(candidata, sin_pdf) if con_pdf else candidata,
    )


def _busquedas_con_trabajo(db: Session, ahora: datetime, con_pdf: bool) -> set[int]:
    """Ids of the searches that still have work for a catalogue tribunal (light query: ids + names)."""
    valores = _valor_tribunal(db)
    filas = (
        db.query(BusquedaPublicaDemanda.busqueda_id, DemandaPublica.tribunal)
        .join(DemandaPublica, DemandaPublica.id == BusquedaPublicaDemanda.demanda_id)
        .filter(_filtro_trabajo(ahora, con_pdf))
        .distinct()
        .all()
    )
    return {bid for bid, trib in filas if (trib or "").strip().lower() in valores}


def busqueda_activa(db: Session, ahora: datetime | None = None, *, excluir: set[int] | None = None,
                    ) -> BusquedaPublica | None:
    """S32.3: the search chosen through the link while it has work; else the oldest one with work.

    ``excluir``: searches already dropped by the current run (the next one is chosen instead).
    """
    ahora = ahora or datetime.utcnow()
    ids = _busquedas_con_trabajo(db, ahora, pdf_automatico_activo(db)) - (excluir or set())
    if not ids:
        return None
    query = db.query(BusquedaPublica).filter(BusquedaPublica.id.in_(ids))
    elegida = (
        query.filter(BusquedaPublica.activa_elegida_at.isnot(None))
        .order_by(BusquedaPublica.activa_elegida_at.desc(), BusquedaPublica.id.desc())
        .first()
    )
    return elegida or query.order_by(BusquedaPublica.creada_at, BusquedaPublica.id).first()


def busqueda_activa_con_presupuesto(db: Session, hoy: date, ahora: datetime | None = None) -> bool:
    """True when a search has work and both the daily and the hourly budgets have room."""
    return _hay_presupuesto(db, hoy, ahora) and busqueda_activa(db, ahora) is not None


def _cola_de_busqueda(db: Session, busqueda_id: int, ahora: datetime, con_pdf: bool) -> list[tuple[DemandaPublica, str]]:
    """S33.3: the active search's work in order, candidates and causas lacking their PDF together (one
    pass each; S32.2's two phases are gone).

    S35.1: S28.3 priority matches first, then tribunal (its catalogue value), then the newest fecha de
    ingreso. A tribunal's causas are consecutive, so they reuse its fresh search answer (``_filas_para``,
    ``VIGENCIA_BUSQUEDA``): one search, then one modal + one PDF per causa."""
    valores = _valor_tribunal(db)
    filas = (
        db.query(DemandaPublica)
        .join(BusquedaPublicaDemanda, BusquedaPublicaDemanda.demanda_id == DemandaPublica.id)
        .filter(BusquedaPublicaDemanda.busqueda_id == busqueda_id, _filtro_trabajo(ahora, con_pdf))
        .all()
    )
    cola = [(d, valores[d.tribunal.strip().lower()]) for d in filas
            if not _marcada(d) and d.tribunal.strip().lower() in valores]
    prio = _prioritarias(db) if cola else set()
    cola.sort(key=lambda x: (x[0].id not in prio, x[1], -x[0].fecha_ingreso.toordinal(), x[0].id))
    return cola


def _fallo_causa(db: Session, d: DemandaPublica, ritmo: _Ritmo, resumen: dict, estado: dict,
                 exc: BaseException, que: str, paso: str) -> None:
    """A rolled-back failure: a requested PDF keeps S29.3 (retried next run), a candidate backs off
    (S32.4), a confirmed causa's PDF backs off (S30.4). Never blocks the next causa."""
    if paso == "pdf":
        _fallo_pdf_auto(db, d, ritmo, resumen, estado, exc, que)
        return
    _fallo_backfill(db, resumen, estado, exc, que)
    if paso == "confirmar":
        _aplazar_confirmacion(db, d, ritmo)


def _no_devuelta(db: Session, d: DemandaPublica, ritmo: _Ritmo, resumen: dict, paso: str) -> None:
    """PJUD's answer lacks the causa: a candidate or a request is marked (S28.2/S29.3); a confirmed
    causa waiting for its PDF backs off instead (S30.4)."""
    if paso == "pdf":
        _aplazar_pdf(db, d, ritmo, resumen)
        return
    if _marcar_no_devuelta(d):
        resumen["no_disponibles"] += 1
    db.commit()


def _paso(d: DemandaPublica) -> str:
    if _pedido(d):
        return "pedido"
    return "confirmar" if d.estado_confirmacion == POR_CONFIRMAR else "pdf"


async def _una_pasada(db, driver, ritmo: _Ritmo, hoy: date, cap: list[int], d: DemandaPublica, fila,
                      resumen: dict, estado: dict, *, con_pdf: bool) -> None:
    """S33.3: one modal (the abogado result is stored) and, while the S32.6 switch is on, the "Texto
    Demanda" PDF read right away with that modal's token, with or without a lawyer."""
    html = await _abrir_modal(db, driver, ritmo, hoy, cap, fila)
    await _confirmar_candidata(db, driver, ritmo, d, fila, html, resumen, estado, conservar_pdf=True)
    if con_pdf:
        await _pdf_con_modal(db, driver, ritmo, d, html, resumen, estado)


async def _recorrer(db, driver, ritmo: _Ritmo, hoy: date, cap: list[int], cache: dict, cola: list,
                    resumen: dict, estado: dict, *, con_pdf: bool = False, pos: list[int] | None = None,
                    parar=None) -> bool:
    """Work ``cola`` in order; True when the run must stop (daily cap, hourly budget, 3 failures in a row).

    Each causa's tribunal is searched (the answer reused while fresh, S28) and its modal opened: a
    requested PDF is read right after it (S29.3); a candidate is confirmed and, with ``con_pdf``, its PDF
    read in the same pass (S33.3); a reviewed causa without a PDF gets its PDF (+ extractor when sin
    abogado, S30.2). A PJUD block propagates.

    S34: ``pos`` (``[index]``) keeps the place in ``cola``; ``parar()``, checked after each causa, pauses
    the walk there (False with ``pos[0] < len(cola)``) so the next listing pause resumes it.
    """
    pos = pos if pos is not None else [0]
    while pos[0] < len(cola):
        d, valor = cola[pos[0]]
        if cap[0] <= 0:
            resumen["tope"] = True
            return True
        pos[0] += 1
        paso = _paso(d)
        try:
            filas = await _filas_para(db, driver, ritmo, cache, valor, d, cola)
            clave = (d.rol, d.tribunal.strip().lower())
            fila = next((f for f in filas if (f.rol, f.tribunal.strip().lower()) == clave), None)
            if fila is None:
                _no_devuelta(db, d, ritmo, resumen, paso)
            elif paso == "pdf":
                await _pdf_automatico(db, driver, ritmo, hoy, cap, d, fila, resumen, estado)
            elif paso == "confirmar":
                await _una_pasada(db, driver, ritmo, hoy, cap, d, fila, resumen, estado, con_pdf=con_pdf)
            else:
                await _confirmar_una(db, driver, ritmo, hoy, cap, d, fila, resumen, estado, pedido=True)
        except _SinPresupuestoHora:
            db.rollback()
            resumen["tope_hora"] = True
            return True
        except PJUDBlockedError:
            db.rollback()
            raise
        except Exception as exc:
            _fallo_causa(db, d, ritmo, resumen, estado, exc, "causa", paso)
        if estado["seguidos"] >= FRENO_FALLOS_SEGUIDOS:
            return True
        if parar is not None and parar():
            return False
    return False


async def trabajar_busqueda_activa(
    db: Session, driver, *, trabajo: TrabajoActivo | None = None, hoy: date | None = None,
    ahora: datetime | None = None, sleep=None, rng=None, reloj=None
) -> dict:
    """S32/S33: one search at a time, complete, inside the S22 hourly budget and the daily modal cap.

    First the manual PDF requests of any search (S29.3, oldest first). Then the active search
    (``busqueda_activa``): each of its C causas is opened once, the abogado result stored and, while the
    S32.6 switch is on, its "Texto Demanda" PDF read right away with that modal's token (S33.3), with or
    without a lawyer. When it has no work left, the next active search starts in the same run. A failure
    backs the causa off and the next one proceeds (S30.4/S32.4); 3 failures in a row stop the run. A search
    is worked at most once per run (a causa opened at most once). ``busquedas`` lists the searches worked.

    S34: ``trabajo`` continues the run's ``TrabajoActivo`` (already worked in the listing's pauses).
    """
    trabajo = trabajo or TrabajoActivo(db, driver, hoy=hoy, ahora=ahora, sleep=sleep, rng=rng, reloj=reloj)
    await trabajo.avanzar()
    return trabajo.resumen


class TrabajoActivo:
    """S32/S33 work of the active search, resumable (S34.1): one state for the whole station run.

    The run spends the listing's pauses between tribunals on it (``entre_tribunales``) and goes on with it
    once the listing is over (``trabajar_busqueda_activa``). The state is the hourly ledger and the daily
    cap, the tribunal answers reused while fresh, the searches already worked (a causa is opened at most
    once per run) and the place in the current queue.
    """

    def __init__(self, db: Session, driver, *, hoy: date | None = None, ahora: datetime | None = None,
                 sleep=None, rng=None, reloj=None):
        self.db, self.driver = db, driver
        self.hoy = hoy or _chile_today()
        self.ritmo = _Ritmo(self.hoy, sleep, rng, reloj or ((lambda: ahora) if ahora is not None else None))
        self.resumen: dict = {"confirmadas": 0, "con_abogado": 0, "no_disponibles": 0, "completadas": 0,
                              "fallos": 0, "pdfs": 0, "sin_texto_demanda": 0, "busquedas": []}
        self.estado = {"seguidos": 0}
        self.cap = [presupuesto_restante(db, self.hoy)]
        self.cache: dict = {}
        self.fuera: set[int] = set()  # searches already worked by this run; the next one is worked instead
        self.pedidos_servidos = False
        self.con_pdf: bool | None = None
        self.cola: list | None = None
        self.cola_con_pdf = False
        self.pos = [0]
        self.usado = False  # some queue was worked in this run
        self.parado = False  # daily cap, hourly budget or 3 failures in a row: nothing more in this run

    def _siguiente_cola(self) -> list | None:
        """The manual PDF requests of any search first (once per run), then the active search's queue."""
        reloj = self.ritmo.reloj
        if not self.pedidos_servidos:
            self.pedidos_servidos = True
            pedidos = [x for x in _pendientes_pjud(self.db, reloj()) if _pedido(x[0])]
            if pedidos:
                self.cola_con_pdf = False
                return pedidos
        if self.con_pdf is None:
            self.con_pdf = pdf_automatico_activo(self.db)
        while (b := busqueda_activa(self.db, reloj(), excluir=self.fuera)) is not None:
            self.fuera.add(b.id)
            cola = _cola_de_busqueda(self.db, b.id, reloj(), self.con_pdf)
            if cola:
                self.resumen["busquedas"].append(b.id)
                self.cola_con_pdf = self.con_pdf
                return cola
        return None

    async def avanzar(self, parar=None) -> None:
        """Work causas in order until ``parar()`` says so (checked before resuming and after each causa), no
        work is left, or the run must stop. Without ``parar`` it works until one of the latter two."""
        while not self.parado:
            if parar is not None and parar():
                return
            if self.cola is None:
                self.cola, self.pos = self._siguiente_cola(), [0]
                if self.cola is None:
                    return
                self.usado = True
            if await _recorrer(self.db, self.driver, self.ritmo, self.hoy, self.cap, self.cache, self.cola,
                               self.resumen, self.estado, con_pdf=self.cola_con_pdf, pos=self.pos, parar=parar):
                self.parado = True
                return
            if self.pos[0] < len(self.cola):
                return  # paused by ``parar``: resumed in the next listing pause
            self.cola = None

    async def entre_tribunales(self, base: int) -> None:
        """S34.1: the listing's pause between tribunals (``base`` s, +/-25 % jitter) is spent on the active
        search, causa by causa, while it lasts; what is left of it is slept, so the listing's next search
        never comes sooner than with the plain pause. Not while tracking is failing (S2)."""
        espera = base * self.ritmo.rng.uniform(1 - JITTER, 1 + JITTER) if int(base) > 0 else 0.0
        fin = self.ritmo.reloj() + timedelta(seconds=espera)
        if espera > 0 and not self.parado and not seguimiento_fallando(self.db):
            await self.avanzar(lambda: self.ritmo.reloj() >= fin)
        resto = min(espera, (fin - self.ritmo.reloj()).total_seconds())
        if resto > 0:
            await self.ritmo.sleep(resto)
