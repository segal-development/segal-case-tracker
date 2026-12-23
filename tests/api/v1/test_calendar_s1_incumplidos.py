"""S1 end to end: the engine flag, the Agenda "Incumplidos" KPI, the escalation
alerts and the semáforo vencidos all follow the ONE rule of ``plazos_vencidos``.

Before: ``Case.plazo_fatal_incumplido`` and the Fase 0 escalation read
``status == "no_cumplido"``, which (L6) marks plazos whose escrito was filed
LATE, while the real "sin presentar" keep status active / expired / superseded.
"""

from datetime import date, datetime, timedelta

import pytest
from dateutil.relativedelta import relativedelta

from app.core.security import create_access_token
from app.models.alert import Alert
from app.models.case import Case
from app.models.case_deadline import CaseDeadline
from app.models.case_litigante import CaseLitigante
from app.models.court import Court
from app.models.lawyer import Lawyer
from app.models.movement import Movement
from app.services.deadline_engine import DeadlineEngine

TODAY = date(2026, 11, 16)
LAWYER_RUT = "11111111-1"
ADMIN_RUT = "22222222-2"
CALENDAR = "/api/v1/calendar"
SEMAFORO = "/api/v1/cases/deadlines/semaforo"
TARJETA = "/api/v1/cases/plazos-vencidos-sin-escrito"
EXC = "excepciones_8d"


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    for target in ("app.services.deadline_engine", "app.api.v1.deadlines", "app.api.v1.calendar"):
        monkeypatch.setattr(f"{target}._today_chile", lambda: TODAY)


@pytest.fixture
def world(db):
    lawyer = Lawyer(rut=LAWYER_RUT, email="a@t.cl", name="Ana Abogada", role="lawyer", is_active=True)
    admin = Lawyer(rut=ADMIN_RUT, email="c@t.cl", name="Carla Admin", role="admin", is_active=True)
    court = Court(name="12º Juzgado Civil de Santiago", code="C012", region="RM", type="civil")
    db.add_all([lawyer, admin, court])
    db.commit()
    return {"lawyer": lawyer, "admin": admin, "court": court}


def _headers(rut):
    tok = create_access_token({"sub": rut}, expires_delta=timedelta(minutes=30))
    return {"Authorization": f"Bearer {tok}"}


def _case(db, world, rol) -> Case:
    """A post-sentencia civil case defended by the firm: not gris, nothing live."""
    c = Case(
        lawyer_id=world["lawyer"].id, court_id=world["court"].id, rol=rol, competencia="civil",
        procedure="Ejecutivo", status="active", filed_at=datetime(2020, 1, 1),
    )
    db.add(c)
    db.flush()
    db.add(CaseLitigante(case_id=c.id, participante="AB.DDO", rut=LAWYER_RUT,
                         persona_type="NATURAL", nombre="Abogado", natural_key=f"ab-{rol}"))
    for when, stage, desc in (
        (TODAY - relativedelta(years=2), "Gestión", "NOTIFICACIÓN DE DEMANDA (Exitosa)"),
        (TODAY - relativedelta(months=14), "Tramitación", "Citación a oír sentencia"),
        (TODAY - relativedelta(years=1), "Tramitación", "Dicta Sentencia Definitiva"),
    ):
        db.add(Movement(case_id=c.id, stage=stage, procedure="", description=desc,
                        movement_date=datetime.combine(when, datetime.min.time())))
    db.flush()
    return c


def _row(db, case, *, late, status, verdict, **kw) -> CaseDeadline:
    due = TODAY - timedelta(days=late)
    row = CaseDeadline(case_id=case.id, deadline_type=EXC, due_date=due, is_manual=True,
                       triggered_at=due - timedelta(days=12), status=status, verdict=verdict, **kw)
    db.add(row)
    db.flush()
    return row


