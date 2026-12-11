"""GET /api/v1/publico/demandas/{token}/export (S16) + ``iniciada_at`` on the busqueda (S15)."""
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
INVALID = {"detail": "Link no válido."}


@pytest.fixture
def link(db):
    row = PublicLinkToken(purpose="demandas_publicas", token_hash=hashlib.sha256(TOKEN.encode()).hexdigest())
    db.add(row)
    db.commit()
    return row


def _busq(db, estado="lista"):
    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["1"], estado=estado, creada_at=CREADA)
    db.add(b)
    db.commit()
    return b


def _dem(db, rol, b=None, fecha=date(2026, 11, 1), encontrada=None, texto="texto", tribunal="T"):
    d = DemandaPublica(
        rol=rol, tribunal=tribunal, caratulado=f"A / {rol}", fecha_ingreso=fecha, litigantes=[],
        encontrada_at=encontrada or CREADA + timedelta(minutes=1), texto_demanda=texto,
    )
    db.add(d)
    db.flush()
    if b is not None:
        db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=d.id))
    db.commit()
    return d


def _export(client, b, token=TOKEN):
    return client.get(f"{BASE}{token}/export?busqueda_id={b.id}")


def test_returns_every_item_beyond_50_without_paging(client, db, link):
    b = _busq(db)
    for i in range(55):
        _dem(db, f"C-{i}-2026", b)
    r = _export(client, b)
    assert r.status_code == 200
    assert len(r.json()["items"]) == 55
    assert set(r.json()) == {"items"}


def test_item_fields_and_texto_included(client, db, link):
    b = _busq(db)
    _dem(db, "C-1-2026", b, texto="x" * 40000, tribunal="1º Juzgado")
    item = _export(client, b).json()["items"][0]
    assert item == {
        "fecha_ingreso": "2026-11-01", "rol": "C-1-2026", "tribunal": "1º Juzgado",
        "caratulado": "A / C-1-2026", "nueva": True, "texto_demanda": "x" * 40000,
        # S24 columns: empty/None when nothing was captured
        "rut_demandado": "", "nombre_demandado": "", "rut_demandante": "", "nombre_demandante": "",
        "url_pdf": None, "monto": None,
        "estado_confirmacion": "confirmada_sin_abogado",  # S28.4
        "pdf_estado": None,  # S29.4: not requested
    }


def test_orders_fecha_ingreso_desc_then_rol(client, db, link):
    b = _busq(db)
    _dem(db, "C-2-2026", b, fecha=date(2026, 11, 1))
    _dem(db, "C-9-2026", b, fecha=date(2026, 11, 2))
    _dem(db, "C-1-2026", b, fecha=date(2026, 11, 1))
    _dem(db, "C-5-2026", b, fecha=date(2026, 11, 2))
    roles = [i["rol"] for i in _export(client, b).json()["items"]]
    assert roles == ["C-5-2026", "C-9-2026", "C-1-2026", "C-2-2026"]


def test_only_demandas_linked_to_that_search_and_nueva_rule(client, db, link):
    b = _busq(db)
    otra = _busq(db)
    _dem(db, "C-1-2026", b)
    _dem(db, "C-2-2026", b, encontrada=CREADA - timedelta(days=2))  # linked, found earlier
    _dem(db, "C-3-2026", otra)
    items = {i["rol"]: i["nueva"] for i in _export(client, b).json()["items"]}
    assert items == {"C-1-2026": True, "C-2-2026": False}


def test_empty_search_returns_empty_items(client, db, link):
    assert _export(client, _busq(db)).json() == {"items": []}


def test_headers(client, db, link):
    r = _export(client, _busq(db))
    assert r.headers["x-robots-tag"] == "noindex, nofollow"
    assert r.headers["cache-control"] == "no-store"


def test_busqueda_id_is_required(client, db, link):
    assert client.get(f"{BASE}{TOKEN}/export").status_code == 422


def test_unknown_busqueda_404(client, db, link):
    r = client.get(f"{BASE}{TOKEN}/export?busqueda_id=999")
    assert r.status_code == 404 and r.json() == {"detail": "Búsqueda no encontrada."}
    assert r.headers["cache-control"] == "no-store"


def test_invalid_or_revoked_token_404(client, db, link):
    b = _busq(db)
    r = _export(client, b, "nope")
    assert r.status_code == 404 and r.json() == INVALID
    assert r.headers["x-robots-tag"] == "noindex, nofollow"
    link.revoked_at = datetime.utcnow()
    db.commit()
    assert _export(client, b).json() == INVALID


def test_no_query_per_item(client, db, link):
    b = _busq(db)
    _dem(db, "C-0-2026", b)
    seen: list[str] = []

    def spy(conn, cursor, statement, *a):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", spy)
    try:
        _export(client, b)
        few = len(seen)
        for i in range(1, 6):
            _dem(db, f"C-{i}-2026", b)
        seen.clear()
        _export(client, b)
        many = len(seen)
    finally:
        event.remove(engine, "before_cursor_execute", spy)
    assert few == many


def test_busqueda_object_has_iniciada_at(client, db, link):
    b = _busq(db, estado="en_curso")
    b.iniciada_at = datetime(2026, 11, 30, 11, 5)
    db.commit()
    body = client.get(f"{BASE}{TOKEN}/busquedas/actual").json()
    assert body["iniciada_at"] == "2026-11-30T11:05:00"


def test_iniciada_at_null_on_a_pending_search(client, db, link):
    _busq(db, estado="pendiente")
    assert client.get(f"{BASE}{TOKEN}/busquedas/actual").json()["iniciada_at"] is None


def test_busqueda_object_has_pausa_hasta(client, db, link):
    b = _busq(db, estado="en_curso")
    b.pausa_hasta = datetime(2026, 12, 1, 14, 30)
    db.commit()
    assert client.get(f"{BASE}{TOKEN}/busquedas/actual").json()["pausa_hasta"] == "2026-12-01T14:30:00"
    listed = client.get(f"{BASE}{TOKEN}/busquedas").json()["items"]
    assert listed[0]["pausa_hasta"] == "2026-12-01T14:30:00"


def test_pausa_hasta_null_when_not_paused(client, db, link):
    _busq(db, estado="en_curso")
    assert client.get(f"{BASE}{TOKEN}/busquedas/actual").json()["pausa_hasta"] is None


def test_export_respects_the_screen_filters(client, db, link):
    """L31: the Excel downloads exactly what the screen shows (fechas, texto, nuevas/vistas)."""
    b = _busq(db)
    _dem(db, "C-1-2026", b, fecha=date(2026, 1, 5), tribunal="1º Juzgado Civil de Santiago")
    _dem(db, "C-2-2026", b, fecha=date(2026, 1, 6), tribunal="Juzgado de Arica")
    vista = _dem(db, "C-3-2026", b, fecha=date(2026, 1, 5), tribunal="Juzgado de Arica")
    vista.vista_at = datetime(2026, 12, 1)
    db.commit()

    def roles(qs):
        r = client.get(f"{BASE}{TOKEN}/export?busqueda_id={b.id}&{qs}")
        assert r.status_code == 200
        return sorted(i["rol"] for i in r.json()["items"])

    assert roles("desde=2026-01-05&hasta=2026-01-05") == ["C-1-2026", "C-3-2026"]
    assert roles("q=arica") == ["C-2-2026", "C-3-2026"]
    assert roles("estado=nuevas") == ["C-1-2026", "C-2-2026"]
    assert roles("estado=vistas") == ["C-3-2026"]
    assert roles("desde=2026-01-05&hasta=2026-01-05&q=arica") == ["C-3-2026"]
