"""Visor contract (S17-S19): vista, estado, conteos, detail structure, POST vista."""
import hashlib
from datetime import date, datetime

import pytest
from sqlalchemy import event

from app.api.deps import PROCURADOR_ALLOWED
from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import DemandaPublica
from app.models.public_link_token import PublicLinkToken
from tests.conftest import engine

BASE = "/api/v1/publico/demandas/"
TOKEN = "tok-secret-value-for-tests"
VISTA = datetime(2026, 11, 29, 9, 0)
LIT = [
    {"participante": "DTE.", "rut": "99.999.999-9", "persona": "Jurídica", "nombre": "BANCO EJEMPLO S.A."},
    {"participante": "AB.DTE", "rut": "1-9", "persona": "Natural", "nombre": "FICTICIA UNO (Poder Amplio)"},
    {"participante": "DDO.", "rut": "2-7", "persona": "Natural", "nombre": "FICTICIO TRES"},
]


@pytest.fixture(autouse=True)
def _link(db):
    db.add(PublicLinkToken(purpose="demandas_publicas", token_hash=hashlib.sha256(TOKEN.encode()).hexdigest()))
    db.commit()


def _dem(db, rol, vista=None, caratulado="A / B", **kw):
    d = DemandaPublica(
        rol=rol, tribunal="T", caratulado=caratulado, fecha_ingreso=date(2026, 11, 1), litigantes=kw.pop("litigantes", []),
        vista_at=vista, **kw,
    )
    db.add(d)
    db.commit()
    return d


def test_list_items_have_vista_and_conteos(client, db):
    _dem(db, "C-1-2026", VISTA)
    _dem(db, "C-2-2026")
    _dem(db, "C-3-2026")
    body = client.get(BASE + TOKEN).json()
    assert {i["rol"]: i["vista"] for i in body["items"]} == {"C-1-2026": True, "C-2-2026": False, "C-3-2026": False}
    assert body["conteos"] == {"todas": 3, "nuevas": 2, "vistas": 1}
    assert body["total"] == 3
    assert {"id", "rol", "tribunal", "caratulado", "fecha_ingreso", "encontrada_at", "tiene_texto", "nueva"} <= set(body["items"][0])


def test_estado_filter_changes_total_but_not_conteos(client, db):
    _dem(db, "C-1-2026", VISTA)
    _dem(db, "C-2-2026")
    _dem(db, "C-3-2026")
    n = client.get(BASE + TOKEN, params={"estado": "nuevas"}).json()
    v = client.get(BASE + TOKEN, params={"estado": "vistas"}).json()
    assert sorted(i["rol"] for i in n["items"]) == ["C-2-2026", "C-3-2026"] and n["total"] == 2
    assert [i["rol"] for i in v["items"]] == ["C-1-2026"] and v["total"] == 1
    assert n["conteos"] == v["conteos"] == {"todas": 3, "nuevas": 2, "vistas": 1}
    assert client.get(BASE + TOKEN, params={"estado": "otra"}).status_code == 422


def test_conteos_apply_other_filters_and_paging_does_not_change_them(client, db):
    _dem(db, "C-1-2026", VISTA, caratulado="BANCO / UNO")
    _dem(db, "C-2-2026", caratulado="BANCO / DOS")
    _dem(db, "C-3-2026", caratulado="OTRO / TRES")
    r = client.get(BASE + TOKEN, params={"q": "BANCO", "per_page": 10, "estado": "nuevas"}).json()
    assert r["conteos"] == {"todas": 2, "nuevas": 1, "vistas": 1} and r["total"] == 1


@pytest.mark.parametrize("n", [10, 25, 50])
def test_per_page_accepts_10_25_50(client, db, n):
    r = client.get(BASE + TOKEN, params={"per_page": n})
    assert r.status_code == 200 and r.json()["per_page"] == n


