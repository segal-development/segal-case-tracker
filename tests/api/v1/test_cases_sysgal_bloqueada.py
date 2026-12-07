"""S9: sysgal_bloqueada / sysgal_motivo_bloqueo on the case list items and the case detail."""

from datetime import datetime

import pytest
from sqlalchemy import event

from app.api.deps import get_current_lawyer
from app.main import app
from app.models.case import Case
from app.models.court import Court
from app.models.lawyer import Lawyer
from app.models.sysgal_causa import SysgalCausa


@pytest.fixture
def lawyer(db):
    obj = Lawyer(rut="11111111-1", name="Lawyer BQ", role="lawyer")
    db.add(obj)
    db.commit()
    db.refresh(obj)
    return obj


@pytest.fixture
def court(db):
    obj = Court(code="T1-BQ", name="Juzgado BQ", region="RM", type="civil")
    db.add(obj)
    db.commit()
    db.refresh(obj)
    return obj


@pytest.fixture
def authed_client(client, lawyer):
    async def _mock():
        return {"sub": str(lawyer.id)}

    app.dependency_overrides[get_current_lawyer] = _mock
    yield client


def _case(db, owner, court, rol) -> Case:
    obj = Case(lawyer_id=owner.id, court_id=court.id, rol=rol, status="active", competencia="civil",
               created_at=datetime.utcnow(), updated_at=datetime.utcnow())
    db.add(obj)
    db.commit()
    db.refresh(obj)
    return obj


def _causa(db, sid, case, *, bloqueada=False, motivo=None, eliminada=False, updated=datetime(2026, 12, 1)):
    db.add(SysgalCausa(sysgal_id=sid, rol=case.rol, rol_norm=case.rol, tribunal="Juzgado BQ",
                       estado="bloqueada" if bloqueada else "activa", bloqueada=bloqueada,
                       motivo_bloqueo=motivo, eliminada=eliminada, case_id=case.id,
                       sysgal_updated_at=updated))
    db.commit()


def _items(client):
    return {r["id"]: r for r in client.get("/api/v1/cases").json()["items"]}


def _flags(row):
    return row["sysgal_bloqueada"], row["sysgal_motivo_bloqueo"]


def test_list_and_detail_expose_the_block(authed_client, db, lawyer, court):
    blocked = _case(db, lawyer, court, "C-1-2026")
    live = _case(db, lawyer, court, "C-2-2026")
    plain = _case(db, lawyer, court, "C-3-2026")
    _causa(db, 1, blocked, bloqueada=True, motivo="MOROSIDAD")
    _causa(db, 2, live)

    items = _items(authed_client)

    assert _flags(items[blocked.id]) == (True, "MOROSIDAD")
    assert _flags(items[live.id]) == (False, None)
    assert _flags(items[plain.id]) == (False, None)
    for case, expected in ((blocked, (True, "MOROSIDAD")), (live, (False, None)), (plain, (False, None))):
        assert _flags(authed_client.get(f"/api/v1/cases/{case.id}").json()["case"]) == expected


def test_any_blocked_causa_marks_the_case_with_its_motivo(authed_client, db, lawyer, court):
    case = _case(db, lawyer, court, "C-1-2026")
    _causa(db, 1, case, updated=datetime(2026, 12, 5))
    _causa(db, 2, case, bloqueada=True, motivo="OTRO", updated=datetime(2026, 12, 1))

    assert _flags(_items(authed_client)[case.id]) == (True, "OTRO")
    assert _flags(authed_client.get(f"/api/v1/cases/{case.id}").json()["case"]) == (True, "OTRO")


def test_blocked_without_motivo(authed_client, db, lawyer, court):
    case = _case(db, lawyer, court, "C-1-2026")
    _causa(db, 1, case, bloqueada=True, motivo=None)

    assert _flags(_items(authed_client)[case.id]) == (True, None)


def test_eliminada_blocked_causa_is_ignored(authed_client, db, lawyer, court):
    case = _case(db, lawyer, court, "C-1-2026")
    _causa(db, 1, case, bloqueada=True, motivo="MOROSIDAD", eliminada=True)

    assert _flags(_items(authed_client)[case.id]) == (False, None)


def test_list_reads_the_blocks_in_one_query_per_page(authed_client, db, lawyer, court):
    def sysgal_statements(n_cases):
        for i in range(n_cases):
            case = _case(db, lawyer, court, f"C-{100 * n_cases + i}-2026")
            _causa(db, 100 * n_cases + i, case, bloqueada=True, motivo="MOROSIDAD")
        seen = []
        hook = lambda conn, cur, stmt, *a: seen.append(stmt)  # noqa: E731
        engine = db.get_bind()
        event.listen(engine, "before_cursor_execute", hook)
        try:
            assert authed_client.get("/api/v1/cases").status_code == 200
        finally:
            event.remove(engine, "before_cursor_execute", hook)
        return sum("sysgal_causas" in s for s in seen)

    assert sysgal_statements(1) == sysgal_statements(6)
