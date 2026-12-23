"""Sysgal causas sync: bring each case's responsible lawyer from Sysgal into our tables.

Read-only toward Sysgal; writes only ``sysgal_usuarios`` / ``sysgal_causas``. It never
changes case ownership (``sysgal_owner_by_case`` is the pure input for a later unit).
Not scheduled: the caller decides when to run it.

PRIVACY: nothing here logs a Sysgal payload; only counts reach the logs.
"""

import logging
from collections.abc import Callable, Iterable
from datetime import datetime
from itertools import islice
from typing import Optional, TypeVar

from sqlalchemy import and_, func
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, aliased

from app.models.case import Case
from app.models.sysgal_causa import SysgalCausa
from app.models.sysgal_usuario import SysgalUsuario
from app.services.contrato_estado import recompute_safely
from app.services.lawyer_roster import clear_case_scope_cache
from app.services.matriz_sysgal import VIVAS, load_sysgal_state, reclassify_cases
from app.services.sysgal_client import SysgalClient
from app.services.sysgal_matching import AMBIGUA, CALZADA, match_causa, match_causas, normalize_rol

logger = logging.getLogger(__name__)

_CAUSA_FIELDS = (
    "rol", "tribunal", "tribunal_codigo", "rut_cliente", "abogado_sysgal_id", "abogado_nombre",
    "etapa", "tramite", "matriz", "estado", "competencia", "responsable_desde", "motivo_bloqueo",
)

#: Causas upserted per commit. A full load (~110k causas) in ONE transaction held its row locks for
#: minutes and deadlocked with the station's writes; each batch is short and retried once (S9).
CAUSAS_COMMIT_BATCH = 1000

_STAT_KEYS = (
    "causas", "nuevas", "actualizadas", "calzadas", "sin_calce", "ambiguas", "reemitidos", "reemitidos_pierde",
)


def sync_sysgal_causas(db: Session, client: SysgalClient, full: bool = False) -> dict:
    """Upsert usuarios and causas from Sysgal and (re)match every fetched causa.

    Incremental by default: asks Sysgal only for causas updated since the newest
    ``sysgal_updated_at`` we hold; ``full=True`` (or an empty table) fetches everything.
    The human ``lawyer_id`` mapping of a usuario is never touched.
    """
    now = datetime.utcnow()
    inputs_before, terminadas_before = load_sysgal_state(db)  # state before this sync
    stats = {"usuarios": 0, "causas": 0, "nuevas": 0, "actualizadas": 0,
             "calzadas": 0, "sin_calce": 0, "ambiguas": 0, "reenlazadas": 0, "reemitidos": 0,
             "reemitidos_pierde": 0}

    usuarios = list(client.usuarios())
    stats["usuarios"] = _commit_with_retry(db, lambda: _upsert_usuarios(db, usuarios, now))

    since: datetime | None = None if full else _cursor(db)
    kwargs = {"actualizado_desde": since} if since else {}

    completo = False
    try:
        causas = iter(client.iter_causas(**kwargs))
        while batch := list(islice(causas, CAUSAS_COMMIT_BATCH)):
            # Counted only once the batch is committed: a retried batch never counts twice.
            batch_stats = _commit_with_retry(db, lambda batch=batch: _upsert_causas(db, batch, now))
            for key in _STAT_KEYS:
                stats[key] += batch_stats[key]
        completo = True
    finally:
        # Batches already committed must still reach the cases (terminada flag, matriz, semáforo,
        # contrato_estado), even when a later batch failed: the next sync's "before" state already
        # includes them and would never see the change again.
        if not completo:
            db.rollback()
            _cursor_tras_fallo(db, since)
        clear_case_scope_cache()  # belt and braces: ownership may now come from these links
        stats["reenlazadas"], reemitidos = _rematch_safely(db)
        stats["reemitidos"] += reemitidos
        clear_case_scope_cache()
        _reclassify_changed(db, inputs_before, terminadas_before)
        # New/changed/relinked causas change which RUT is each case's client: refresh contrato_estado.
        recompute_safely(db)
    # The incremental cursor only moves after a complete run: a partial run (rows committed in id
    # order, not date order) must not make the next incremental skip the causas it never reached.
    _guardar_cursor(db)
    logger.info("Sysgal causas sync done: %s", stats)
    return stats


KEY_CURSOR = "sysgal_causas_cursor"


