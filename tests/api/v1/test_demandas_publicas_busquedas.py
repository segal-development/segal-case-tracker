"""Public on-request searches: GET /tribunales, POST /busquedas, GET /busquedas/actual, busqueda_id filter."""
import hashlib
from datetime import date, datetime

import pytest

from app.api.v1 import publico_demandas as mod
from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import DemandaPublica
from app.models.public_link_token import PublicLinkToken
from app.models.tribunal_publico import TribunalPublico

BASE = "/api/v1/publico/demandas/"
TOKEN = "tok-secret-value-for-tests"
INVALID = {"detail": "Link no válido."}
TODAY = date(2026, 11, 30)


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    monkeypatch.setattr(mod, "_chile_today", lambda: TODAY)


@pytest.fixture
def link(db):
    row = PublicLinkToken(purpose="demandas_publicas", token_hash=hashlib.sha256(TOKEN.encode()).hexdigest())
    db.add(row)
    db.commit()
    return row


@pytest.fixture
def catalogo(db):
    now = datetime(2026, 11, 29, 8, 0)
    db.add_all([
        TribunalPublico(value="260", nombre="2º Juzgado Civil de Santiago", actualizado_at=now),
        TribunalPublico(value="259", nombre="1º Juzgado Civil de Santiago", actualizado_at=now),
    ])
    db.commit()


def _post(client, **body):
    payload = {"desde": "2026-11-01", "hasta": "2026-11-20", "tribunales": ["259"]}
    payload.update(body)
    return client.post(BASE + TOKEN + "/busquedas", json=payload)


def _headers_ok(r):
    assert r.headers["x-robots-tag"] == "noindex, nofollow"
    assert r.headers["cache-control"] == "no-store"


# --- tribunales -------------------------------------------------------------
def test_tribunales_sorted_by_nombre_with_actualizado_at(client, link, catalogo):
    r = client.get(BASE + TOKEN + "/tribunales")
    assert r.status_code == 200
    assert r.json() == {
        "items": [
            {"value": "259", "nombre": "1º Juzgado Civil de Santiago"},
            {"value": "260", "nombre": "2º Juzgado Civil de Santiago"},
        ],
        "actualizado_at": "2026-11-29T08:00:00",
    }
    _headers_ok(r)


def test_tribunales_empty_catalogue(client, link):
    assert client.get(BASE + TOKEN + "/tribunales").json() == {"items": [], "actualizado_at": None}


# --- POST /busquedas --------------------------------------------------------
def test_create_returns_201_with_the_busqueda_object(client, db, link, catalogo):
    r = _post(client, tribunales=["259", "260", "259"])
    assert r.status_code == 201
    body = r.json()
    assert set(body) == {"id", "desde", "hasta", "tribunales", "estado", "tribunales_total",
                         "tribunales_revisados", "tribunales_fallidos", "encontradas", "guardadas", "nuevas", "sin_revisar", "creada_at", "iniciada_at", "pausa_hasta", "terminada_at",
                         "confirmadas", "por_confirmar", "con_abogado", "prioridad_tribunales", "prioridad_demandantes",
                         "activa", "progreso",  # S32.5
                         "zip_estado", "zip_generado_at", "zip_bytes", "zip_pdfs"}  # S33.4
    assert (body["activa"], body["progreso"]) == (False, {"total": 0, "confirmadas": 0, "con_pdf": 0, "pendientes": 0})
    assert body["desde"] == "2026-11-01" and body["hasta"] == "2026-11-20"
    assert body["tribunales"] == ["259", "260"]
    assert (body["estado"], body["tribunales_total"], body["tribunales_revisados"]) == ("pendiente", 2, 0)
    assert (body["encontradas"], body["guardadas"], body["terminada_at"]) == (0, 0, None)
    _headers_ok(r)
    assert db.query(BusquedaPublica).count() == 1


