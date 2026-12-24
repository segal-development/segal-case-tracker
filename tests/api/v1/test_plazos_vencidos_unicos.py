"""S1: the semáforo and the tarjeta list the SAME vencidos (same deadline_ids).

L6 (prod reconciliation 23/12): the semáforo showed 23 (19 never filed + 4 filed
late) and the tarjeta 14 (filtered on status ``no_cumplido``, which marks the
LATE filings), with only 4 in common. Both now read
``app.services.plazos_vencidos``.
"""

from datetime import date, datetime, timedelta

import pytest

from app.core.security import create_access_token
from app.models.case import Case
from app.models.case_deadline import CaseDeadline
from app.models.case_litigante import CaseLitigante
from app.models.court import Court
from app.models.lawyer import Lawyer

TODAY = date(2026, 11, 16)
SEMAFORO = "/api/v1/cases/deadlines/semaforo"
TARJETA = "/api/v1/cases/plazos-vencidos-sin-escrito"
ADMIN_RUT = "22222222-2"
ANA_RUT = "16021492-9"
EXC = "excepciones_8d"


def _headers(rut: str) -> dict:
    tok = create_access_token({"sub": rut}, expires_delta=timedelta(minutes=30))
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    monkeypatch.setattr("app.api.v1.deadlines._today_chile", lambda: TODAY)
    monkeypatch.setattr("app.services.deadline_engine._today_chile", lambda: TODAY)


@pytest.fixture
def world(db):
    ana = Lawyer(rut=ANA_RUT, name="Ana Pérez", email="ana@segal.cl", role="lawyer", is_active=True)
    otro = Lawyer(rut="33333333-3", name="Otro Abogado", email="o@segal.cl", role="lawyer", is_active=True)
    admin = Lawyer(rut=ADMIN_RUT, name="Carla Lavín", email="c@segal.cl", role="admin", is_active=True)
    court = Court(code="PVU-1", name="1º Juzgado Civil", region="RM", type="civil")
    db.add_all([ana, otro, admin, court])
    db.commit()
    return {"ana": ana, "otro": otro, "admin": admin, "court": court}


def _case(db, world, rol, owner="ana", **kw):
    case = Case(
        lawyer_id=world[owner].id, court_id=world["court"].id, rol=rol,
        competencia="civil", plaintiff="Banco X", defendant="Deudor",
        status=kw.pop("status", "active"), **kw,
    )
    db.add(case)
    db.commit()
    return case


def _row(db, case, *, late, status, verdict, dtype=EXC, **kw):
    due = TODAY - timedelta(days=late)
    row = CaseDeadline(
        case_id=case.id, deadline_type=dtype, due_date=due,
        triggered_at=due - timedelta(days=12), status=status, verdict=verdict, **kw,
    )
    db.add(row)
    db.commit()
    return row


@pytest.fixture
def l6(db, world):
    """Every L6 shape, plus the filters the two lists used to disagree on."""
    pending = [
        _row(db, _case(db, world, "C-1-2026"), late=3, status="active", verdict="no_cumplido"),
        _row(db, _case(db, world, "C-2-2026"), late=12, status="expired", verdict="no_cumplido"),
        _row(db, _case(db, world, "C-3-2026"), late=28, status="superseded", verdict="no_cumplido"),
        _row(db, _case(db, world, "C-4-2026"), late=60, status="expired", verdict="no_cumplido"),
        _row(
            db, _case(db, world, "C-5-2026"), late=9, status="no_cumplido", verdict="no_cumplido",
            marked_by=world["admin"].id, marked_at=datetime(2026, 11, 10),
        ),
    ]
    # Superseded with an active successor of the same plazo: counted once.
    chain = _case(db, world, "C-6-2026")
    _row(db, chain, late=30, status="superseded", verdict="no_cumplido")
    pending.append(_row(db, chain, late=4, status="active", verdict="no_cumplido"))
    # The same case stored under a second lawyer: collapsed to the oldest row.
    _row(db, _case(db, world, "C-1-2026", owner="otro"), late=3, status="active", verdict="no_cumplido")

    late_filed = [
        _row(db, _case(db, world, "C-10-2026"), late=32, status="no_cumplido", verdict="fuera_de_plazo"),
        _row(db, _case(db, world, "C-11-2026"), late=5, status="superseded", verdict="fuera_de_plazo"),
    ]
    # Never pending, never history.
    _row(db, _case(db, world, "C-20-2026"), late=61, status="expired", verdict="no_cumplido")
    _row(db, _case(db, world, "C-21-2026"), late=622, status="no_cumplido", verdict="fuera_de_plazo")
    _row(
        db, _case(db, world, "C-22-2026"), late=9, status="cumplido", verdict="no_cumplido",
        marked_by=world["admin"].id, marked_at=datetime(2026, 11, 10),
    )
    _row(db, _case(db, world, "C-23-2026"), late=9, status="no_cumplido", verdict=None)
    _row(db, _case(db, world, "C-24-2026", status="archived"), late=9, status="expired", verdict="no_cumplido")
    _row(db, _case(db, world, "C-25-2026", procedural_state="terminada"), late=9,
         status="expired", verdict="no_cumplido")
    theirs = _case(db, world, "C-26-2026")
    db.add(CaseLitigante(
        case_id=theirs.id, participante="AB.DTE", rut=ANA_RUT,
        persona_type="NATURAL", nombre="Ana", natural_key="k-pvu-1",
    ))
    db.commit()
    _row(db, theirs, late=9, status="expired", verdict="no_cumplido")
    return {"pending": pending, "late_filed": late_filed}