def _cursor(db: Session) -> datetime | None:
    """Incremental cursor: saved after the last complete run; before any, the newest row we hold."""
    from app.services import app_settings

    epoch = app_settings.get_int(db, KEY_CURSOR, 0)
    if epoch == CURSOR_TODO:  # the last run broke off: fetch everything again
        return None
    if epoch > 0:
        return datetime.utcfromtimestamp(epoch)
    return db.query(func.max(SysgalCausa.sysgal_updated_at)).scalar()


CURSOR_TODO = -1


def _cursor_tras_fallo(db: Session, since: datetime | None) -> None:
    """Keep the cursor where this run started (full run → everything), never past unreached causas."""
    from app.services import app_settings

    try:
        valor = CURSOR_TODO if since is None else int((since - datetime(1970, 1, 1)).total_seconds())
        app_settings.set_int(db, KEY_CURSOR, valor)
        db.commit()
    except Exception:  # never mask the original failure
        db.rollback()
        logger.exception("Sysgal causas: could not keep the cursor after a partial run")


def _guardar_cursor(db: Session) -> None:
    from app.services import app_settings

    newest = db.query(func.max(SysgalCausa.sysgal_updated_at)).scalar()
    if newest is None:
        return
    app_settings.set_int(db, KEY_CURSOR, int((newest - datetime(1970, 1, 1)).total_seconds()))
    db.commit()


_T = TypeVar("_T")


def _commit_with_retry(db: Session, apply: Callable[[], _T]) -> _T:
    """Run ``apply`` (session writes) and commit; on a deadlock/operational error roll back and redo it ONCE.

    The rollback discards the failed transaction's writes, so ``apply`` is re-run before the second
    commit (it must re-read its rows). A second failure propagates. Returns ``apply``'s result.
    """
    try:
        result = apply()
        db.commit()
        return result
    except OperationalError:
        db.rollback()
        logger.warning("Sysgal causas sync: commit failed (deadlock?); rolled back, retrying once")
    result = apply()
    db.commit()
    return result


def _upsert_usuarios(db: Session, usuarios: list, now: datetime) -> int:
    """Upsert the Sysgal usuarios (flush only). The human ``lawyer_id`` mapping is never touched."""
    existing = {u.sysgal_id: u for u in db.query(SysgalUsuario).all()}
    for dto in usuarios:
        row = existing.get(dto.sysgal_id)
        if row is None:
            row = SysgalUsuario(sysgal_id=dto.sysgal_id)
            db.add(row)
            existing[dto.sysgal_id] = row
        row.nombre, row.perfil, row.estado, row.correo = dto.nombre, dto.perfil, dto.estado, dto.correo
        row.synced_at = now
    db.flush()
    return len(usuarios)


def _upsert_causas(db: Session, dtos: Iterable, now: datetime) -> dict:
    """Upsert and (re)match one batch of causas (flush only); returns the batch's counts."""
    stats = dict.fromkeys(_STAT_KEYS, 0)
    linked: set[int] = set()  # cases that gained a causa link in this batch (S10.1)
    unlinked: set[int] = set()  # cases that lost one: X -> null or X -> Y (S11.2)
    for dto in dtos:
        row = db.query(SysgalCausa).filter_by(sysgal_id=dto.sysgal_id).one_or_none()
        previous_case_id = row.case_id if row is not None else None
        if row is None:
            row = SysgalCausa(sysgal_id=dto.sysgal_id)
            db.add(row)
            stats["nuevas"] += 1
        else:
            stats["actualizadas"] += 1
        for field in _CAUSA_FIELDS:
            setattr(row, field, getattr(dto, field))
        row.eliminada = bool(dto.eliminada)
        row.bloqueada = bool(dto.bloqueada)
        row.sysgal_updated_at = dto.updated_at
        row.rol_norm = normalize_rol(dto.rol)
        row.synced_at = now

        result = match_causa(db, row.rol_norm, dto.tribunal, dto.tribunal_codigo, dto.rut_cliente)
        # Ambiguity is recorded in match_method (case_id stays NULL) so the report can count it.
        row.case_id = result.case_id
        row.match_method = AMBIGUA if result.status == AMBIGUA else result.method
        if row.case_id is not None and row.case_id != previous_case_id:
            linked.add(row.case_id)
        if previous_case_id is not None and row.case_id != previous_case_id:
            unlinked.add(previous_case_id)
        stats["causas"] += 1
        if result.status == CALZADA:
            stats["calzadas"] += 1
        elif result.status == AMBIGUA:
            stats["ambiguas"] += 1
        else:
            stats["sin_calce"] += 1
        db.flush()
    stats["reemitidos"], stats["reemitidos_pierde"] = reemit_link_changes(db, gained=linked, lost=unlinked)
    return stats


