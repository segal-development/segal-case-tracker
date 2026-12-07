"""PJUD public "Búsqueda por Fecha" on request: keep C causas whose demandado has no lawyer.

The driver (``PublicoFechaDriver`` or a fake) does all the browsing; this module owns the
rules (S3 C-only, S4/L8 no defendant lawyer, S5 what is stored, S7 daily cap), the tribunal
catalogue and the processing of one ``BusquedaPublica`` (S8-S12). The demand PDF is read right
after its modal (its PJUD token expires in 1 h) and stored privately through the storage service
(S27). The daily modal cap is a ledger kept in a ``BusquedaFechaRun`` row per Chile day
(corte ``"0"``).
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import func, or_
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
from app.scrapper.pjud.exceptions import PJUDBlockedError
from app.services import demanda_estructura as de
from app.services import storage_service
from app.services.pdf_text import extraer_texto_pdf

logger = logging.getLogger(__name__)

_LEDGER = "detalles_por_dia"  # {iso day: modal opens made that Chile day}
_LEDGER_HORA = "acciones_por_hora"  # {"YYYY-MM-DDTHH" Chile hour: public PJUD actions made that hour} (S22.2)
JITTER = 0.25
CORTE_TODOS = "0"  # PJUD "Todos": the corte is always all of them (S10)
CATALOGO_MAX_EDAD = timedelta(days=7)
DIAS_CERRADO = 3  # a tribunal+day older than this (Chile days) and fully reviewed is served from the DB
MAX_INTENTOS_TRIBUNAL = 3  # attempts per failed tribunal before it is given up (S21.4)
FRENO_FALLOS_SEGUIDOS = 3  # consecutive failed tribunals that stop a run (S21.3)
PAUSA_FRENO = timedelta(minutes=30)
RECHEQUEO_SIN_ABOGADO = timedelta(days=7)  # a causa without lawyer is reopened only after this

_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}")  # JWT-like detalle token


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


def _hora_chile(t: datetime) -> datetime:
    """Naive UTC ``t`` → naive Chile wall-clock time."""
    from zoneinfo import ZoneInfo

    return t.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("America/Santiago")).replace(tzinfo=None)


def _clave_hora(t: datetime) -> str:
    return _hora_chile(t).strftime("%Y-%m-%dT%H")


def acciones_usadas_hora(db: Session, t: datetime) -> int:
    """Public PJUD actions already made in the Chile hour of ``t``, summed from the persisted runs."""
    key = _clave_hora(t)
    total = 0
    for (cont,) in db.query(BusquedaFechaRun.contadores).all():
        total += int(((cont or {}).get(_LEDGER_HORA) or {}).get(key, 0))
    return total


def _registrar_accion(db: Session, hoy: date, t: datetime) -> None:
    """Count one public PJUD action in the Chile hour of ``t`` (committed, so a crash keeps it)."""
    run = db.query(BusquedaFechaRun).filter_by(fecha=hoy, corte=CORTE_TODOS).one_or_none()
    if run is None:
        run = BusquedaFechaRun(
            fecha=hoy, corte=CORTE_TODOS, status="done", contadores={}, started_at=datetime.utcnow()
        )
        db.add(run)
    ledger = dict((run.contadores or {}).get(_LEDGER_HORA) or {})
    key = _clave_hora(t)
    ledger[key] = int(ledger.get(key, 0)) + 1
    run.contadores = {**(run.contadores or {}), _LEDGER_HORA: ledger}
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

    def reservar(self, db: Session, *, bloquear: bool = True) -> None:
        """Count one action; raise when the hour's budget is already spent (``bloquear``)."""
        t = self.reloj()
        tope = int(settings.PUBLICO_MAX_ACCIONES_HORA)
        if bloquear and tope > 0 and acciones_usadas_hora(db, t) >= tope:
            raise _SinPresupuestoHora
        _registrar_accion(db, self.hoy, t)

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
    """True when the last 3 sync runs of the last 6 hours all ended ``failed``.

    Only recent runs count, so stale failures (syncs that stopped running) never stall the
    search forever.
    """
    from app.models.sync_history import SyncHistory

    desde = datetime.utcnow() - timedelta(hours=6)
    ultimos = (
        db.query(SyncHistory.status)
        .filter(SyncHistory.started_at >= desde)
        .order_by(SyncHistory.started_at.desc(), SyncHistory.id.desc())
        .limit(SEGUIMIENTO_FALLOS_SEGUIDOS)
        .all()
    )
    return len(ultimos) == SEGUIMIENTO_FALLOS_SEGUIDOS and all(s == "failed" for (s,) in ultimos)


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


