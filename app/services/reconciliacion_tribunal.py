"""Reconciliation by tribunal (S5): self-healing of rows left by a fetch of the wrong tribunal.

A ROL repeats across courts, and before S1/S2 a fetch could bring another court's case; since
``_sync_entities`` / ``sync_movements`` only insert, those litigantes and movements stayed. Every
fetch is now of the right tribunal, so on each verified, complete detail (consulta or Mis Causas)
the case's stored litigantes and movements absent from it are foreign.

``reconciliar_caso`` runs inside the caller's sync transaction, after the upserts and before the
normal deadline/matriz recompute, and never commits:

* Verified and complete only: the detail carries the case's ROL and court and both its litigantes
  and movements tables. Otherwise nothing is touched.
* Movements are reconciled only when the detail has at most one cuaderno: the other cuadernos'
  movements are loaded best-effort (consulta) or not at all (Mis Causas), so their absence proves
  nothing. They are counted as ``movimientos_sin_verificar``.
* Brake (S5.4): more than half of the stored movements, or every stored litigante, absent → the
  case is counted as braked and nothing is removed.
* Switch ``reconciliar_por_tribunal`` (S5.2): only "on" removes; anything else is a dry run that
  only logs and stores the per-case counters (``reconciliacion_conteos``).
* Removal (S5.1/S5.5): each removed row is first copied to ``reconciliacion_respaldos`` (same
  transaction). Dependents of a removed movement: its alerts and documents are removed; engine plazos
  it triggered are removed with their escalation alerts, a human plazo only loses the link; a
  verdict pointing at it is unlinked (the FK's own ``SET NULL``). A movement a hito points at is
  kept (payable work; counted as ``movimientos_retenidos``).

"Stored" means what the case had BEFORE this fetch (the rows the upserts prefetched): the rows the
fetch just inserted are in the detail by definition, and the brake compares with the case's prior
state. A clean case costs no query: the prefetched rows are passed in, and the switch, court and
dependents are read only when something is absent. Failures never abort the sync: the work runs in
a SAVEPOINT that is rolled back and logged.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable, Optional

from sqlalchemy import func, inspect as sa_inspect
from sqlalchemy.orm import Session

from app.models.alert import Alert
from app.models.case import Case
from app.models.case_deadline import CaseDeadline
from app.models.case_litigante import CaseLitigante
from app.models.document import Document
from app.models.hito import Hito
from app.models.movement import Movement
from app.models.reconciliacion_respaldo import ReconciliacionConteo, ReconciliacionRespaldo
from app.models.sysgal_incorporacion import SysgalIncorporacion
from app.services import app_settings

logger = logging.getLogger(__name__)

MODO_DRY_RUN = "dry_run"
MODO_ON = "on"
MODOS = (MODO_DRY_RUN, MODO_ON)

MOTIVO_AUSENTE = "ausente_en_detalle"
MOTIVO_DEPENDE_MOVIMIENTO = "depende_de_movimiento"
MOTIVO_DEPENDE_PLAZO = "depende_de_plazo"
FRENO_MOVIMIENTOS = "movimientos"
FRENO_LITIGANTES = "litigantes"
ALERTA_ESCALADO = "plazo_fatal_escalado"


@dataclass
class Resultado:
    modo: str
    litigantes: int = 0
    movimientos: int = 0
    dependientes: int = 0
    movimientos_retenidos: int = 0
    movimientos_sin_verificar: int = 0
    frenado: bool = False
    motivo_freno: Optional[str] = None


# ---------------------------------------------------------------------------
# Switch
# ---------------------------------------------------------------------------


def modo(db: Session) -> str:
    """``on`` only when the setting is exactly "on"; anything else (absent included) is dry run."""
    value = app_settings.get_text(db, app_settings.KEY_RECONCILIAR_POR_TRIBUNAL)
    return MODO_ON if value == MODO_ON else MODO_DRY_RUN


def set_modo(db: Session, value: str) -> None:
    """Flush-only; raises ValueError for anything but ``dry_run`` / ``on``."""
    if value not in MODOS:
        raise ValueError(f"modo inválido: {value!r} (dry_run | on)")
    app_settings.set_text(db, app_settings.KEY_RECONCILIAR_POR_TRIBUNAL, value)


# ---------------------------------------------------------------------------
# Reconciliation of one case
# ---------------------------------------------------------------------------


def _clave_movimiento(folio: Any, descripcion: Any) -> tuple:
    """The key ``sync_movements`` stores under: (folio, description), NUL bytes scrubbed."""
    if isinstance(descripcion, str):
        descripcion = descripcion.replace("\x00", "")
    if isinstance(folio, str):
        folio = folio.replace("\x00", "")
    return (folio, descripcion)


def _detalle_verificado(case: Case, detail: Any) -> bool:
    from app.services.estado_diario_probe import normalize_court_name

    pjud_case = getattr(detail, "case", None)
    rol = getattr(pjud_case, "rol", None)
    tribunal = getattr(pjud_case, "tribunal", None)
    if not isinstance(rol, str) or not isinstance(tribunal, str) or not tribunal.strip():
        return False
    if rol.strip().upper() != (case.rol or "").strip().upper():
        return False
    court = case.court
    return court is not None and normalize_court_name(tribunal) == normalize_court_name(court.name)


def _fila_json(row: Any) -> dict:
    data = {}
    for attr in sa_inspect(row).mapper.column_attrs:
        value = getattr(row, attr.key)
        if isinstance(value, (datetime, date)):
            value = value.isoformat()
        elif isinstance(value, Decimal):
            value = str(value)
        data[attr.key] = value
    return data


def _respaldar_y_borrar(db: Session, case_id: int, rows: Iterable[Any], motivo: str) -> int:
    n = 0
    now = datetime.utcnow()
    for row in rows:
        db.add(
            ReconciliacionRespaldo(
                case_id=case_id,
                tabla=row.__tablename__,
                fila_id=row.id,
                motivo=motivo,
                datos=_fila_json(row),
                created_at=now,
            )
        )
        db.delete(row)
        n += 1
    return n


def _plazo_del_motor(row: CaseDeadline) -> bool:
    return not row.is_manual and row.marked_by is None and row.marked_at is None


def _dependientes(db: Session, case_id: int, mov_ids: list) -> dict:
    """Rows pointing at the absent movements (one query per table)."""
    if not mov_ids:
        return {"hitos": set(), "alertas": [], "documentos": [], "plazos": [], "escalados": []}
    hitos = {mid for (mid,) in db.query(Hito.movement_id).filter(Hito.movement_id.in_(mov_ids)).all()}
    alertas = db.query(Alert).filter(Alert.movement_id.in_(mov_ids)).all()
    documentos = db.query(Document).filter(Document.movement_id.in_(mov_ids)).all()
    plazos = (
        db.query(CaseDeadline)
        .filter(
            (CaseDeadline.source_movement_id.in_(mov_ids))
            | (CaseDeadline.verdict_movement_id.in_(mov_ids))
        )
        .all()
    )
    plazo_ids = [p.id for p in plazos if p.source_movement_id in mov_ids and _plazo_del_motor(p)]
    escalados = (
        db.query(Alert)
        .filter(Alert.entity_type == ALERTA_ESCALADO, Alert.entity_id.in_(plazo_ids))
        .all()
        if plazo_ids
        else []
    )
    return {
        "hitos": hitos, "alertas": alertas, "documentos": documentos,
        "plazos": plazos, "escalados": escalados,
    }


def _contar_dependientes(dep: dict, removibles: set) -> int:
    plazos_borrados = [
        p for p in dep["plazos"] if p.source_movement_id in removibles and _plazo_del_motor(p)
    ]
    plazo_ids = {p.id for p in plazos_borrados}
    return (
        sum(1 for a in dep["alertas"] if a.movement_id in removibles)
        + sum(1 for d in dep["documentos"] if d.movement_id in removibles)
        + len(plazos_borrados)
        + sum(1 for a in dep["escalados"] if a.entity_id in plazo_ids)
    )


def _borrar_movimientos(db: Session, case: Case, movimientos: list, dep: dict) -> int:
    """Back up and remove ``movimientos`` and what depends on them. Returns the dependents removed."""
    ids = {m.id for m in movimientos}
    removidos = 0
    plazos_borrados = []
    for plazo in dep["plazos"]:
        if plazo.source_movement_id in ids:
            if _plazo_del_motor(plazo):
                plazos_borrados.append(plazo)
                continue
            plazo.source_movement_id = None  # human work stays; only the link goes
        if plazo.verdict_movement_id in ids:
            plazo.verdict_movement_id = None  # what the FK's ON DELETE SET NULL would do
    plazo_ids = {p.id for p in plazos_borrados}
    removidos += _respaldar_y_borrar(
        db, case.id, [a for a in dep["escalados"] if a.entity_id in plazo_ids], MOTIVO_DEPENDE_PLAZO
    )
    removidos += _respaldar_y_borrar(db, case.id, plazos_borrados, MOTIVO_DEPENDE_MOVIMIENTO)
    removidos += _respaldar_y_borrar(
        db, case.id, [a for a in dep["alertas"] if a.movement_id in ids], MOTIVO_DEPENDE_MOVIMIENTO
    )
    removidos += _respaldar_y_borrar(
        db, case.id, [d for d in dep["documentos"] if d.movement_id in ids], MOTIVO_DEPENDE_MOVIMIENTO
    )
    db.flush()  # dependents go before the movements they point at
    _respaldar_y_borrar(db, case.id, movimientos, MOTIVO_AUSENTE)
    return removidos


def _guardar_conteo(db: Session, case_id: int, res: Resultado) -> None:
    row = db.query(ReconciliacionConteo).filter_by(case_id=case_id).one_or_none()
    if row is None:
        row = ReconciliacionConteo(case_id=case_id)
        db.add(row)
    row.modo = res.modo
    row.litigantes = res.litigantes
    row.movimientos = res.movimientos
    row.dependientes = res.dependientes
    row.movimientos_retenidos = res.movimientos_retenidos
    row.movimientos_sin_verificar = res.movimientos_sin_verificar
    row.frenado = res.frenado
    row.motivo_freno = res.motivo_freno
    row.updated_at = datetime.utcnow()


def reconciliar_caso(
    db: Session,
    case: Case,
    detail: Any,
    *,
    movimientos: Optional[list] = None,
    litigantes: Optional[list] = None,
) -> Optional[Resultado]:
    """Reconcile ``case`` against a freshly fetched ``detail``. Flush-only; never raises.

    ``movimientos`` / ``litigantes``: the rows the case had before this fetch, as prefetched by
    ``sync_movements`` / ``_sync_entities`` (``loaded=``); queried when None. Rows a commit expired
    are reloaded with one query. Returns None when nothing was absent or the detail could not be
    trusted; otherwise the outcome, which is also stored as the case's counter.
    """
    try:
        return _reconciliar(db, case, detail, movimientos, litigantes)
    except Exception:
        logger.exception(
            "reconciliacion_tribunal: failed for case_id=%s; nothing removed, sync continues",
            getattr(case, "id", "?"),
        )
        return None


def _reconciliar(db, case, detail, movimientos, litigantes) -> Optional[Resultado]:
    from app.services.sync_service import litigante_natural_key

    detalle_lits = getattr(detail, "litigantes", None)
    detalle_movs = getattr(detail, "movements", None)
    if not isinstance(detalle_lits, list) or not isinstance(detalle_movs, list):
        return None
    if not detalle_lits or not detalle_movs:
        return None  # incomplete: a missing table proves nothing

    if litigantes is None:
        litigantes = db.query(CaseLitigante).filter(CaseLitigante.case_id == case.id).all()
    if movimientos is None:
        movimientos = db.query(Movement).filter(Movement.case_id == case.id).all()
    elif any(sa_inspect(m).expired_attributes for m in movimientos):
        # One query refreshes every expired row in the identity map (no per-row reload).
        db.query(Movement).filter(Movement.case_id == case.id).all()

    claves_lits = {litigante_natural_key(lit) for lit in detalle_lits}
    claves_movs = {_clave_movimiento(m.folio, m.descripcion) for m in detalle_movs}
    lits_ausentes = [r for r in litigantes if r.natural_key not in claves_lits]
    movs_ausentes = [
        m for m in movimientos if _clave_movimiento(m.folio, m.description) not in claves_movs
    ]
    if not lits_ausentes and not movs_ausentes:
        return None  # the common case: no query, no write

    if not _detalle_verificado(case, detail):
        logger.info(
            "reconciliacion_tribunal: case_id=%s detail not verified (rol/tribunal); skipped",
            case.id,
        )
        return None

    res = Resultado(modo=modo(db))
    cuadernos = getattr(detail, "cuadernos", None)
    if isinstance(cuadernos, list) and len(cuadernos) > 1:
        res.movimientos_sin_verificar = len(movs_ausentes)
        movs_ausentes = []

    total_movs = len(movimientos)
    if movs_ausentes and len(movs_ausentes) * 2 > total_movs:
        res.frenado, res.motivo_freno = True, FRENO_MOVIMIENTOS
    elif litigantes and len(lits_ausentes) == len(litigantes):
        res.frenado, res.motivo_freno = True, FRENO_LITIGANTES

    with db.begin_nested():
        dep = _dependientes(db, case.id, [m.id for m in movs_ausentes])
        retenidos = [m for m in movs_ausentes if m.id in dep["hitos"]]
        removibles = [m for m in movs_ausentes if m.id not in dep["hitos"]]
        res.litigantes = len(lits_ausentes)
        res.movimientos = len(removibles) if not res.frenado else len(movs_ausentes)
        res.movimientos_retenidos = len(retenidos)
        res.dependientes = _contar_dependientes(dep, {m.id for m in removibles})

        if res.modo == MODO_ON and not res.frenado:
            _respaldar_y_borrar(db, case.id, lits_ausentes, MOTIVO_AUSENTE)
            _borrar_movimientos(db, case, removibles, dep)
            db.flush()
            newest = (
                db.query(func.max(Movement.movement_date))
                .filter(Movement.case_id == case.id)
                .scalar()
            )
            if newest is not None and newest != case.last_movement_at:
                case.last_movement_at = newest
        _guardar_conteo(db, case.id, res)
        db.flush()

    logger.warning(
        "reconciliacion_tribunal: case_id=%s rol=%s modo=%s frenado=%s(%s) litigantes=%d "
        "movimientos=%d dependientes=%d retenidos=%d sin_verificar=%d",
        case.id, case.rol, res.modo, res.frenado, res.motivo_freno, res.litigantes,
        res.movimientos, res.dependientes, res.movimientos_retenidos, res.movimientos_sin_verificar,
    )
    return res


# ---------------------------------------------------------------------------
# S5.3 — incorporated cases first in the detail rotation
# ---------------------------------------------------------------------------


def priorizar_incorporadas(db: Session) -> dict:
    """One shot: NULL ``last_detail_checked_at`` of every case incorporated from Sysgal.

    Flush-only. A marker setting makes it idempotent: once applied, later calls change nothing
    (cases the rotation has checked since keep their timestamp).
    """
    if app_settings.get_text(db, app_settings.KEY_INCORPORADAS_PRIORIZADAS, for_update=True):
        return {"priorizadas": 0, "ya_aplicada": True}
    ids = (
        db.query(SysgalIncorporacion.case_id)
        .filter(SysgalIncorporacion.case_id.isnot(None))
        .distinct()
        .subquery()
    )
    n = (
        db.query(Case)
        .filter(Case.id.in_(db.query(ids.c.case_id)))
        .update({Case.last_detail_checked_at: None}, synchronize_session=False)
    )
    app_settings.set_text(
        db, app_settings.KEY_INCORPORADAS_PRIORIZADAS, datetime.utcnow().isoformat(timespec="seconds")
    )
    logger.warning("reconciliacion_tribunal: %d incorporated cases put first in the rotation", n)
    return {"priorizadas": n, "ya_aplicada": False}


# ---------------------------------------------------------------------------
# Counters
# ---------------------------------------------------------------------------


def resumen(db: Session) -> dict:
    """Current switch, totals per mode (braked cases apart) and the braked case ids."""
    vacio = {"casos": 0, "litigantes": 0, "movimientos": 0, "dependientes": 0}
    total = {MODO_DRY_RUN: dict(vacio), MODO_ON: dict(vacio)}
    rows = (
        db.query(
            ReconciliacionConteo.modo,
            func.count(ReconciliacionConteo.id),
            func.coalesce(func.sum(ReconciliacionConteo.litigantes), 0),
            func.coalesce(func.sum(ReconciliacionConteo.movimientos), 0),
            func.coalesce(func.sum(ReconciliacionConteo.dependientes), 0),
        )
        .filter(ReconciliacionConteo.frenado.is_(False))
        .group_by(ReconciliacionConteo.modo)
        .all()
    )
    for m, casos, lits, movs, deps in rows:
        if m in total:
            total[m] = {
                "casos": int(casos), "litigantes": int(lits),
                "movimientos": int(movs), "dependientes": int(deps),
            }
    retenidos, sin_verificar = db.query(
        func.coalesce(func.sum(ReconciliacionConteo.movimientos_retenidos), 0),
        func.coalesce(func.sum(ReconciliacionConteo.movimientos_sin_verificar), 0),
    ).one()
    frenados = [
        cid
        for (cid,) in db.query(ReconciliacionConteo.case_id)
        .filter(ReconciliacionConteo.frenado.is_(True))
        .order_by(ReconciliacionConteo.case_id)
        .all()
    ]
    return {
        "modo": modo(db),
        "total": {
            **total,
            "frenados": len(frenados),
            "movimientos_retenidos": int(retenidos),
            "movimientos_sin_verificar": int(sin_verificar),
        },
        "casos_frenados": frenados,
    }
