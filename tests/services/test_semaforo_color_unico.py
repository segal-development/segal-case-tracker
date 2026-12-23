"""S5 (prioridad 1, punto 1.5): the plazo fatal wins over any other state.

A fatal plazo of the firm that is due today, or overdue without an escrito within the
last 60 days, makes the case ROJO. A manual liberación (``semaforo_override``) and a
pending patrocinio (``patrocinio_pendiente``) are tags: they never lower that colour.

Everything goes through ``DeadlineEngine.recompute_case`` (the one place the stored
``Case.semaforo`` is computed). The firm defends the debtor here, so the excepciones
plazo is its own and fatal.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest

from app.models.case import Case
from app.models.case_deadline import CaseDeadline
from app.models.case_litigante import CaseLitigante
from app.models.court import Court
from app.models.lawyer import Lawyer
from app.models.movement import Movement
from app.services.business_days import add_business_days
from app.services.deadline_engine import DeadlineEngine

#: The day the firm reported C-12350-2026 (L4).
TODAY = date(2026, 12, 23)
NEXT_BUSINESS_DAY = date(2026, 12, 24)
RUT = "11111111-1"
EXC = "excepciones_8d"
NOTIF_DESC = "NOTIFICACIÓN DE DEMANDA (Exitosa)"


@pytest.fixture
def today(monkeypatch):
    """Pin the engine's clock; returns a setter so a test can move it."""

    def _set(day: date) -> None:
        monkeypatch.setattr("app.services.deadline_engine._today_chile", lambda: day)

    _set(TODAY)
    return _set


@pytest.fixture
def case(db, today) -> Case:
    lawyer = Lawyer(rut=RUT, email="a@t.cl", name="Ana Abogada", is_active=True)
    court = Court(name="12º Juzgado Civil de Santiago", code="C012", region="RM", type="civil")
    db.add_all([lawyer, court])
    db.flush()
    c = Case(
        lawyer_id=lawyer.id, court_id=court.id, rol="C-12350-2026", competencia="civil",
        procedure="Ejecutivo", status="active", filed_at=datetime(2026, 1, 1),
    )
    db.add(c)
    db.flush()
    db.add(CaseLitigante(case_id=c.id, participante="AB.DDO", rut=RUT, persona_type="NATURAL",
                         nombre="Abogado", natural_key="ab-1"))
    db.flush()
    return c


def _notified_for_due(due: date) -> date:
    """The notification day whose 8-business-day excepciones plazo ends on ``due``
    (``due`` must be a business day: Saturday is one, Sunday is not)."""
    for back in range(1, 30):
        day = due - timedelta(days=back)
        if add_business_days(day, 8) == due:
            return day
    raise ValueError(f"no 8-business-day plazo ends on {due}")


def _notify_for_due(db, case: Case, due: date) -> None:
    """Notify the demanda so that the firm's excepciones plazo is due on ``due``."""
    notified = _notified_for_due(due)
    db.add(Movement(case_id=case.id, stage="Gestión", procedure="Resolución",
                    description=NOTIF_DESC,
                    movement_date=datetime.combine(notified, datetime.min.time())))
    db.flush()


def _liberar(case: Case, color: str) -> None:
    """A liberación applied today (after every movement, so it is not cleared)."""
    case.semaforo_override = color
    case.semaforo_override_at = datetime.combine(TODAY, datetime.min.time()) + timedelta(hours=9)
    case.semaforo_override_by = "Carla Dir"


def _exc_row(db, case: Case) -> CaseDeadline:
    return (
        db.query(CaseDeadline)
        .filter(CaseDeadline.case_id == case.id, CaseDeadline.deadline_type == EXC)
        .one()
    )


