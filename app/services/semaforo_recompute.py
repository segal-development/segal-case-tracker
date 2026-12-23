"""Recompute the stored semaforo of many cases with the engine alone (no PJUD).

``Case.semaforo`` is a function of the day (business days left on the firm's plazos),
but it was only rewritten when a case synced. A case that did not sync kept the
previous day's colour (prioridad 1, L4: C-12350-2026 stayed amarillo with its plazo due
the next business day), so screens that read the stored colour disagreed with screens
that read the dates (S5). ``run_daily_recompute`` closes that gap once per Chile day.

Shared with ``scripts/recompute_semaforo.py`` (Fase 0): the candidate selection and the
batch iteration live here so the two never drift apart.

Runs ONLY on the VM worker, next to Cloud SQL (``SEMAFORO_RECOMPUTE_DIARIO_ENABLED``, see
``sync_scheduler``): ~15 statements per case from the station would hold row locks for
hours. Batches are small and committed one by one; each case is re-read (and locked) at
the start of its batch so a liberación or a Sysgal flag committed meanwhile is never
overwritten with a stale copy.

NO notification goes out at night (Marcelo, 23/12: "solo cambiar el color; el abogado lo ve
al entrar y en el correo diario de las 7 am"). A case the sweep turns rojo is recorded in
``PENDING_KEY`` and ``emit_pending_alerts`` sends its semaforo_rojo alert, through the very
path a sync uses (``sync_service.emit_deadline_alerts``), from 07:00 Chile on.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import date, datetime, timedelta

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.case import Case
from app.services import app_settings
from app.services.deadline_engine import DeadlineEngine, SemaforoTransition

logger = logging.getLogger(__name__)

BATCH_SIZE = 200
#: The nightly sweep's batch: short transactions, short row locks.
DAILY_BATCH_SIZE = 20

#: ``app_text_settings`` key holding the Chile day (ISO) of the last completed sweep.
#: Persisted, so a worker restart does not repeat the day's sweep.
#: While a sweep runs the value is ``running:<utc iso>`` (the claim, see ``_claim``).
LAST_DAY_KEY = "semaforo_recompute_ultimo_dia"
RUNNING_PREFIX = "running:"
#: A claim older than this is a crashed run: the next fire takes it over.
CLAIM_STALE_AFTER = timedelta(hours=3)

#: JSON ``{case_id: {"old": <semaforo before>, "old_fatal": bool}}`` of the transitions the
#: sweep made and nobody was told about yet. Persisted: survives a restart.
PENDING_KEY = "semaforo_rojo_pendientes"
#: Chile hour from which the deferred alerts may go out.
EMIT_FROM_HOUR = 7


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


def iter_case_batches(
    db: Session, ids: list[int], batch_size: int = BATCH_SIZE, *, fresh: bool = False
) -> Iterator[list[Case]]:
    """Yield the cases of ``ids`` in batches; the caller commits (or rolls back) each one.

    ``fresh``: re-read every case from the database (``populate_existing``) and lock it
    for the batch (``FOR UPDATE SKIP LOCKED``; a case a sync holds is skipped, the sync
    recomputes it anyway), so nothing committed meanwhile is overwritten.
    """
    for start in range(0, len(ids), batch_size):
        query = db.query(Case).filter(Case.id.in_(ids[start:start + batch_size]))
        if fresh:
            query = query.populate_existing().with_for_update(of=Case, skip_locked=True)
        yield query.order_by(Case.id).all()


def _claim(db: Session, today: date, *, force: bool) -> tuple[bool, str]:
    """Atomic check-and-set of the day marker: ``(claimed, previous value)``.

    The marker row is created if absent and locked (``SELECT ... FOR UPDATE``) while it is
    read and set to ``running:<now>``, so two workers can never both sweep the same day.
    """
    app_settings.ensure_text(db, LAST_DAY_KEY)
    previous = app_settings.get_text(db, LAST_DAY_KEY, "", for_update=True) or ""
    if not force and previous == today.isoformat():
        db.rollback()
        return False, previous
    if previous.startswith(RUNNING_PREFIX):
        try:
            started = datetime.fromisoformat(previous[len(RUNNING_PREFIX):])
        except ValueError:
            started = None
        if started is not None and datetime.utcnow() - started < CLAIM_STALE_AFTER:
            db.rollback()
            return False, previous
    app_settings.set_text(db, LAST_DAY_KEY, f"{RUNNING_PREFIX}{datetime.utcnow().isoformat()}")
    db.commit()
    return True, previous


def _record_pending(db: Session, entries: dict[str, dict]) -> None:
    """Merge the batch's unannounced transitions into ``PENDING_KEY`` (same transaction)."""
    if not entries:
        return
    raw = app_settings.get_text(db, PENDING_KEY, "", for_update=True) or ""
    pending = json.loads(raw) if raw else {}
    for case_id, entry in entries.items():
        pending.setdefault(case_id, entry)  # the earliest "before" wins
    app_settings.set_text(db, PENDING_KEY, json.dumps(pending, sort_keys=True))