@pytest.fixture
def scenario(db, world):
    never_filed = _case(db, world, "C-1-2026")
    lost = _row(db, never_filed, late=10, status="active", verdict="no_cumplido")
    filed_late = _case(db, world, "C-2-2026")
    _row(db, filed_late, late=30, status="no_cumplido", verdict="fuera_de_plazo")
    too_old = _case(db, world, "C-3-2026")
    _row(db, too_old, late=61, status="expired", verdict="no_cumplido")
    clean = _case(db, world, "C-4-2026")
    # L7: a human confirmed nothing was filed. Listed (revisado) and flagged, but
    # reviewed: no forced rojo, no motivo, no escalation.
    reviewed = _case(db, world, "C-5-2026")
    confirmed = _row(db, reviewed, late=12, status="no_cumplido", verdict="no_cumplido",
                     marked_by=world["admin"].id, marked_at=datetime(2026, 11, 10))
    cases = [never_filed, filed_late, too_old, clean, reviewed]
    for c in cases:
        DeadlineEngine.recompute_case(db, c)
    db.commit()
    return {"cases": cases, "lost": lost, "never_filed": never_filed, "filed_late": filed_late,
            "reviewed": reviewed, "confirmed": confirmed}


class TestEngineFlag:
    def test_never_filed_with_status_active_sets_the_flag(self, scenario) -> None:
        assert scenario["never_filed"].plazo_fatal_incumplido is True

    def test_filed_late_with_status_no_cumplido_does_not(self, scenario) -> None:
        assert scenario["filed_late"].plazo_fatal_incumplido is False

    def test_flag_agrees_with_the_list_case_by_case(self, db, scenario) -> None:
        from app.services.plazos_vencidos import plazos_vencidos

        listed = {r.case_id for r in plazos_vencidos(db, TODAY).vencidos}
        assert {c.id for c in scenario["cases"] if c.plazo_fatal_incumplido} == listed

    def test_motivo_and_colour_follow_the_list(self, scenario) -> None:
        assert scenario["never_filed"].semaforo == "rojo"
        assert scenario["never_filed"].semaforo_motivo.startswith("Plazo fatal vencido sin escrito: ")
        assert scenario["filed_late"].semaforo_motivo is None


class TestHumanReviewedVencido:
    """L7: a human no_cumplido mark keeps the list and the flag, not the colour."""

    def test_listed_as_revisado_on_the_semaforo_and_the_tarjeta(self, client, scenario) -> None:
        sem = client.get(SEMAFORO, headers=_headers(ADMIN_RUT)).json()["vencidos"]
        tar = client.get(TARJETA, headers=_headers(ADMIN_RUT)).json()["items"]

        for items in (sem, tar):
            revisado = {i["deadline_id"]: i["revisado"] for i in items}
            assert revisado == {scenario["confirmed"].id: True, scenario["lost"].id: False}

    def test_keeps_the_flag(self, scenario) -> None:
        assert scenario["reviewed"].plazo_fatal_incumplido is True

    def test_does_not_force_rojo_nor_set_the_motivo(self, scenario) -> None:
        assert scenario["reviewed"].semaforo != "rojo"
        assert scenario["reviewed"].semaforo_motivo is None

    def test_is_not_escalated(self, db, scenario) -> None:
        escalated = {
            a.entity_id for a in db.query(Alert).filter(Alert.type == "plazo_fatal_vencido_escalado")
        }
        assert scenario["confirmed"].id not in escalated


class TestEscalationAgreesWithTheList:
    def test_escalated_plazos_are_the_unreviewed_vencidos(self, db, scenario) -> None:
        from app.services.plazos_vencidos import plazos_vencidos

        escalated = {
            a.entity_id for a in db.query(Alert).filter(Alert.type == "plazo_fatal_vencido_escalado")
        }
        unreviewed = {r.deadline_id for r in plazos_vencidos(db, TODAY).vencidos if not r.revisado}
        assert escalated == unreviewed == {scenario["lost"].id}


class TestAgendaIncumplidos:
    @pytest.mark.parametrize("rut", [ADMIN_RUT, LAWYER_RUT])
    def test_incumplidos_equals_the_flagged_cases_and_the_vencidos(
        self, client, scenario, rut
    ) -> None:
        cal = client.get(CALENDAR, headers=_headers(rut))
        sem = client.get(SEMAFORO, headers=_headers(rut))
        assert cal.status_code == 200 and sem.status_code == 200

        flagged = sum(1 for c in scenario["cases"] if c.plazo_fatal_incumplido)
        assert cal.json()["summary"]["incumplido_count"] == flagged == 2
        assert len(sem.json()["vencidos"]) == flagged