def reemit_link_changes(db: Session, gained: Iterable[int], lost: Iterable[int]) -> tuple[int, int]:
    """S10/S11: re-emit the feed movements of cases whose causa link changed in one batch.

    ORDER (S11.2): losses first ("pierde_causa"), gains LAST ("gana_causa"), so a movement in both
    sets (e.g. its case lost causa A and gained causa B, or a cuaderno sibling of both) ends with
    "gana_causa": it is served with its new non-null ``sysgal_causa_id`` and Sysgal moves or updates
    the trámite instead of deleting it. Across batches and the later rematch (gains only), the last
    applied wins. Returns ``(reemitidos, reemitidos_pierde)``; a movement in both counts once, as a gain.
    """
    from app.models.movement import MOTIVO_GANA_CAUSA, MOTIVO_PIERDE_CAUSA

    gana = _feed_movement_ids(db, gained)
    pierde = _feed_movement_ids(db, lost)
    _mark(db, pierde, MOTIVO_PIERDE_CAUSA)
    _mark(db, gana, MOTIVO_GANA_CAUSA)
    return len(gana), len(pierde - gana)


def reemit_feed_movements(db: Session, case_ids: Iterable[int]) -> int:
    """S10: re-emit with "gana_causa" the Sysgal feed movements of cases that just gained their causa link.

    Movements served while the case had no ``sysgal_causa_id`` reached Sysgal "sin causa"; moving
    their ``actualizado_at`` (``mark_movement_content_updated``) makes ``cursor=actualizado`` serve
    them again, now with the link. Flush-level writes; the caller commits. Returns the count.
    """
    from app.models.movement import MOTIVO_GANA_CAUSA

    movement_ids = _feed_movement_ids(db, case_ids)
    _mark(db, movement_ids, MOTIVO_GANA_CAUSA)
    return len(movement_ids)


def _mark(db: Session, movement_ids: set[int], motivo: str) -> None:
    from app.models.movement import mark_movement_content_updated

    for movement_id in sorted(movement_ids):
        mark_movement_content_updated(db, movement_id, motivo_reemision=motivo)


def _feed_movement_ids(db: Session, case_ids: Iterable[int]) -> set[int]:
    """Feed movements of the cases and their cuaderno siblings (same ROL and court, the feed's sibling rule).

    Only movements that reached the feed: not historial and stored at/after ``sysgal_feed_desde``
    (unset → none, S10.2/S11.4).
    """
    from app.models.movement import Movement
    from app.services import app_settings

    case_ids = set(case_ids)
    if not case_ids:
        return set()
    desde = app_settings.sysgal_feed_desde(db)
    if desde is None:
        return set()
    linked, sibling = aliased(Case), aliased(Case)
    siblings = {
        sibling_id
        for (sibling_id,) in db.query(sibling.id)
        .join(linked, and_(sibling.rol == linked.rol, sibling.court_id == linked.court_id))
        .filter(linked.id.in_(case_ids))
    }
    return {
        movement_id
        for (movement_id,) in db.query(Movement.id).filter(
            Movement.case_id.in_(case_ids | siblings),
            Movement.es_historial.is_(False),
            Movement.created_at >= desde,
        )
    }


def _rematch_safely(db: Session) -> tuple[int, int]:
    """Link active causas that are still unlinked (cases created after their first match).

    Returns ``(reenlazadas, reemitidos)``: the newly linked cases' feed movements are re-emitted with
    "gana_causa" (S10). Only ``case_id IS NULL`` rows are read, so this path never loses a link (S11.2).
    SAFE-FAIL: the causas data is already committed; a failure is logged and the next sync retries.
    """
    try:
        linked: set[int] = set()
        report = rematch_unlinked(db, linked_case_ids=linked)
        reemitidos = reemit_feed_movements(db, linked)
        db.commit()
        return report["reenlazadas"], reemitidos
    except Exception:
        db.rollback()
        logger.exception("Sysgal causas sync: re-match of unlinked causas failed (non-fatal)")
        return 0, 0