def _get(client, url, rut=ADMIN_RUT):
    resp = client.get(url, headers=_headers(rut))
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_semaforo_vencidos_are_exactly_the_never_filed(client, l6) -> None:
    body = _get(client, SEMAFORO)

    assert sorted(r["deadline_id"] for r in body["vencidos"]) == sorted(r.id for r in l6["pending"])
    assert {r["verdict"] for r in body["vencidos"]} == {"no_cumplido"}
    assert body["expired_window_days"] == 60


def test_semaforo_carries_late_filings_apart(client, l6) -> None:
    body = _get(client, SEMAFORO)

    assert sorted(r["deadline_id"] for r in body["fuera_de_plazo"]) == sorted(
        r.id for r in l6["late_filed"]
    )
    assert {r["verdict"] for r in body["fuera_de_plazo"]} == {"fuera_de_plazo"}


def test_tarjeta_lists_exactly_the_semaforo_vencidos_in_the_same_order(client, l6) -> None:
    semaforo = [r["deadline_id"] for r in _get(client, SEMAFORO)["vencidos"]]
    tarjeta = _get(client, TARJETA)

    assert [i["deadline_id"] for i in tarjeta["items"]] == semaforo
    assert tarjeta["total"] == len(semaforo) == len(l6["pending"])


def test_tarjeta_keeps_its_item_shape(client, db, world) -> None:
    case = _case(db, world, "C-7-2026")
    row = _row(db, case, late=28, status="expired", verdict="no_cumplido")

    body = _get(client, TARJETA)

    assert body == {"total": 1, "items": [{
        "case_id": case.id, "rol": "C-7-2026", "tribunal": "1º Juzgado Civil",
        "abogado": "Ana Pérez", "deadline_id": row.id, "tipo": EXC,
        "tipo_label": "Plazo para oponer excepciones", "due_date": "2026-10-19",
        "dias_desde": 28, "enrojece": True, "revisado": False,
    }]}


def test_lapsed_poder_is_on_both_lists_apelacion_on_neither(client, db, world) -> None:
    """Marcelo 23/12: acreditar_poder_3d is fatal; a lapse without escrito is lost."""
    from app.models.movement import Movement

    case = _case(db, world, "C-30-2026")
    filing, trigger = (
        Movement(case_id=case.id, stage="Excepciones", procedure=proc, description=desc,
                 movement_date=datetime.combine(TODAY - timedelta(days=late), datetime.min.time()))
        for late, proc, desc in ((40, "Escrito", "Opone excepciones"),
                                 (25, "Resolución", "Previo a proveer, acredite poder"))
    )
    db.add_all([filing, trigger])
    db.commit()
    poder = _row(db, case, late=20, status="expired", verdict="no_cumplido",
                 dtype="acreditar_poder_3d", source_movement_id=trigger.id)
    _row(db, _case(db, world, "C-31-2026"), late=20, status="expired", verdict="no_cumplido",
         dtype="apelacion_5d")

    semaforo = [r["deadline_id"] for r in _get(client, SEMAFORO)["vencidos"]]
    tarjeta = [i["deadline_id"] for i in _get(client, TARJETA)["items"]]

    assert semaforo == tarjeta == [poder.id]


def test_lawyer_semaforo_is_scoped_to_own_cases(client, db, world) -> None:
    mine = _row(db, _case(db, world, "C-8-2026"), late=5, status="expired", verdict="no_cumplido")
    _row(db, _case(db, world, "C-9-2026", owner="otro"), late=5, status="expired", verdict="no_cumplido")

    body = _get(client, SEMAFORO, rut=ANA_RUT)

    assert [r["deadline_id"] for r in body["vencidos"]] == [mine.id]