def test_create_todos_uses_catalogue_size_as_total(client, link, catalogo):
    r = _post(client, tribunales=["todos"])
    assert r.status_code == 201
    assert r.json()["tribunales"] == ["todos"] and r.json()["tribunales_total"] == 2


def test_range_of_31_days_inclusive_is_accepted(client, link, catalogo):
    assert _post(client, desde="2026-10-31", hasta="2026-11-30").status_code == 201


def test_hasta_before_desde(client, db, link, catalogo):
    r = _post(client, desde="2026-11-10", hasta="2026-11-09")
    assert r.status_code == 422 and r.json() == {"detail": "La fecha hasta debe ser igual o posterior a desde."}
    _headers_ok(r)
    assert db.query(BusquedaPublica).count() == 0


def test_range_over_one_month(client, db, link, catalogo):
    r = _post(client, desde="2026-10-30", hasta="2026-11-30")  # 32 days
    assert r.status_code == 422 and r.json() == {"detail": "El rango máximo es de 1 mes."}
    assert db.query(BusquedaPublica).count() == 0


def test_future_hasta(client, db, link, catalogo):
    r = _post(client, desde="2026-11-20", hasta="2026-12-01")
    assert r.status_code == 422 and r.json() == {"detail": "La fecha hasta no puede ser futura."}
    assert db.query(BusquedaPublica).count() == 0


def test_hasta_today_in_chile_is_not_future(client, link, catalogo):
    assert _post(client, desde="2026-11-30", hasta="2026-11-30").status_code == 201


def test_no_tribunales(client, db, link, catalogo):
    r = _post(client, tribunales=[])
    assert r.status_code == 422 and r.json() == {"detail": "Elige al menos un tribunal."}
    assert db.query(BusquedaPublica).count() == 0


def test_unknown_tribunal(client, db, link, catalogo):
    r = _post(client, tribunales=["259", "999"])
    assert r.status_code == 422 and r.json() == {"detail": "Tribunal no válido: 999"}
    assert db.query(BusquedaPublica).count() == 0


def test_todos_must_be_alone(client, link, catalogo):
    r = _post(client, tribunales=["todos", "259"])
    assert r.status_code == 422 and r.json() == {"detail": "Tribunal no válido: todos"}


def test_unknown_tribunal_with_empty_catalogue(client, link):
    assert _post(client, tribunales=["259"]).json() == {"detail": "Tribunal no válido: 259"}


@pytest.mark.parametrize("estado", ["pendiente", "en_curso"])
def test_conflict_while_one_is_active(client, db, link, catalogo, estado):
    db.add(BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["259"], estado=estado))
    db.commit()
    r = _post(client)
    assert r.status_code == 409 and r.json() == {"detail": "Ya hay una búsqueda en curso. Espera a que termine."}
    _headers_ok(r)
    assert db.query(BusquedaPublica).count() == 1


@pytest.mark.parametrize("estado", ["lista", "fallida", "incompleta"])
def test_finished_search_does_not_block_a_new_one(client, db, link, catalogo, estado):
    db.add(BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["259"], estado=estado))
    db.commit()
    assert _post(client).status_code == 201


def test_post_with_invalid_token_is_404(client, db, catalogo):
    r = client.post(BASE + "nope/busquedas", json={"desde": "2026-11-01", "hasta": "2026-11-02", "tribunales": ["259"]})
    assert r.status_code == 404 and r.json() == INVALID
    _headers_ok(r)
    assert db.query(BusquedaPublica).count() == 0


# --- actual ----------------------------------------------------------------
def test_actual_null_when_none(client, link):
    r = client.get(BASE + TOKEN + "/busquedas/actual")
    assert r.status_code == 200 and r.json() is None
    _headers_ok(r)