def rematch_unlinked(db: Session, dry_run: bool = False, linked_case_ids: set[int] | None = None) -> dict:
    """Run the matcher over every ACTIVE, non-eliminada causa with ``case_id IS NULL`` (bulk).

    Rows that already have a ``case_id`` are never read nor re-pointed. Writes (flush only, the
    caller commits) ``case_id``/``match_method`` of the rows that now match; ``dry_run`` writes nothing.
    Returns counts only: ``candidatas``, ``reenlazadas``, ``ambiguas``, ``sin_calce``. When given,
    ``linked_case_ids`` collects the case ids that gained a link (never filled on a dry run).
    """
    rows = (
        db.query(SysgalCausa)
        .filter(
            SysgalCausa.case_id.is_(None),
            SysgalCausa.eliminada.is_(False),
            func.lower(func.trim(SysgalCausa.estado)).in_(VIVAS),
        )
        .order_by(SysgalCausa.id)
        .all()
    )
    results = match_causas(db, [(r.rol_norm, r.tribunal, r.tribunal_codigo, r.rut_cliente) for r in rows])
    report = {"candidatas": len(rows), "reenlazadas": 0, "ambiguas": 0, "sin_calce": 0}
    for row, result in zip(rows, results):
        if result.status == CALZADA:
            report["reenlazadas"] += 1
            if not dry_run:
                row.case_id, row.match_method = result.case_id, result.method
                if linked_case_ids is not None and result.case_id is not None:
                    linked_case_ids.add(result.case_id)
        elif result.status == AMBIGUA:
            report["ambiguas"] += 1
            if not dry_run:
                row.match_method = AMBIGUA
        else:
            report["sin_calce"] += 1
    if not dry_run:
        db.flush()
    return report


def _reclassify_changed(db: Session, inputs_before: dict, terminadas_before: Optional[set] = None) -> None:
    """Recompute the matriz and ``terminada_en_sysgal`` of the cases whose Sysgal etapa/tramite/matriz (or link/terminada state) changed.

    Compares the effective Sysgal input per case before/after the sync, so a newly linked,
    unlinked, terminated or edited causa is all covered; unchanged and unlinked cases are
    never touched. SAFE-FAIL: the causas data is already committed, so a failure here is only
    logged (the next full recompute fixes it).
    """
    try:
        after, terminadas_after = load_sysgal_state(db)
        changed = {cid for cid in inputs_before.keys() | after.keys() if inputs_before.get(cid) != after.get(cid)}
        if terminadas_before is not None:  # also cases whose "terminada en Sysgal" flag flips
            changed |= terminadas_before ^ terminadas_after
        n = reclassify_cases(db, changed)
        logger.info("Sysgal causas sync: matriz reclassified for %d case(s)", n)
    except Exception:
        db.rollback()
        logger.exception("Sysgal causas sync: matriz reclassification failed (non-fatal)")


def sysgal_owner_by_case(db: Session) -> dict[int, int]:
    """``{case_id: lawyer_id}`` for matched, active, non-eliminada causas whose responsible is mapped.

    Only live causas (``estado`` activa or bloqueada) count: a terminated Sysgal causa never decides an owner.
    The lawyer also applies to the SIBLING cuadernos of a matched case (our cases with the same
    ``rol`` and ``court_id``), unless a sibling has its own matched causa, which keeps its own owner.
    If several causas point at one case, the most recently updated wins (ties: highest
    ``sysgal_id``), so the result is deterministic. Pure read; one query.
    """
    matched, sibling = aliased(Case), aliased(Case)
    rows = (
        db.query(SysgalCausa.case_id, sibling.id, SysgalUsuario.lawyer_id)
        .join(SysgalUsuario, SysgalUsuario.sysgal_id == SysgalCausa.abogado_sysgal_id)
        .join(matched, matched.id == SysgalCausa.case_id)
        .join(sibling, and_(sibling.rol == matched.rol, sibling.court_id == matched.court_id))
        .filter(
            SysgalCausa.case_id.isnot(None),
            SysgalCausa.eliminada.is_(False),
            func.lower(func.trim(SysgalCausa.estado)).in_(VIVAS),
            SysgalUsuario.lawyer_id.isnot(None),
        )
        .order_by(func.coalesce(SysgalCausa.sysgal_updated_at, datetime.min), SysgalCausa.sysgal_id)
        .all()
    )
    direct = {case_id: lawyer_id for case_id, _sibling_id, lawyer_id in rows}  # later rows overwrite earlier
    inherited = {sibling_id: lawyer_id for _case_id, sibling_id, lawyer_id in rows}
    return {**inherited, **direct}
