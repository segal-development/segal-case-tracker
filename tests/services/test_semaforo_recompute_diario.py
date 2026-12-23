"""S5: the stored ``Case.semaforo`` is a function of the day, so it is recomputed every day.

The colour only changed when a case synced; a case that did not sync kept the previous
day's colour (L4: C-12350-2026 stayed amarillo on the day before its plazo). The daily
sweep recomputes every active civil case with the engine alone (no PJUD), in batches
committed one by one, at most once per Chile day.
"""

from __future__ import annotations

import logging
import socket
from datetime import date, datetime, timedelta

import pytest

from app.models.case import Case
from app.models.case_litigante import CaseLitigante
from app.models.court import Court
from app.models.lawyer import Lawyer
from app.models.movement import Movement
from app.services.business_days import add_business_days
from app.services.deadline_engine import DeadlineEngine
from app.services.semaforo_recompute import run_daily_recompute

DUE = date(2026, 12, 24)
DAY_BEFORE = date(2026, 12, 23)
RUT = "11111111-1"


@pytest.fixture
def engine_today(monkeypatch):
    def _set(day: date) -> None:
        monkeypatch.setattr("app.services.deadline_engine._today_chile", lambda: day)

    return _set


@pytest.fixture
def world(db):
    lawyer = Lawyer(rut=RUT, email="a@t.cl", name="Ana", is_active=True)
    court = Court(name="Juzgado", code="C1", region="RM", type="civil")
    db.add_all([lawyer, court])
    db.flush()

    def make(rol: str, *, status: str = "active", due: date = DUE) -> Case:
        c = Case(lawyer_id=lawyer.id, court_id=court.id, rol=rol, competencia="civil",
                 procedure="Ejecutivo", status=status, filed_at=datetime(2026, 1, 1),
                 last_detail_checked_at=datetime(2026, 12, 1), patrocinio_pendiente=True)
        db.add(c)
        db.flush()
        db.add(CaseLitigante(case_id=c.id, participante="AB.DDO", rut=RUT,
                             persona_type="NATURAL", nombre="Ab", natural_key=f"k{rol}"))
        notified = next(due - timedelta(days=b) for b in range(1, 30)
                        if add_business_days(due - timedelta(days=b), 8) == due)
        db.add(Movement(case_id=c.id, stage="Gestión", procedure="Resolución",
                        description="NOTIFICACIÓN DE DEMANDA (Exitosa)",
                        movement_date=datetime.combine(notified, datetime.min.time())))
        db.flush()
        return c

    return make


def _stale(db, engine_today, cases) -> None:
    """The last sync ran two days before the due date: the cases are stored amarillo."""
    engine_today(DUE - timedelta(days=2))
    for c in cases:
        DeadlineEngine.recompute_case(db, c)
    db.commit()
    assert {c.semaforo for c in cases} == {"amarillo"}


def test_stale_amarillo_turns_rojo_on_the_due_day(db, world, engine_today) -> None:
    case = world("C-12350-2026")
    _stale(db, engine_today, [case])

    engine_today(DUE)
    stats = run_daily_recompute(db, today=DUE)

    db.expire_all()
    assert db.get(Case, case.id).semaforo == "rojo"
    assert stats == {"total": 1, "changed": 1}


def test_the_sweep_never_reaches_the_pjud(db, world, engine_today, monkeypatch) -> None:
    case = world("C-1-2026")
    _stale(db, engine_today, [case])

    def _no_network(*_a, **_k):
        raise AssertionError("the daily recompute must not open a network connection")

    monkeypatch.setattr(socket.socket, "connect", _no_network)
    monkeypatch.setattr(socket, "create_connection", _no_network)
    monkeypatch.setattr("app.services.pjud_session.PJUDSession.__init__", _no_network)
    monkeypatch.setattr("app.services.sync_service.SyncService.__init__", _no_network)

    engine_today(DUE)
    run_daily_recompute(db, today=DUE)
    db.expire_all()
    assert db.get(Case, case.id).semaforo == "rojo"


def test_runs_at_most_once_per_day(db, world, engine_today, monkeypatch) -> None:
    world("C-1-2026")
    db.commit()
    calls: list[int] = []
    real = DeadlineEngine.recompute_case.__func__

    def _spy(cls, db_, case, **kw):
        calls.append(case.id)
        return real(cls, db_, case, **kw)

    monkeypatch.setattr(DeadlineEngine, "recompute_case", classmethod(_spy))
    engine_today(DAY_BEFORE)

    assert run_daily_recompute(db, today=DAY_BEFORE) == {"total": 1, "changed": 1}
    assert run_daily_recompute(db, today=DAY_BEFORE) is None
    assert len(calls) == 1

    engine_today(DUE)
    assert run_daily_recompute(db, today=DUE) is not None
    assert len(calls) == 2


def test_is_idempotent_within_a_day_s_colours(db, world, engine_today) -> None:
    case = world("C-1-2026")
    _stale(db, engine_today, [case])
    engine_today(DUE)
    run_daily_recompute(db, today=DUE)
    # A forced second pass on the same day finds nothing to change.
    assert run_daily_recompute(db, today=DUE, force=True) == {"total": 1, "changed": 0}


def test_commits_once_per_batch(db, world, engine_today, monkeypatch) -> None:
    cases = [world(f"C-{n}-2026") for n in range(1, 4)]
    _stale(db, engine_today, cases)
    commits: list[int] = []
    real_commit = db.commit
    monkeypatch.setattr(db, "commit", lambda: (commits.append(1), real_commit())[1])

    engine_today(DUE)
    stats = run_daily_recompute(db, today=DUE, batch_size=2)

    assert stats == {"total": 3, "changed": 3}
    # Two batches (2 + 1 cases), then the day marker.
    assert len(commits) == 3


def test_only_active_cases_are_swept(db, world, engine_today) -> None:
    active = world("C-1-2026")
    archived = world("C-2-2026", status="archived")
    _stale(db, engine_today, [active, archived])

    engine_today(DUE)
    stats = run_daily_recompute(db, today=DUE)

    db.expire_all()
    assert stats["total"] == 1
    assert db.get(Case, archived.id).semaforo == "amarillo"


def test_logs_the_counts(db, world, engine_today, caplog) -> None:
    case = world("C-1-2026")
    _stale(db, engine_today, [case])
    engine_today(DUE)
    with caplog.at_level(logging.INFO, logger="app.services.semaforo_recompute"):
        run_daily_recompute(db, today=DUE)
    assert "Semaforo recompute diario 2026-12-24: 1 causas recalculadas, 1 cambian de color" in caplog.text
