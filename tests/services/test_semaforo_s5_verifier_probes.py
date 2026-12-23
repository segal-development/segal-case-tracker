"""Independent-verifier probes for S5 (prioridad 1, punto 1.5), kept as regression tests.

The plazo fatal wins over any other state; the nightly sweep keeps the stored colour of
the day without losing the semaforo_rojo transition; a liberación is a tag only.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from unittest.mock import patch

import pytest

from app.core.security import create_access_token
from app.models.alert import Alert
from app.models.case import Case
from app.models.case_deadline import CaseDeadline
from app.models.case_litigante import CaseLitigante
from app.models.court import Court
from app.models.lawyer import Lawyer
from app.models.movement import Movement
from app.services import app_settings, semaforo_recompute
from app.services.business_days import add_business_days
from app.services.deadline_engine import DeadlineEngine
from app.services.semaforo_recompute import LAST_DAY_KEY, emit_pending_alerts, run_daily_recompute
from app.services.sync_service import _maybe_recompute_deadlines

TODAY = date(2026, 12, 23)
DUE = date(2026, 12, 24)
RUT = "11111111-1"
ADMIN_RUT = "16021492-9"
LAWYER_RUT = RUT
NOTIF = "NOTIFICACIÓN DE DEMANDA (Exitosa)"
DISPATCH = "app.services.notification_service.NotificationService.notify_deadline_alert"


@pytest.fixture
def engine_today(monkeypatch):
    def _set(day: date) -> None:
        monkeypatch.setattr("app.services.deadline_engine._today_chile", lambda: day)

    _set(TODAY)
    return _set


@pytest.fixture
def make_case(db, engine_today):
    lawyer = Lawyer(rut=RUT, email="a@t.cl", name="Ana", is_active=True)
    admin = Lawyer(rut=ADMIN_RUT, email="c@t.cl", name="Carla Dir", role="admin", is_active=True)
    court = Court(name="Juzgado", code="C1", region="RM", type="civil")
    db.add_all([lawyer, admin, court])
    db.flush()

    def make(rol: str, *, due: date | None = DUE, status: str = "active", **kw) -> Case:
        kw.setdefault("last_detail_checked_at", datetime(2026, 12, 1))
        c = Case(lawyer_id=lawyer.id, court_id=court.id, rol=rol, competencia="civil",
                 procedure="Ejecutivo", status=status, filed_at=datetime(2026, 1, 1), **kw)
        db.add(c)
        db.flush()
        db.add(CaseLitigante(case_id=c.id, participante="AB.DDO", rut=RUT,
                             persona_type="NATURAL", nombre="Ab", natural_key=f"k{rol}"))
        if due is not None:
            notified = next(due - timedelta(days=b) for b in range(1, 30)
                            if add_business_days(due - timedelta(days=b), 8) == due)
            db.add(Movement(case_id=c.id, stage="Gestión", procedure="Resolución",
                            description=NOTIF,
                            movement_date=datetime.combine(notified, datetime.min.time())))
        db.flush()
        return c

    return make


def _liberar(case: Case, color: str, day: date = TODAY) -> None:
    case.semaforo_override = color
    case.semaforo_override_at = datetime.combine(day, datetime.min.time()) + timedelta(hours=9)
    case.semaforo_override_by = "Carla Dir"


def _rojo_alerts(db, case_id: int) -> int:
    return db.query(Alert).filter(Alert.case_id == case_id, Alert.type == "semaforo_rojo").count()


# --- the floor ------------------------------------------------------------------------------


@pytest.mark.parametrize(("days_overdue", "color"), [(11, "rojo"), (65, "verde")])
def test_overdue_excepciones_with_verde_liberacion(db, make_case, days_overdue, color) -> None:
    case = make_case("C-1-2026", due=TODAY - timedelta(days=days_overdue))
    _liberar(case, "verde")
    DeadlineEngine.recompute_case(db, case)
    assert case.semaforo == color
    assert case.semaforo_override == "verde"


def test_the_floor_names_the_lost_plazo(db, make_case) -> None:
    case = make_case("C-1-2026", due=TODAY - timedelta(days=11))
    _liberar(case, "verde")
    DeadlineEngine.recompute_case(db, case)
    assert case.semaforo == "rojo"
    assert case.semaforo_motivo is not None
    assert case.semaforo_motivo.startswith("Plazo fatal vencido sin escrito: ")


def test_apelacion_due_today_never_floors(db, make_case) -> None:
    case = make_case("C-1-2026", due=None)
    db.add(CaseDeadline(case_id=case.id, deadline_type="apelacion_5d", due_date=TODAY,
                        triggered_at=TODAY - timedelta(days=12), status="active"))
    db.flush()
    _liberar(case, "verde")
    DeadlineEngine.recompute_case(db, case)
    assert case.semaforo == "verde"


def test_gris_is_excluded(db, make_case) -> None:
    case = make_case("C-1-2026", due=TODAY)
    db.add(Movement(case_id=case.id, stage="Terminada", procedure="Resolución",
                    description="Archivo de los antecedentes",
                    movement_date=datetime.combine(TODAY - timedelta(days=1), datetime.min.time())))
    db.flush()
    with patch("app.services.deadline_engine.DeadlineEngine._compute_semaforo_state",
               return_value=("gris", False)):
        DeadlineEngine.recompute_case(db, case)
    assert case.semaforo == "gris"


def test_expired_rows_do_not_move_next_deadline_at(db, make_case) -> None:
    case = make_case("C-1-2026", due=TODAY - timedelta(days=11))
    DeadlineEngine.recompute_case(db, case)
    row = db.query(CaseDeadline).filter_by(case_id=case.id, deadline_type="excepciones_8d").one()
    assert row.status == "expired"
    assert case.next_deadline_at is None


# --- the nightly sweep ---------------------------------------------------------------------


def test_active_selection(db, make_case, engine_today) -> None:
    active = make_case("C-1-2026")
    archived = make_case("C-2-2026", status="archived")
    never_detailed = make_case("C-3-2026", last_detail_checked_at=None)
    db.commit()
    assert semaforo_recompute.candidate_case_ids(db, active_only=True) == [active.id]
    assert archived.id in semaforo_recompute.candidate_case_ids(db)
    assert never_detailed.id not in semaforo_recompute.candidate_case_ids(db)


def test_marker_is_set_only_after_success(db, make_case, engine_today, monkeypatch) -> None:
    make_case("C-1-2026")
    db.commit()

    def _boom(*_a, **_k):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(DeadlineEngine, "recompute_case", _boom)
    with pytest.raises(RuntimeError):
        run_daily_recompute(db, today=DUE)
    assert app_settings.get_text(db, LAST_DAY_KEY) != DUE.isoformat()

    monkeypatch.undo()
    engine_today(DUE)
    assert run_daily_recompute(db, today=DUE) is not None
    assert app_settings.get_text(db, LAST_DAY_KEY) == DUE.isoformat()


def test_sweep_then_sync_emits_semaforo_rojo_once(db, make_case, engine_today) -> None:
    case = make_case("C-12350-2026", patrocinio_pendiente=True)
    engine_today(DUE - timedelta(days=2))
    DeadlineEngine.recompute_case(db, case)
    db.commit()
    assert case.semaforo == "amarillo"

    engine_today(DUE)
    with patch(DISPATCH) as dispatch:
        # 04:00: the sweep turns it rojo and tells nobody.
        run_daily_recompute(db, today=DUE)
        assert emit_pending_alerts(db, now=datetime(2026, 12, 24, 4, 0)) == 0
        assert _rojo_alerts(db, case.id) == 0
        assert dispatch.call_count == 0

        # 05:30: a sync recomputes it: already rojo, so no transition of its own.
        _maybe_recompute_deadlines(db, db.get(Case, case.id))
        db.commit()
        assert _rojo_alerts(db, case.id) == 0

        # 07:00 and later: the deferred transition goes out exactly once.
        assert emit_pending_alerts(db, now=datetime(2026, 12, 24, 7, 0)) >= 1
        assert emit_pending_alerts(db, now=datetime(2026, 12, 24, 9, 0)) == 0
    assert _rojo_alerts(db, case.id) == 1
    assert dispatch.call_count == 1


# --- liberación approval -------------------------------------------------------------------


def test_liberacion_approval_cannot_lower_a_fatal_due_today(client, db, make_case) -> None:
    case = make_case("C-1-2026", due=TODAY)
    DeadlineEngine.recompute_case(db, case)
    db.commit()
    assert case.semaforo == "rojo"

    def h(rut):
        return {"Authorization": "Bearer " + create_access_token({"sub": rut})}

    lib = client.post("/api/v1/liberaciones", headers=h(LAWYER_RUT),
                      json={"case_id": case.id, "target_semaforo": "verde", "motivo": "negociación"})
    assert lib.status_code == 201, lib.text
    r = client.post(f"/api/v1/liberaciones/{lib.json()['id']}/aprobar", headers=h(ADMIN_RUT))
    assert r.status_code == 200 and r.json()["estado"] == "aplicado"

    db.expire_all()
    stored = db.get(Case, case.id)
    assert stored.semaforo == "rojo"
    assert stored.semaforo_override == "verde"
