"""`nueva` flag of GET /api/v1/publico/demandas/{token} items (S14.4, cache contract)."""
import hashlib
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import event

from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import DemandaPublica
from app.models.public_link_token import PublicLinkToken
from tests.conftest import engine

BASE = "/api/v1/publico/demandas/"
TOKEN = "tok-secret-value-for-tests"
CREADA = datetime(2026, 11, 30, 10, 0)


@pytest.fixture(autouse=True)
def _link(db):
    db.add(PublicLinkToken(purpose="demandas_publicas", token_hash=hashlib.sha256(TOKEN.encode()).hexdigest()))
    db.commit()


def _busq(db, creada=CREADA):
    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["1"], estado="lista", creada_at=creada)
    db.add(b)
    db.commit()
    return b


def _dem(db, rol, encontrada, b=None):
    d = DemandaPublica(
        rol=rol, tribunal="T", caratulado="A / B", fecha_ingreso=date(2026, 11, 1), litigantes=[],
        encontrada_at=encontrada,
    )
    db.add(d)
    db.flush()
    if b is not None:
        db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=d.id))
    db.commit()
    return d


def _nuevas(client, query=""):
    r = client.get(BASE + TOKEN + query)
    assert r.status_code == 200
    return {i["rol"]: i["nueva"] for i in r.json()["items"]}


def test_true_only_when_found_by_that_search(client, db):
    b = _busq(db)
    _dem(db, "C-1-2026", CREADA + timedelta(minutes=3), b)  # stored by this search
    _dem(db, "C-2-2026", CREADA, b)  # same instant counts (>=)
    _dem(db, "C-3-2026", CREADA - timedelta(days=2), b)  # found by an earlier search, only linked
    assert _nuevas(client, f"?busqueda_id={b.id}") == {"C-1-2026": True, "C-2-2026": True, "C-3-2026": False}


def test_without_busqueda_id_it_is_false(client, db):
    b = _busq(db)
    _dem(db, "C-1-2026", CREADA + timedelta(minutes=3), b)
    assert _nuevas(client) == {"C-1-2026": False}


def test_unknown_busqueda_id_is_false_for_every_item(client, db):
    b = _busq(db)
    _dem(db, "C-1-2026", CREADA + timedelta(minutes=3), b)
    assert _nuevas(client, "?busqueda_id=999") == {}


def test_no_extra_query_per_item(client, db):
    b = _busq(db)
    _dem(db, "C-0-2026", CREADA + timedelta(minutes=1), b)
    seen: list[str] = []

    def spy(conn, cursor, statement, *a):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", spy)
    try:
        client.get(BASE + TOKEN + f"?busqueda_id={b.id}")
        few = len(seen)
        for i in range(1, 6):
            _dem(db, f"C-{i}-2026", CREADA + timedelta(minutes=1), b)
        seen.clear()
        client.get(BASE + TOKEN + f"?busqueda_id={b.id}")
        many = len(seen)
    finally:
        event.remove(engine, "before_cursor_execute", spy)
    assert few == many
