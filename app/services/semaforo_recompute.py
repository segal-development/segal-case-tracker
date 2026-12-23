"""Recompute the stored semaforo of many cases with the engine alone (no PJUD).

``Case.semaforo`` is a function of the day (business days left on the firm's plazos),
but it was only rewritten when a case synced. A case that did not sync kept the
previous day's colour (prioridad 1, L4: C-12350-2026 stayed amarillo with its plazo due
the next business day), so screens that read the stored colour disagreed with screens
that read the dates (S5). ``run_daily_recompute`` closes that gap once per Chile day.

Shared with ``scripts/recompute_semaforo.py`` (Fase 0): the candidate selection and the
batch iteration live here so the two never drift apart.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import date

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.case import Case
from app.services import app_settings
from app.services.deadline_engine import DeadlineEngine

logger = logging.getLogger(__name__)

BATCH_SIZE = 200

#: ``app_text_settings`` key holding the Chile day (ISO) of the last completed sweep.
#: Persisted, so a worker restart does not repeat the day's sweep.
LAST_DAY_KEY = "semaforo_recompute_ultimo_dia"


def candidate_case_ids(db: Session, *, active_only: bool = False) -> list[int]:
    """Civil cases whose semaforo the engine can compute, ordered by id.

    Detailed cases, plus never-detailed ones that already flag an available abandono
    (they must not stay green; the engine works from movements, not from the detail).
    ``active_only`` drops archived cases (the daily sweep: no screen shows them).
    """
    query = db.query(Case.id).filter(
        Case.competencia == "civil",
        or_(Case.last_detail_checked_at.isnot(None), Case.abandono_disponible.is_(True)),
    )
    if active_only:
        query = query.filter(Case.status == "active")
    return [row[0] for row in query.order_by(Case.id).all()]


def iter_case_batches(db: Session, ids: list[int], batch_size: int = BATCH_SIZE) -> Iterator[list[Case]]:
    """Yield the cases of ``ids`` in batches; the caller commits (or rolls back) each one."""
    for start in range(0, len(ids), batch_size):
        yield db.query(Case).filter(Case.id.in_(ids[start:start + batch_size])).all()


def run_daily_recompute(
    db: Session, *, today: date, batch_size: int = BATCH_SIZE, force: bool = False
) -> dict | None:
    """Recompute every active civil case once per Chile ``today``; commit per batch.

    Returns ``{"total", "changed"}``, or None when the day was already swept (``force``
    skips that check). Engine only: no PJUD, no alert fan-out. Idempotent: a second pass
    on the same day finds nothing to change. The day is marked done only after the last
    batch committed, so a failure part-way is retried by the next run.
    """
    if not force and app_settings.get_text(db, LAST_DAY_KEY) == today.isoformat():
        return None

    ids = candidate_case_ids(db, active_only=True)
    stats = {"total": len(ids), "changed": 0}
    for batch in iter_case_batches(db, ids, batch_size):
        for case in batch:
            old = case.semaforo
            DeadlineEngine.recompute_case(db, case)
            if case.semaforo != old:
                stats["changed"] += 1
        db.commit()

    app_settings.set_text(db, LAST_DAY_KEY, today.isoformat())
    db.commit()
    logger.info(
        "Semaforo recompute diario %s: %d causas recalculadas, %d cambian de color",
        today.isoformat(), stats["total"], stats["changed"],
    )
    return stats