def test_actual_returns_the_latest(client, db, link):
    db.add(BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["1"], estado="lista",
                           creada_at=datetime(2026, 11, 1)))
    b = BusquedaPublica(desde=date(2026, 11, 3), hasta=date(2026, 11, 4), tribunales=["todos"], estado="en_curso",
                        tribunales_total=5, tribunales_revisados=2, encontradas=3, guardadas=1,
                        creada_at=datetime(2026, 11, 2))
    db.add(b)
    db.commit()
    body = client.get(BASE + TOKEN + "/busquedas/actual").json()
    assert body["id"] == b.id and body["estado"] == "en_curso"
    assert (body["tribunales_total"], body["tribunales_revisados"], body["encontradas"], body["guardadas"]) == (5, 2, 3, 1)
    assert "ultimo_error" not in body


@pytest.mark.parametrize("path", ["/tribunales", "/busquedas/actual"])
def test_get_routes_404_on_invalid_or_revoked_token(client, db, link, path):
    r = client.get(BASE + "nope" + path)
    assert r.status_code == 404 and r.json() == INVALID
    _headers_ok(r)
    link.revoked_at = datetime.utcnow()
    db.commit()
    assert client.get(BASE + TOKEN + path).json() == INVALID


# --- busqueda_id filter ----------------------------------------------------
def test_list_filters_by_busqueda_id(client, db, link):
    ds = []
    for i in range(3):
        d = DemandaPublica(rol=f"C-{i}-2026", tribunal="T", caratulado="A/B", fecha_ingreso=date(2026, 11, 1), litigantes=[])
        db.add(d)
        ds.append(d)
    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["1"], estado="lista")
    db.add(b)
    db.commit()
    db.add_all([BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=ds[0].id),
                BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=ds[2].id)])
    db.commit()
    body = client.get(BASE + TOKEN, params={"busqueda_id": b.id}).json()
    assert body["total"] == 2 and {i["id"] for i in body["items"]} == {ds[0].id, ds[2].id}
    assert client.get(BASE + TOKEN, params={"busqueda_id": 9999}).json()["total"] == 0
    assert client.get(BASE + TOKEN).json()["total"] == 3


def test_nuevas_counts_linked_demandas_stored_by_that_search(client, db, link):
    from datetime import timedelta

    creada = datetime(2026, 11, 30, 10, 0)
    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["1"], estado="lista", creada_at=creada)
    db.add(b)
    db.flush()
    for rol, enc, linked in [("C-1", creada + timedelta(minutes=2), True), ("C-2", creada, True),
                             ("C-3", creada - timedelta(days=1), True), ("C-4", creada + timedelta(minutes=5), False)]:
        d = DemandaPublica(rol=rol, tribunal="T", caratulado="x", fecha_ingreso=date(2026, 11, 1), litigantes=[], encontrada_at=enc)
        db.add(d)
        db.flush()
        if linked:
            db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=d.id))
    db.commit()
    assert client.get(BASE + TOKEN + "/busquedas/actual").json()["nuevas"] == 2


def test_nuevas_is_zero_on_a_fresh_search(client, link, catalogo):
    assert _post(client, tribunales=["259"]).json()["nuevas"] == 0


# --- S21: tribunales_fallidos ----------------------------------------------------------------
def test_search_object_exposes_tribunales_fallidos_everywhere(client, db, link, catalogo):
    r = _post(client)
    assert r.json()["tribunales_fallidos"] == 0
    b = db.query(BusquedaPublica).one()
    b.estado, b.tribunales_fallidos = "incompleta", 2
    db.commit()
    assert client.get(BASE + TOKEN + "/busquedas/actual").json()["tribunales_fallidos"] == 2
    items = client.get(BASE + TOKEN + "/busquedas").json()["items"]
    assert items[0]["estado"] == "incompleta" and items[0]["tribunales_fallidos"] == 2


def test_paused_en_curso_search_still_blocks_a_new_one(client, db, link, catalogo):
    db.add(BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["259"], estado="en_curso",
                           pausa_hasta=datetime(2099, 1, 1)))
    db.commit()
    assert _post(client).status_code == 409


# --- S28: confirmation states, counts and priorities ---------------------------------------------
from app.api.deps import PROCURADOR_ALLOWED  # noqa: E402

PRIORIDAD = "/busquedas/{id}/prioridad"


