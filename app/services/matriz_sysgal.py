"""Sysgal inputs for the matriz classifier (bulk preload) and targeted reclassification.

The classifier stays pure: ``load_sysgal_inputs`` reads, in ONE query, the data of the
Sysgal causa that decides each linked case, and ``MatrizMappingCache`` carries it.
``reclassify_cases`` re-runs the classifier for a given set of cases (used after the daily
Sysgal causas sync for the cases whose Sysgal etapa/tramite/matriz changed).
"""
import logging
from datetime import datetime
from typing import Iterable, NamedTuple, Optional

from sqlalchemy import and_, func
from sqlalchemy.orm import Session, aliased

from app.models.case import Case
from app.models.sysgal_causa import SysgalCausa

logger = logging.getLogger(__name__)

ACTIVA = "activa"  # SysgalCausa.estado of a live causa (compared lowercase/trimmed)
# SysgalCausa.estado of a causa blocked in Sysgal (e.g. client morosity): not finished, so it still
# decides the case like an active one and never marks it ``terminada_en_sysgal`` (S9).
BLOQUEADA = "bloqueada"
VIVAS = (ACTIVA, BLOQUEADA)
MATRICES = ("M1 Baja", "M1 Alta", "M2", "M3")

_CHUNK = 5000


class SysgalInput(NamedTuple):
    """What the classifier reads from the Sysgal causa linked to a case."""

    matriz: Optional[str]
    etapa: Optional[str]
    tramite: Optional[str]


def load_sysgal_state(db: Session) -> tuple[dict[int, SysgalInput], set[int]]:
    """``(inputs, terminadas)`` from ONE query over the Sysgal causas linked to a case.

    ``inputs`` is ``{case_id: SysgalInput}`` for cases decided by a live (activa or bloqueada),
    non-eliminada causa.
    A case's OWN active link wins. A case without one inherits the inputs of the active causa
    linked to another case with the same ``rol`` + ``court_id`` (its Principal sibling), for
    matriz classification only (``sysgal_causas.case_id`` is never touched).
    Several rows for one case: the most recently updated wins (ties: highest ``id``).

    ``terminadas`` are the cases with a linked causa (any state) but NO input, own or inherited:
    Sysgal knows them and considers them ended (``cases.terminada_en_sysgal``).
    """
    matched, sibling = aliased(Case), aliased(Case)
    active = and_(SysgalCausa.eliminada.is_(False), func.lower(func.trim(SysgalCausa.estado)).in_(VIVAS))
    rows = (
        db.query(SysgalCausa.case_id, sibling.id, SysgalCausa.matriz, SysgalCausa.etapa, SysgalCausa.tramite, active)
        .join(matched, matched.id == SysgalCausa.case_id)
        .outerjoin(sibling, and_(active, sibling.rol == matched.rol, sibling.court_id == matched.court_id))
        .filter(SysgalCausa.case_id.isnot(None))
        .order_by(func.coalesce(SysgalCausa.sysgal_updated_at, datetime.min), SysgalCausa.id)
        .all()
    )
    direct = {cid: SysgalInput(m, e, t) for cid, target, m, e, t, act in rows if act and cid == target}
    inherited = {target: SysgalInput(m, e, t) for cid, target, m, e, t, act in rows if act and cid != target}
    inputs = {**inherited, **direct}  # later rows overwrite earlier ones
    terminadas = {cid for cid, *_ in rows} - inputs.keys()
    return inputs, terminadas


def load_sysgal_inputs(db: Session) -> dict[int, SysgalInput]:
    """``{case_id: SysgalInput}`` of the active Sysgal input per case (see ``load_sysgal_state``)."""
    return load_sysgal_state(db)[0]


def load_terminada_ids(db: Session) -> set[int]:
    """Case ids with ``terminada_en_sysgal`` (see ``load_sysgal_state``)."""
    return load_sysgal_state(db)[1]


def _recompute_semaforo(db: Session, case: Case) -> None:
    """Safe-fail semáforo recompute (never raises; see ``_maybe_recompute_deadlines``)."""
    from app.services.sync_service import (
        _maybe_recompute_deadlines,  # lazy: avoids an import cycle
    )

    # Savepoint: a DB-level failure inside the engine rolls back only this recompute,
    # never the matriz/terminada writes of the batch.
    try:
        with db.begin_nested():
            _maybe_recompute_deadlines(db, case)
    except Exception:
        logger.exception("semaforo recompute failed for case_id=%s; reclassify continues", case.id)


def reclassify_cases(db: Session, case_ids: Iterable[int]) -> int:
    """Recompute and persist the matriz of the given civil cases (and only those).

    Commits once at the end; returns how many cases were rewritten. A case whose
    ``terminada_en_sysgal`` flag flips gets its semáforo recomputed (the engine exempts a
    terminada abandono from the forced rojo, so a reactivated causa must be re-evaluated);
    an engine failure is logged and never breaks the sync.
    """
    from app.services.matriz_classifier import MatrizMappingCache, classify_case

    ids = sorted(set(case_ids))
    if not ids:
        return 0
    cache = MatrizMappingCache.load(db)
    cache.preload_latest_movements(db, ids)
    done = 0
    for start in range(0, len(ids), _CHUNK):
        cases = (
            db.query(Case)
            .filter(Case.id.in_(ids[start : start + _CHUNK]), Case.competencia == "civil")
            .all()
        )
        for case in cases:
            result = classify_case(db, case, mapping_cache=cache)
            case.matriz = result.matriz
            case.matriz_etapa = result.matriz_etapa
            case.matriz_origen = result.origen
            case.matriz_computed_at = datetime.utcnow()
            terminada = case.id in cache.sysgal_terminadas
            flag_changed = bool(case.terminada_en_sysgal) != terminada
            case.terminada_en_sysgal = terminada
            if flag_changed:
                _recompute_semaforo(db, case)
            done += 1
    db.commit()
    return done