async def _procesar_filas(db, driver, b, filas, desde: date, hasta: date, courts: dict, hoy: date, cap: list[int], ritmo: _Ritmo) -> bool:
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
        ritmo.reservar(db)  # raises _SinPresupuestoHora before anything is spent
        cap[0] -= 1
        _registrar_detalle(db, hoy)
        await ritmo.pausar(settings.PUBLICO_PAUSA_DETALLE_S)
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
            # S27.1 (replaces estacion-resiliencia S3.2 here): the causa is saved from the modal,
            # then its PDF is read right away with this modal's token (it expires in 1 h).
            modal = pf.parse_modal(html)
            valor = pf.extraer_valor_demanda(html)
            d = DemandaPublica(
                procedimiento=modal.procedimiento,
                materia=modal.materia,
                documento_codigo=None,
                petitorio=None,
                rol=fila.rol,
                tribunal=fila.tribunal,
                court_id=courts.get(fila.tribunal.strip().lower()),
                corte=pf.CORTES.get(CORTE_TODOS, "Todas las cortes"),
                caratulado=modal.caratulado or fila.caratulado,
                fecha_ingreso=fila.fecha,
                texto_demanda=None,  # NULL = PDF not read yet
                litigantes=_litigantes_json(litigantes),
                partes_rut=_partes_rut_json(litigantes),
                pjud_doc_token=valor or None,
                monto=None,
                encontrada_at=datetime.utcnow(),
            )
            db.add(d)
            db.flush()
            _vincular(db, b, d.id)
            _upsert_revision(db, fila, tiene_abogado=False, demanda_id=d.id)
            b.guardadas += 1
            db.commit()  # the causa is saved before its PDF is read: a PDF problem never loses it
            await _pdf_en_busqueda(db, driver, ritmo, d, valor)
        except (_SinPresupuestoHora, PJUDBlockedError):
            raise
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


async def _buscar_tribunal(db, driver, b, trib: str, courts: dict, hoy: date, cap: list[int], ritmo: _Ritmo) -> bool:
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
        ritmo.reservar(db)
        filas = await driver.buscar(CORTE_TODOS, trib, desde, hasta)
        if not await _procesar_filas(db, driver, b, filas, desde, hasta, courts, hoy, cap, ritmo):
            completo = False
    if completo and faltan:
        _marcar_dias(db, trib, faltan)
    return completo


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