def test_list_runs_a_constant_number_of_queries(client, db):
    def count_queries():
        seen = []
        ev = lambda c, cur, st, p, ctx, many: seen.append(st)  # noqa: E731
        event.listen(engine, "before_cursor_execute", ev)
        try:
            assert client.get(BASE + TOKEN).status_code == 200
        finally:
            event.remove(engine, "before_cursor_execute", ev)
        return len(seen)

    for i in range(2):
        _dem(db, f"C-a{i}-2026", VISTA if i % 2 else None)
    few = count_queries()
    for i in range(8):
        _dem(db, f"C-b{i}-2026", VISTA if i % 2 else None)
    assert count_queries() == few


def test_detail_has_structure_and_no_rut(client, db):
    d = _dem(
        db, "C-1-2026", procedimiento="Ordinario", materia="Cobro", documento_codigo="DOC-1",
        petitorio=[{"titulo": "EN LO PRINCIPAL", "texto": "Demanda"}], litigantes=LIT,
        texto_demanda="Cuerpo.\n\nRecuerda que te puedes comunicar con nosotros por X. Escanea el código QR.",
    )
    body = client.get(BASE + TOKEN + f"/{d.id}").json()
    assert body["procedimiento"] == "Ordinario" and body["materia"] == "Cobro" and body["documento_codigo"] == "DOC-1"
    assert body["fecha_ingreso"] == "2026-11-01" and body["vista"] is False
    assert body["petitorio"] == [{"titulo": "EN LO PRINCIPAL", "texto": "Demanda"}]
    assert body["partes"] == {
        "demandantes": [{"nombre": "BANCO EJEMPLO S.A.", "persona": "Jurídica"}],
        "representantes": [{"tipo": "AB", "nombre": "FICTICIA UNO"}],
        "demandados": [{"nombre": "FICTICIO TRES", "persona": "Natural"}],
    }
    assert body["texto_demanda"] == "Cuerpo."
    assert "99.999" not in str(body) and "rut" not in str(body).lower()
    assert {"id", "rol", "tribunal", "caratulado", "encontrada_at"} <= set(body)


def test_detail_nulls_give_empty_structure(client, db):
    d = _dem(db, "C-1-2026", vista=VISTA)
    body = client.get(BASE + TOKEN + f"/{d.id}").json()
    assert body["petitorio"] == [] and body["procedimiento"] is None and body["vista"] is True
    assert body["partes"] == {"demandantes": [], "representantes": [], "demandados": []}


def test_post_vista_first_wins(client, db):
    d = _dem(db, "C-1-2026")
    r = client.post(BASE + TOKEN + f"/{d.id}/vista")
    assert r.status_code == 204 and r.content == b""
    assert r.headers["x-robots-tag"] == "noindex, nofollow" and r.headers["cache-control"] == "no-store"
    db.expire_all()
    first = db.get(DemandaPublica, d.id).vista_at
    assert first is not None
    assert client.post(BASE + TOKEN + f"/{d.id}/vista").status_code == 204
    db.expire_all()
    assert db.get(DemandaPublica, d.id).vista_at == first
    assert client.get(BASE + TOKEN + f"/{d.id}").json()["vista"] is True


def test_post_vista_404_rules(client, db):
    d = _dem(db, "C-1-2026")
    bad = client.post(BASE + "otro-token/" + f"{d.id}/vista")
    assert bad.status_code == 404 and bad.json() == {"detail": "Link no válido."}
    assert bad.headers["x-robots-tag"] == "noindex, nofollow" and bad.headers["cache-control"] == "no-store"
    miss = client.post(BASE + TOKEN + "/9999/vista")
    assert miss.status_code == 404 and miss.json() == {"detail": "Link no válido."}
    assert miss.headers["cache-control"] == "no-store"
    db.expire_all()
    assert db.get(DemandaPublica, d.id).vista_at is None


def test_vista_route_is_allow_listed():
    assert ("POST", "/publico/demandas/{token}/{demanda_id}/vista") in PROCURADOR_ALLOWED


def test_search_object_sin_revisar(client, db):
    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["1"], estado="lista", creada_at=datetime(2026, 11, 30))
    db.add(b)
    db.commit()
    for rol, v in (("C-1-2026", VISTA), ("C-2-2026", None), ("C-3-2026", None)):
        d = _dem(db, rol, v)
        db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=d.id))
    _dem(db, "C-9-2026")  # not linked
    db.commit()
    assert client.get(BASE + TOKEN + "/busquedas/actual").json()["sin_revisar"] == 2