class TestFatalDueTodayIsAlwaysRojo:
    def test_due_today_is_rojo(self, db, case) -> None:
        _notify_for_due(db, case, TODAY)
        DeadlineEngine.recompute_case(db, case)
        assert _exc_row(db, case).due_date == TODAY
        assert case.semaforo == "rojo"

    @pytest.mark.parametrize("override", ["verde", "amarillo"])
    def test_a_liberacion_does_not_lower_it(self, db, case, override) -> None:
        _notify_for_due(db, case, TODAY)
        _liberar(case, override)
        DeadlineEngine.recompute_case(db, case)
        assert case.semaforo == "rojo"
        # The liberación stays recorded as a tag; it just does not paint the case.
        assert case.semaforo_override == override

    def test_patrocinio_pendiente_does_not_lower_it(self, db, case) -> None:
        case.patrocinio_pendiente = True
        _notify_for_due(db, case, TODAY)
        DeadlineEngine.recompute_case(db, case)
        assert case.semaforo == "rojo"
        assert case.patrocinio_pendiente is True

    def test_patrocinio_pendiente_and_a_liberacion_together(self, db, case) -> None:
        case.patrocinio_pendiente = True
        _notify_for_due(db, case, TODAY)
        _liberar(case, "verde")
        DeadlineEngine.recompute_case(db, case)
        assert case.semaforo == "rojo"


class TestOverdueFatalWithin60DaysIsAlwaysRojo:
    def test_overdue_without_escrito_is_rojo_even_with_a_liberacion(self, db, case) -> None:
        _notify_for_due(db, case, TODAY - timedelta(days=11))
        _liberar(case, "verde")
        DeadlineEngine.recompute_case(db, case)
        row = _exc_row(db, case)
        assert row.due_date < TODAY and row.verdict == "no_cumplido"
        assert case.semaforo == "rojo"

    def test_60_days_overdue_still_wins_over_a_liberacion(self, db, case) -> None:
        _notify_for_due(db, case, TODAY - timedelta(days=60))
        _liberar(case, "amarillo")
        DeadlineEngine.recompute_case(db, case)
        assert case.semaforo == "rojo"

    def test_61_days_overdue_leaves_the_liberacion_in_charge(self, db, case) -> None:
        _notify_for_due(db, case, TODAY - timedelta(days=61))
        _liberar(case, "verde")
        DeadlineEngine.recompute_case(db, case)
        assert case.semaforo == "verde"

    def test_overdue_with_an_escrito_leaves_the_liberacion_in_charge(self, db, case) -> None:
        due = TODAY - timedelta(days=11)
        _notify_for_due(db, case, due)
        # The sync recomputes while the case is still notified, as in production; the
        # escrito arrives afterwards (a case first seen after it presented has no row).
        DeadlineEngine.recompute_case(db, case)
        db.add(Movement(case_id=case.id, stage="Excepciones", procedure="Escrito",
                        description="Opone excepciones",
                        movement_date=datetime.combine(due - timedelta(days=1), datetime.min.time())))
        db.flush()
        _liberar(case, "verde")
        DeadlineEngine.recompute_case(db, case)
        assert _exc_row(db, case).verdict == "cumplido"
        assert case.semaforo == "verde"


class TestL4C12350:
    """L4: stored semaforo='amarillo', motivo/override None, patrocinio_pendiente,
    next_deadline_at=2026-12-24 (next business day), read on 2026-12-23."""

    def test_threshold_is_not_the_cause_next_business_day_is_rojo(self, db, case) -> None:
        case.patrocinio_pendiente = True
        _notify_for_due(db, case, NEXT_BUSINESS_DAY)
        DeadlineEngine.recompute_case(db, case)
        assert case.next_deadline_at == NEXT_BUSINESS_DAY
        assert case.next_deadline_fatal is True
        assert case.semaforo == "rojo"

    def test_the_l4_row_is_the_colour_of_the_previous_day(self, db, case, today) -> None:
        case.patrocinio_pendiente = True
        _notify_for_due(db, case, NEXT_BUSINESS_DAY)

        today(TODAY - timedelta(days=1))
        DeadlineEngine.recompute_case(db, case)
        # Exactly the production row: the colour is a snapshot of the last recompute.
        assert (case.semaforo, case.semaforo_motivo, case.semaforo_override) == ("amarillo", None, None)
        assert case.next_deadline_at == NEXT_BUSINESS_DAY

        today(TODAY)
        DeadlineEngine.recompute_case(db, case)
        assert case.semaforo == "rojo"

    def test_on_the_due_day_a_stale_liberacion_cannot_keep_it_amarillo(self, db, case, today) -> None:
        case.patrocinio_pendiente = True
        _notify_for_due(db, case, NEXT_BUSINESS_DAY)
        _liberar(case, "amarillo")
        today(NEXT_BUSINESS_DAY)
        DeadlineEngine.recompute_case(db, case)
        assert case.semaforo == "rojo"