async def _busqueda_unica(db, driver, b, tribunales: list[str], courts: dict, hoy: date, cap: list[int], ritmo: _Ritmo) -> bool:
    """S3.3: corte "Todos" and no tribunal, one call per run of days not closed in the cache.

    Returns False when the daily cap left rows pending. Raises ``_UnicaRechazada`` when PJUD
    refused it (validation popup, error, no response) or the answer looks cut. Only when every
    row was processed are the days marked reviewed, for every catalogue tribunal.
    """
    nombres = dict(db.query(TribunalPublico.value, TribunalPublico.nombre).all())
    servidos = [set(_servir_desde_cache(db, b, t, nombres.get(t), hoy)) for t in tribunales]
    cerrados = set.intersection(*servidos) if servidos else set()
    faltan = [d for d in _dias(b.desde, b.hasta) if d not in cerrados]
    completo = True
    for desde, hasta in _tramos(faltan):
        ritmo.reservar(db)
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
        if not await _procesar_filas(db, driver, b, filas, desde, hasta, courts, hoy, cap, ritmo):
            completo = False
    if completo and faltan:
        for t in tribunales:
            _marcar_dias(db, t, faltan)
    return completo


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
) -> dict:
    """Run (or resume) one search with corte "0" over its tribunals, desde..hasta in one call each.

    ``tribunales_revisados`` counts only the tribunals that succeeded. Failed ones are recorded
    in ``tribunales_fallidos_detalle`` and retried in later runs (max 3 attempts each); because
    every tribunal is either reviewed or failed once processed, ``revisados + len(fallidos)`` is
    the position of the first never-attempted tribunal. After 3 consecutive failures the run
    stops and the search waits 30 minutes (``pausa_hasta``). Stops for today when the daily modal
    cap is exhausted. Ends ``lista`` only when every tribunal succeeded; ``incompleta`` when the
    rest exhausted their attempts. Slow pace (S22): jittered pauses between tribunals and
    before each detail, and an hourly budget of PJUD actions; when spent the search stays
    ``en_curso`` with ``pausa_hasta`` at the start of the next hour. The daily cap works the same
    way, pausing until the next 00:00 Chile time (S25).

    S3.3: a "todos" search first tries ONE search with corte "Todos" and no tribunal
    (``driver.buscar_todos``). If PJUD refuses it, the per-tribunal loop runs instead (and the
    refusal is remembered for this search); on success every catalogue tribunal is reviewed.
    ``resumen["busqueda_unica"]`` says whether the single search was used.
    """
    hoy = hoy or _chile_today()
    ahora_dado = ahora is not None
    ahora = ahora or datetime.utcnow()
    ritmo = _Ritmo(hoy, sleep, rng, reloj or ((lambda: ahora) if ahora_dado else None))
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
    cap = [presupuesto_restante(db, hoy)]
    posicion = b.tribunales_revisados + len(b.tribunales_fallidos_detalle or {})
    cola = tribunales[posicion:] + [v for v in _reintentables(b, tribunales) if v not in tribunales[posicion:]]
    if (
        list(b.tribunales or []) == [TODOS]
        and posicion == 0
        and hasattr(driver, "buscar_todos")
        and _unica_estado(db, b.id) is not False
    ):
        try:
            completo = await _busqueda_unica(db, driver, b, tribunales, courts, hoy, cap, ritmo)
        except _SinPresupuestoHora:
            db.rollback()
            b = db.get(BusquedaPublica, b.id)
            b.estado = "en_curso"
            b.pausa_hasta = ritmo.proxima_hora()
            db.commit()
            resumen["tope_hora"] = True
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
            if not completo:
                b.estado = "en_curso"
                b.pausa_hasta = ritmo.proxima_medianoche()  # S25
                db.commit()
                resumen["tope"] = True
                return resumen
            b.tribunales_fallidos_detalle = {}
            b.tribunales_fallidos = 0
            b.tribunales_revisados = len(tribunales)
            b.busquedas_ok += 1
            db.commit()
            cola = []
    seguidos = 0
    for i, trib in enumerate(cola):
        try:
            if i > 0:
                await ritmo.pausar(settings.PUBLICO_PAUSA_TRIBUNAL_S)
            completo = await _buscar_tribunal(db, driver, b, trib, courts, hoy, cap, ritmo)
        except _SinPresupuestoHora:
            db.rollback()
            b = db.get(BusquedaPublica, b.id)
            b.estado = "en_curso"
            b.pausa_hasta = ritmo.proxima_hora()
            db.commit()
            resumen["tope_hora"] = True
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
        if not completo:
            b.estado = "en_curso"
            b.pausa_hasta = ritmo.proxima_medianoche()  # S25: daily cap = pause until next Chile midnight
            db.commit()
            resumen["tope"] = True
            return resumen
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