# --- GET /busquedas (S20) ----------------------------------------------------
def _b(db, tribunales, creada, estado="lista"):
    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=tribunales, estado=estado, creada_at=creada)
    db.add(b)
    db.commit()
    return b


def _enlazar(db, b, rol, vista):
    d = _dem(db, rol, vista)
    db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=d.id))
    db.commit()


def test_list_busquedas_newest_first_with_names_and_sin_revisar(client, db):
    from app.models.tribunal_publico import TribunalPublico

    db.add_all([TribunalPublico(value="259", nombre="1º Juzgado Civil", actualizado_at=datetime(2026, 11, 1)),
                TribunalPublico(value="260", nombre="2º Juzgado Civil", actualizado_at=datetime(2026, 11, 1))])
    old = _b(db, ["260", "259"], datetime(2026, 11, 20))
    new = _b(db, ["todos"], datetime(2026, 11, 28), estado="pendiente")
    _enlazar(db, old, "C-1-2026", VISTA)
    _enlazar(db, old, "C-2-2026", None)
    r = client.get(BASE + TOKEN + "/busquedas")
    assert r.status_code == 200
    assert r.headers["x-robots-tag"] == "noindex, nofollow" and r.headers["cache-control"] == "no-store"
    items = r.json()["items"]
    assert [i["id"] for i in items] == [new.id, old.id]
    assert items[0]["tribunales_nombres"] == ["Todos los tribunales"] and items[0]["sin_revisar"] == 0
    assert items[1]["tribunales_nombres"] == ["2º Juzgado Civil", "1º Juzgado Civil"] and items[1]["sin_revisar"] == 1
    actual = client.get(BASE + TOKEN + "/busquedas/actual").json()
    assert {k: v for k, v in items[0].items() if k != "tribunales_nombres"} == actual


def test_list_busquedas_invalid_token_and_empty(client, db):
    bad = client.get(BASE + "otro/busquedas")
    assert bad.status_code == 404 and bad.json() == {"detail": "Link no válido."}
    assert bad.headers["cache-control"] == "no-store"
    assert client.get(BASE + TOKEN + "/busquedas").json() == {"items": []}


def test_list_busquedas_constant_queries(client, db):
    def count():
        seen = []
        ev = lambda c, cur, st, p, ctx, many: seen.append(st)  # noqa: E731
        event.listen(engine, "before_cursor_execute", ev)
        try:
            assert client.get(BASE + TOKEN + "/busquedas").status_code == 200
        finally:
            event.remove(engine, "before_cursor_execute", ev)
        return len(seen)

    for i in range(2):
        _enlazar(db, _b(db, ["259"], datetime(2026, 11, 10 + i)), f"C-a{i}-2026", None)
    few = count()
    for i in range(6):
        _enlazar(db, _b(db, ["259", "260"], datetime(2026, 11, 15 + i)), f"C-b{i}-2026", None)
    assert count() == few


def test_busquedas_list_route_is_allow_listed():
    assert ("GET", "/publico/demandas/{token}/busquedas") in PROCURADOR_ALLOWED


def test_list_and_detail_show_the_full_caratula_from_the_litigantes(client, db):
    """PJUD cuts its carátula at ~25 chars ("PROMOTORA CMR FALABELLA S"); show the full one."""
    lit = [
        {"participante": "DTE.", "persona": "JURIDICA", "nombre": "PROMOTORA CMR FALABELLA S.A."},
        {"participante": "DDO.", "persona": "NATURAL", "nombre": "PERSONA INVENTADA"},
    ]
    d = _dem(db, "C-77-2026", caratulado="PROMOTORA CMR FALABELLA S", litigantes=lit)
    full = "PROMOTORA CMR FALABELLA S.A. / PERSONA INVENTADA"
    assert client.get(f"/api/v1/publico/demandas/{TOKEN}").json()["items"][0]["caratulado"] == full
    assert client.get(f"/api/v1/publico/demandas/{TOKEN}/{d.id}").json()["caratulado"] == full