def _estado_dem(db, b, rol, estado, fecha=date(2026, 11, 1), caratulado="A / B"):
    d = DemandaPublica(rol=rol, tribunal="T", caratulado=caratulado, fecha_ingreso=fecha, litigantes=[],
                       estado_confirmacion=estado)
    db.add(d)
    db.flush()
    if b is not None:
        db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=d.id))
    db.commit()
    return d


def _b3(db):
    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["259"], estado="lista",
                        creada_at=datetime(2026, 11, 1))
    db.add(b)
    db.commit()
    _estado_dem(db, b, "C-1-2026", "confirmada_sin_abogado")
    _estado_dem(db, b, "C-2-2026", "por_confirmar")
    _estado_dem(db, b, "C-3-2026", "por_confirmar")
    _estado_dem(db, b, "C-4-2026", "con_abogado")
    return b


def test_busqueda_object_counts_each_confirmation_state(client, db, link):
    b = _b3(db)
    for body in (client.get(BASE + TOKEN + "/busquedas/actual").json(),
                 client.get(BASE + TOKEN + "/busquedas").json()["items"][0]):
        assert (body["confirmadas"], body["por_confirmar"], body["con_abogado"]) == (1, 2, 1)
        assert body["sin_revisar"] == 3  # con_abogado never counts
        assert (body["prioridad_tribunales"], body["prioridad_demandantes"]) == ([], [])
    assert b.id


def test_list_never_shows_con_abogado_and_filters_by_estado_confirmacion(client, db, link):
    b = _b3(db)
    todas = client.get(BASE + TOKEN, params={"busqueda_id": b.id}).json()
    assert sorted(i["rol"] for i in todas["items"]) == ["C-1-2026", "C-2-2026", "C-3-2026"]
    assert todas["total"] == 3 and todas["conteos"]["todas"] == 3
    assert {i["rol"]: i["estado_confirmacion"] for i in todas["items"]}["C-2-2026"] == "por_confirmar"
    conf = client.get(BASE + TOKEN, params={"busqueda_id": b.id, "estado_confirmacion": "confirmadas"}).json()
    assert [i["rol"] for i in conf["items"]] == ["C-1-2026"] and conf["total"] == 1
    porc = client.get(BASE + TOKEN, params={"estado_confirmacion": "por_confirmar"}).json()
    assert sorted(i["rol"] for i in porc["items"]) == ["C-2-2026", "C-3-2026"]
    assert client.get(BASE + TOKEN, params={"estado_confirmacion": "todas"}).json()["total"] == 3
    assert client.get(BASE + TOKEN, params={"estado_confirmacion": "con_abogado"}).status_code == 422


def test_detail_of_a_con_abogado_causa_is_404(client, db, link):
    d = _estado_dem(db, None, "C-9-2026", "con_abogado")
    r = client.get(f"{BASE}{TOKEN}/{d.id}")
    assert r.status_code == 404 and r.json() == INVALID
    _headers_ok(r)
    ok = _estado_dem(db, None, "C-8-2026", "por_confirmar")
    assert client.get(f"{BASE}{TOKEN}/{ok.id}").json()["estado_confirmacion"] == "por_confirmar"


def test_export_never_con_abogado_and_filters(client, db, link):
    """S33.1/S33.2 (was S31.1): every C causa of the search is exported, con_abogado included (its PDF is
    in the ZIP too); the ``estado_confirmacion`` filter still narrows it. Rows are told apart by ROL.
    The test name is kept for history; "never con_abogado" no longer holds for the export."""
    b = _b3(db)

    def roles(**extra):
        r = client.get(f"{BASE}{TOKEN}/export", params={"busqueda_id": b.id, **extra})
        return sorted(i["ROL"] for i in r.json()["items"])

    assert roles() == ["C-1-2026", "C-2-2026", "C-3-2026", "C-4-2026"]
    assert roles(estado_confirmacion="por_confirmar") == ["C-2-2026", "C-3-2026"]
    assert roles(estado_confirmacion="confirmadas") == ["C-1-2026"]