async def _pdf_en_busqueda(db: Session, driver, ritmo: _Ritmo, d: DemandaPublica, valor: str | None) -> None:
    """S27.1: PDF of a causa just saved by a search. Unreadable → saved without PDF (backfill retries once)."""
    if not valor:
        return
    data = await _leer_pdf(db, driver, ritmo, valor)
    if data is None:
        return
    _guardar_pdf(d, data)
    db.commit()


# --- S24.4 + S27.4 backfill of saved causas ------------------------------------------------------
#: ``pdf_storage_key`` of a causa that is done without a PDF: PJUD no longer returns it, or its PDF
#: stayed unreadable after its one retry. Never retried.
SIN_PDF = ""


def _valor_tribunal(db: Session) -> dict[str, str]:
    """Lower-cased tribunal name -> PJUD value, from the catalogue."""
    return {n.strip().lower(): v for v, n in db.query(TribunalPublico.value, TribunalPublico.nombre).all()}


def _pendiente(d: DemandaPublica) -> bool:
    """Lacks RUTs or a stored PDF and is not marked done.

    Done markers: ``pdf_storage_key`` "" (S27.4) and ``partes_rut`` [] (S24.4: PJUD no longer
    returned it; saved causas always have at least one DDO., so [] never means "no parties").
    """
    if d.pdf_storage_key == SIN_PDF or d.partes_rut == []:
        return False
    return d.partes_rut is None or d.pdf_storage_key is None


def _pendientes_pjud(db: Session) -> list[tuple[DemandaPublica, str]]:
    """Pending causas (``_pendiente``) with a day and a searchable tribunal, oldest first."""
    valores = _valor_tribunal(db)
    filas = (
        db.query(DemandaPublica)
        .filter(
            or_(DemandaPublica.partes_rut.is_(None), DemandaPublica.pdf_storage_key.is_(None)),
            DemandaPublica.fecha_ingreso.isnot(None),
        )
        .order_by(DemandaPublica.id)
        .all()
    )
    return [
        (d, valores[d.tribunal.strip().lower()])
        for d in filas
        if _pendiente(d) and d.tribunal.strip().lower() in valores
    ]


def hay_pendientes_backfill(db: Session) -> bool:
    return bool(_pendientes_pjud(db))


def backfill_con_presupuesto(db: Session, hoy: date, ahora: datetime | None = None) -> bool:
    """True when saved causas wait for RUT/PDF and both the daily and the hourly budgets have room."""
    tope = int(settings.PUBLICO_MAX_ACCIONES_HORA)
    if presupuesto_restante(db, hoy) <= 0:
        return False
    if tope > 0 and acciones_usadas_hora(db, ahora or datetime.utcnow()) >= tope:
        return False
    return hay_pendientes_backfill(db)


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


#: How long a search answer (its ~30 min detalle tokens) is reused inside one backfill run.
VIGENCIA_BUSQUEDA = timedelta(minutes=20)


async def _filas_vigentes(db, driver, ritmo: _Ritmo, cache: dict, valor: str, fecha: date) -> list:
    """Search tribunal+day, reusing an answer of this same run while its detalle tokens are fresh."""
    hit = cache.get((valor, fecha))
    if hit is not None and ritmo.reloj() - hit[0] <= VIGENCIA_BUSQUEDA:
        return hit[1]
    ritmo.reservar(db)
    filas = await driver.buscar(CORTE_TODOS, valor, fecha, fecha)
    cache[(valor, fecha)] = (ritmo.reloj(), filas)
    return filas


def _marcar_no_devuelta(d: DemandaPublica) -> None:
    """PJUD no longer returns the causa: nothing more to read, never retried."""
    if d.partes_rut is None:
        d.partes_rut = []
    if d.pdf_storage_key is None:
        d.pdf_storage_key = SIN_PDF


