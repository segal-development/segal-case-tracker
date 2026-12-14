"""/api/v1/admin/reconciliacion-tribunal — switch, counters and S5.3 re-prioritization (admin only)."""
from datetime import datetime, timedelta

import pytest

from app.core.security import create_access_token
from app.models.case import Case
from app.models.court import Court
from app.models.lawyer import Lawyer
from app.models.reconciliacion_respaldo import ReconciliacionConteo
from app.models.sysgal_incorporacion import SysgalIncorporacion
from app.services import app_settings

URL = "/api/v1/admin/reconciliacion-tribunal"
PRIORIZAR = f"{URL}/priorizar-incorporadas"
EMPTY = {"casos": 0, "litigantes": 0, "movimientos": 0, "dependientes": 0}


def _headers(db, rut, role):
    db.add(Lawyer(rut=rut, name=role, email=f"{role}@segal.cl", role=role))
    db.commit()
    token = create_access_token({"sub": rut}, expires_delta=timedelta(minutes=30))
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def admin(db):
    return _headers(db, "11111111-1", "admin")


def _incorporated_case(db) -> Case:
    lawyer = db.query(Lawyer).first()
    court = Court(code="C-15", name="15º Juzgado Civil de Santiago", region="RM", type="civil")
    db.add(court)
    db.flush()
    case = Case(lawyer_id=lawyer.id, court_id=court.id, rol="C-10221-2026", competencia="civil",
                last_detail_checked_at=datetime(2026, 12, 1))
    db.add(case)
    db.flush()
    db.add(SysgalIncorporacion(sysgal_causa_id=1, estado="incorporada", case_id=case.id))
    db.commit()
    return case


def test_get_defaults_to_dry_run_with_empty_counters(client, admin):
    r = client.get(URL, headers=admin)
    assert r.status_code == 200
    assert r.json() == {
        "modo": "dry_run",
        "total": {"dry_run": EMPTY, "on": EMPTY, "frenados": 0, "movimientos_retenidos": 0,
                  "movimientos_sin_verificar": 0, "movimientos_deriva": 0},
        "casos_frenados": [],
        "muestra": [],
    }


def test_get_exposes_deriva_and_a_sample_of_the_recorded_rows(client, admin, db):
    filas = {
        "movimientos": [{"id": 31, "folio": "9", "fecha": "2026-01-28"}],
        "litigantes": [{"id": 12, "participante": "DDO."}],
        "truncado": False,
    }
    db.add_all([
        ReconciliacionConteo(case_id=5, modo="dry_run", litigantes=1, movimientos=1,
                             movimientos_deriva=2, filas=filas, updated_at=datetime(2026, 12, 14, 10)),
        ReconciliacionConteo(case_id=6, modo="dry_run", movimientos_deriva=1,
                             updated_at=datetime(2026, 12, 14, 11)),  # drift only: nothing to remove
    ])
    db.commit()

    body = client.get(URL, headers=admin).json()

    assert body["total"]["movimientos_deriva"] == 3
    assert body["total"]["dry_run"] == {"casos": 1, "litigantes": 1, "movimientos": 1, "dependientes": 0}
    assert body["muestra"] == [{"case_id": 5, "modo": "dry_run", "frenado": False, **filas}]


def test_put_on_then_back_to_dry_run(client, admin, db):
    r = client.put(URL, json={"modo": "on"}, headers=admin)
    assert r.status_code == 200 and r.json() == {"modo": "on"}
    assert client.get(URL, headers=admin).json()["modo"] == "on"
    assert app_settings.get_text(db, "reconciliar_por_tribunal") == "on"
    r = client.put(URL, json={"modo": "dry_run"}, headers=admin)
    assert r.status_code == 200 and r.json() == {"modo": "dry_run"}
    assert client.get(URL, headers=admin).json()["modo"] == "dry_run"


@pytest.mark.parametrize("modo", ["ON", "si", "off", ""])
def test_put_invalid_mode_422_and_nothing_saved(client, admin, db, modo):
    r = client.put(URL, json={"modo": modo}, headers=admin)
    assert r.status_code == 422
    assert app_settings.get_text(db, "reconciliar_por_tribunal") is None
    assert client.get(URL, headers=admin).json()["modo"] == "dry_run"


def test_priorizar_incorporadas_one_shot(client, admin, db):
    case = _incorporated_case(db)
    r = client.post(PRIORIZAR, headers=admin)
    assert r.status_code == 200 and r.json() == {"priorizadas": 1, "ya_aplicada": False}
    db.expire_all()
    assert db.get(Case, case.id).last_detail_checked_at is None

    r = client.post(PRIORIZAR, headers=admin)
    assert r.status_code == 200 and r.json() == {"priorizadas": 0, "ya_aplicada": True}


@pytest.mark.parametrize("role", ["lawyer", "auditor"])
def test_non_admin_403_and_nothing_changes(client, db, role):
    h = _headers(db, "22222222-2", role)
    case = _incorporated_case(db)
    assert client.get(URL, headers=h).status_code == 403
    assert client.put(URL, json={"modo": "on"}, headers=h).status_code == 403
    assert client.post(PRIORIZAR, headers=h).status_code == 403
    db.expire_all()
    assert app_settings.get_text(db, "reconciliar_por_tribunal") is None
    assert db.get(Case, case.id).last_detail_checked_at == datetime(2026, 12, 1)