def test_export_of_a_candidate_carries_its_listing_caratula(client, db, link):
    """Was ``..._takes_the_party_names_from_the_caratula`` (S31 name columns): S33.2 exports the carátula
    itself, as PJUD listed it, and no RUT."""
    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["259"], estado="lista")
    db.add(b)
    db.commit()
    _estado_dem(db, b, "C-1-2026", "por_confirmar", caratulado="BANCO EJEMPLO S.A./PERSONA INVENTADA")
    item = client.get(f"{BASE}{TOKEN}/export", params={"busqueda_id": b.id}).json()["items"][0]
    assert item["CARATULADO"] == "BANCO EJEMPLO S.A./PERSONA INVENTADA"
    assert list(item) == ["ROL", "FECHA", "CARATULADO", "TRIBUNAL"]


def test_create_accepts_priorities_cleaned(client, db, link, catalogo):
    r = _post(client, prioridad_tribunales=["260", "260"], prioridad_demandantes=["  Banco Ejemplo ", "banco ejemplo", "", "Otro"])
    assert r.status_code == 201
    body = r.json()
    assert body["prioridad_tribunales"] == ["260"] and body["prioridad_demandantes"] == ["Banco Ejemplo", "Otro"]
    b = db.query(BusquedaPublica).one()
    assert (b.prioridad_tribunales, b.prioridad_demandantes) == (["260"], ["Banco Ejemplo", "Otro"])


def test_create_rejects_an_unknown_priority_tribunal(client, db, link, catalogo):
    r = _post(client, prioridad_tribunales=["999"])
    assert r.status_code == 422 and r.json() == {"detail": "Tribunal no válido: 999"}
    _headers_ok(r)
    assert db.query(BusquedaPublica).count() == 0


def test_patch_priorities_on_a_running_search(client, db, link, catalogo):
    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["259"], estado="en_curso",
                        prioridad_demandantes=["Viejo"])
    db.add(b)
    db.commit()
    url = BASE + TOKEN + PRIORIDAD.format(id=b.id)
    r = client.patch(url, json={"prioridad_tribunales": ["259"]})
    assert r.status_code == 200
    _headers_ok(r)
    assert r.json()["id"] == b.id and r.json()["prioridad_tribunales"] == ["259"]
    assert r.json()["prioridad_demandantes"] == ["Viejo"]  # an absent field is left as it was
    r = client.patch(url, json={"prioridad_demandantes": []})
    assert r.json()["prioridad_demandantes"] == [] and r.json()["prioridad_tribunales"] == ["259"]
    db.expire_all()
    assert (b.prioridad_tribunales, b.prioridad_demandantes) == (["259"], [])


def test_patch_priorities_rejects_an_unknown_tribunal_and_changes_nothing(client, db, link, catalogo):
    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["259"], estado="lista")
    db.add(b)
    db.commit()
    r = client.patch(BASE + TOKEN + PRIORIDAD.format(id=b.id), json={"prioridad_tribunales": ["259", "x"]})
    assert r.status_code == 422 and r.json() == {"detail": "Tribunal no válido: x"}
    db.expire_all()
    assert b.prioridad_tribunales is None


def test_patch_priorities_unknown_search_and_bad_link(client, db, link, catalogo):
    r = client.patch(BASE + TOKEN + PRIORIDAD.format(id=999), json={"prioridad_tribunales": ["259"]})
    assert r.status_code == 404 and r.json() == {"detail": "Búsqueda no encontrada."}
    _headers_ok(r)
    r = client.patch(BASE + "nope" + PRIORIDAD.format(id=1), json={})
    assert r.status_code == 404 and r.json() == INVALID
    _headers_ok(r)


def test_patch_priorities_route_is_allow_listed():
    assert ("PATCH", "/publico/demandas/{token}/busquedas/{busqueda_id}/prioridad") in PROCURADOR_ALLOWED