async def completar_pendientes(
    db: Session, driver, *, hoy: date | None = None, ahora: datetime | None = None, sleep=None, rng=None, reloj=None
) -> dict:
    """S24.4 + S27.4 backfill of saved causas, inside the S22 hourly budget and the daily modal cap.

    For each causa lacking RUTs or a stored PDF (``_pendiente``): search its tribunal+day (the
    answer is reused within the run), re-open the modal, fill the RUTs, and read the PDF right
    away with the fresh token, then upload and parse it. A causa the search no longer returns, or
    whose PDF stays unreadable, is marked (``pdf_storage_key`` "") and never retried. An upload
    failure keeps the row pending and counts as a failure. Resumable and idempotent. Monto of
    causas that already have text comes from that text, with no PJUD call.
    """
    hoy = hoy or _chile_today()
    ritmo = _Ritmo(hoy, sleep, rng, reloj or ((lambda: ahora) if ahora is not None else None))
    resumen = {"completadas": 0, "fallos": 0, "pdfs": 0}
    estado = {"seguidos": 0}
    _completar_montos(db)
    cap = [presupuesto_restante(db, hoy)]
    grupos: dict[tuple[str, date], list[DemandaPublica]] = {}
    for d, valor in _pendientes_pjud(db):
        grupos.setdefault((valor, d.fecha_ingreso), []).append(d)
    cache: dict = {}
    for (valor, fecha), demandas in grupos.items():
        if cap[0] <= 0:
            resumen["tope"] = True
            return resumen
        try:
            filas = await _filas_vigentes(db, driver, ritmo, cache, valor, fecha)
        except _SinPresupuestoHora:
            resumen["tope_hora"] = True
            return resumen
        except PJUDBlockedError:
            db.rollback()
            raise
        except Exception as exc:
            _fallo_backfill(db, resumen, estado, exc, "search")
            if estado["seguidos"] >= FRENO_FALLOS_SEGUIDOS:
                return resumen
            continue
        por_rol = {(f.rol, f.tribunal.strip().lower()): f for f in filas}
        for d in demandas:
            fila = por_rol.get((d.rol, d.tribunal.strip().lower()))
            if fila is None:
                _marcar_no_devuelta(d)
                db.commit()
                continue
            if cap[0] <= 0:
                resumen["tope"] = True
                return resumen
            try:
                await _completar_una(db, driver, ritmo, hoy, cap, d, fila, resumen, estado)
            except _SinPresupuestoHora:
                db.rollback()
                resumen["tope_hora"] = True
                return resumen
            except PJUDBlockedError:
                db.rollback()
                raise
            except Exception as exc:
                _fallo_backfill(db, resumen, estado, exc, "row")
            if estado["seguidos"] >= FRENO_FALLOS_SEGUIDOS:
                return resumen
    return resumen


async def _completar_una(db, driver, ritmo: _Ritmo, hoy: date, cap: list[int], d: DemandaPublica, fila,
                         resumen: dict, estado: dict) -> None:
    """Re-open one causa: RUTs from the modal, then its PDF at once with the fresh token."""
    ritmo.reservar(db)  # raises _SinPresupuestoHora before anything is spent
    cap[0] -= 1
    _registrar_detalle(db, hoy)
    await ritmo.pausar(settings.PUBLICO_PAUSA_DETALLE_S)
    html = await driver.abrir_detalle(fila)
    if d.partes_rut is None:
        d.partes_rut = _partes_rut_json(pf.parse_litigantes(html))
    nuevo = pf.extraer_valor_demanda(html)
    d.pjud_doc_token = nuevo or d.pjud_doc_token
    subido = True
    if d.pdf_storage_key is None:
        data = await _leer_pdf(db, driver, ritmo, nuevo) if nuevo else None
        if data is None:
            d.pdf_storage_key = SIN_PDF  # unreadable after its one retry: never again
        else:
            subido = _guardar_pdf(d, data)
            resumen["pdfs"] += 1 if subido else 0
    db.commit()
    resumen["completadas"] += 1
    if subido:
        estado["seguidos"] = 0
    else:  # the storage failed, not PJUD: the row stays pending and the run brakes after 3
        resumen["fallos"] += 1
        estado["seguidos"] += 1