def run_daily_recompute(
    db: Session, *, today: date, batch_size: int = DAILY_BATCH_SIZE, force: bool = False
) -> dict | None:
    """Recompute every active civil case once per Chile ``today``; commit per batch.

    Returns ``{"total", "changed"}``, or None when the day was already swept or another
    run holds the claim (``force`` only skips the "already swept" check). Engine only:
    no PJUD and NO alert; a case turned rojo is left in ``PENDING_KEY`` for
    ``emit_pending_alerts``. Idempotent: a second pass on the same day changes nothing.
    The day is marked done only after the last batch committed; on failure the claim is
    released (the previous marker is put back) and the error re-raised.
    """
    claimed, previous = _claim(db, today, force=force)
    if not claimed:
        return None
    app_settings.ensure_text(db, PENDING_KEY, "{}")

    ids = candidate_case_ids(db, active_only=True)
    stats = {"total": len(ids), "changed": 0}
    pending_count = 0
    try:
        for batch in iter_case_batches(db, ids, batch_size, fresh=True):
            entries: dict[str, dict] = {}
            for case in batch:
                old = case.semaforo
                transition = DeadlineEngine.recompute_case(db, case)
                if case.semaforo != old:
                    stats["changed"] += 1
                if transition.entered_rojo or transition.fatal_appeared:
                    entries[str(case.id)] = {
                        "old": transition.old_semaforo,
                        "old_fatal": transition.old_fatal,
                    }
            _record_pending(db, entries)
            pending_count += len(entries)
            db.commit()
    except Exception:
        db.rollback()
        app_settings.set_text(db, LAST_DAY_KEY, previous)
        db.commit()
        raise

    app_settings.set_text(db, LAST_DAY_KEY, today.isoformat())
    db.commit()
    logger.info(
        "Semaforo recompute diario %s: %d causas recalculadas, %d cambian de color, "
        "%d avisos diferidos a las %02d:00",
        today.isoformat(), stats["total"], stats["changed"], pending_count, EMIT_FROM_HOUR,
    )
    return stats


def emit_pending_alerts(db: Session, *, now: datetime) -> int:
    """Send the alerts of the transitions the sweep recorded; never before 07:00 Chile.

    Same path and same alerts a sync would have produced
    (``sync_service.emit_deadline_alerts`` with a ``SemaforoTransition`` from the recorded
    "before" to the case's colour NOW, so a case that left rojo meanwhile is not alerted).
    The pending set is emptied in the same transaction that persists the alerts:
    a second call never emits them again. Returns the number of Alert rows created.
    """
    if now.hour < EMIT_FROM_HOUR:
        return 0
    raw = app_settings.get_text(db, PENDING_KEY, "", for_update=True) or ""
    pending = json.loads(raw) if raw else {}
    if not pending:
        db.rollback()
        return 0

    from app.services.sync_service import NotifyBudget, emit_deadline_alerts

    budget = NotifyBudget.from_settings()
    created = 0
    for case_id in sorted(pending, key=int):
        entry = pending[case_id]
        case = db.get(Case, int(case_id))
        if case is None:
            continue
        transition = SemaforoTransition(
            old_semaforo=entry.get("old"),
            new_semaforo=case.semaforo,
            old_fatal=bool(entry.get("old_fatal")),
            new_fatal=bool(case.next_deadline_fatal),
        )
        try:
            created += emit_deadline_alerts(db, case, transition, budget=budget)
        except Exception:
            logger.exception("deferred semaforo alert failed for case_id=%s", case_id)
    app_settings.set_text(db, PENDING_KEY, "{}")
    db.commit()
    logger.info("Semaforo avisos diferidos: %d causas, %d alertas", len(pending), created)
    return created
