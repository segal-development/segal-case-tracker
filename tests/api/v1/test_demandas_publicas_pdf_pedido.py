"""S29.2 request a PDF (``POST /{token}/{id}/pdf/solicitar``) and S29.4 ``pdf_estado`` on every item."""
import hashlib
from datetime import date, datetime

import pytest

from app.api.deps import PROCURADOR_ALLOWED
from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import CON_ABOGADO, POR_CONFIRMAR, DemandaPublica
from app.models.public_link_token import PublicLinkToken
from tests.services.test_pjud_busqueda_fecha import almacen, almacen_en_memoria  # noqa: F401

BASE = "/api/v1/publico/demandas/"
TOKEN = "tok-secret-value-for-tests"
INVALID = {"detail": "Link no válido."}
PEDIDO = datetime(2026, 12, 10, 9, 0)
LIT = [
    {"participante": "DTE.", "persona": "JURIDICA", "nombre": "BANCO EJEMPLO S.A."},
    {"participante": "DDO.", "persona": "NATURAL", "nombre": "FICTICIO UNO"},
]


@pytest.fixture(autouse=True)
def _link(db):
    db.add(PublicLinkToken(purpose="demandas_publicas", token_hash=hashlib.sha256(TOKEN.encode()).hexdigest()))
    db.commit()


def _dem(db, rol="C-1-2026", *, clave=None, pedido=None, estado=None, monto=None):
    d = DemandaPublica(rol=rol, tribunal="1º Juzgado", caratulado="A / B", fecha_ingreso=date(2026, 11, 1),
                       litigantes=LIT, pdf_storage_key=clave, pdf_solicitado_at=pedido, monto=monto,
                       **({"estado_confirmacion": estado} if estado else {}))
    db.add(d)
    db.flush()
    if clave == "stored":
        d.pdf_storage_key = f"demandas-publicas/{d.id}.pdf"
        almacen().upload(b"%PDF-1.4", d.pdf_storage_key, "application/pdf")
    db.commit()
    return d


def _url(d_id, token=TOKEN):
    return f"{BASE}{token}/{d_id}/pdf/solicitar"


def _headers_ok(r):
    assert r.headers["x-robots-tag"] == "noindex, nofollow" and r.headers["cache-control"] == "no-store"


def _pedido_at(db, d_id):
    db.expire_all()
    return db.get(DemandaPublica, d_id).pdf_solicitado_at


# --- S29.2 request endpoint ------------------------------------------------------------------------
def test_request_sets_pdf_solicitado_at_and_answers_202_pedido(client, db):
    d = _dem(db)
    antes = datetime.utcnow()
    r = client.post(_url(d.id))
    assert r.status_code == 202 and r.json() == {"pdf_estado": "pedido"}
    _headers_ok(r)
    primero = _pedido_at(db, d.id)
    assert primero is not None and primero >= antes.replace(microsecond=0)


def test_request_is_idempotent_and_keeps_the_first_request_time(client, db):
    d = _dem(db, pedido=PEDIDO)
    for _ in range(2):
        r = client.post(_url(d.id))
        assert r.status_code == 202 and r.json() == {"pdf_estado": "pedido"}
    assert _pedido_at(db, d.id) == PEDIDO  # the oldest request keeps its place in the queue


def test_request_of_a_por_confirmar_causa_is_accepted(client, db):
    d = _dem(db, estado=POR_CONFIRMAR)
    r = client.post(_url(d.id))
    assert r.status_code == 202 and r.json() == {"pdf_estado": "pedido"} and _pedido_at(db, d.id) is not None


@pytest.mark.parametrize(("clave", "estado"), [("stored", "disponible"), ("", "no_disponible")])
def test_request_of_a_stored_or_marked_pdf_changes_nothing(client, db, clave, estado):
    d = _dem(db, clave=clave)
    r = client.post(_url(d.id))
    assert r.status_code == 202 and r.json() == {"pdf_estado": estado}
    assert _pedido_at(db, d.id) is None


def test_request_404_for_bad_link_unknown_id_or_con_abogado(client, db):
    d = _dem(db)
    con = _dem(db, "C-2-2026", estado=CON_ABOGADO)
    for url in (_url(d.id, "nope"), _url(9999), _url(con.id)):
        r = client.post(url)
        assert r.status_code == 404 and r.json() == INVALID, url
        _headers_ok(r)
    assert _pedido_at(db, d.id) is None and _pedido_at(db, con.id) is None


def test_request_404_for_a_revoked_link(client, db):
    d = _dem(db)
    db.query(PublicLinkToken).one().revoked_at = datetime.utcnow()
    db.commit()
    r = client.post(_url(d.id))
    assert r.status_code == 404 and r.json() == INVALID and _pedido_at(db, d.id) is None


def test_request_route_is_allow_listed_for_procuradores():
    assert ("POST", "/publico/demandas/{token}/{demanda_id}/pdf/solicitar") in PROCURADOR_ALLOWED


def test_vista_route_still_works_and_is_still_allow_listed(client, db):
    d = _dem(db)
    assert client.post(f"{BASE}{TOKEN}/{d.id}/vista").status_code == 204
    assert ("POST", "/publico/demandas/{token}/{demanda_id}/vista") in PROCURADOR_ALLOWED


# --- S29.4 pdf_estado ------------------------------------------------------------------------------
def _cuatro(db):
    return {
        "disponible": _dem(db, "C-1-2026", clave="stored", monto=1500000),
        "pedido": _dem(db, "C-2-2026", pedido=PEDIDO),
        "no_disponible": _dem(db, "C-3-2026", clave=""),
        None: _dem(db, "C-4-2026"),
    }


def test_list_and_detail_items_carry_pdf_estado(client, db):
    filas = _cuatro(db)
    items = {i["id"]: i for i in client.get(BASE + TOKEN).json()["items"]}
    assert {estado: items[d.id]["pdf_estado"] for estado, d in filas.items()} == {e: e for e in filas}
    for estado, d in filas.items():
        assert client.get(f"{BASE}{TOKEN}/{d.id}").json()["pdf_estado"] == estado


def test_export_url_pdf_and_monto_only_when_available(client, db):
    """S31.1 drops ``pdf_estado`` from the export (list and detail keep it, above); S31.4 MONTO is text, 0 if unknown."""
    filas = _cuatro(db)
    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["1"], estado="lista",
                        creada_at=datetime(2026, 11, 30))
    db.add(b)
    db.flush()
    for d in filas.values():
        db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=d.id))
    db.commit()
    items = client.get(f"{BASE}{TOKEN}/export?busqueda_id={b.id}").json()["items"]
    assert len(items) == 4
    con_url = [i for i in items if i["URL PDF"]]
    d1 = filas["disponible"]
    assert len(con_url) == 1  # only the stored one; pedido, no_disponible and null have no link
    assert con_url[0]["URL PDF"].endswith(f"/api/v1/publico/demandas/{TOKEN}/pdf/{d1.id}")
    assert con_url[0]["MONTO"] == "1500000"
    assert [(i["URL PDF"], i["MONTO"]) for i in items if not i["URL PDF"]] == [("", "0")] * 3


def test_requests_beyond_the_cap_are_429_and_change_nothing(client, db, monkeypatch):
    """Verifier issue 1: at most PUBLICO_MAX_PDF_PEDIDOS requests in flight, so a link cannot starve the queue."""
    from app.config import settings

    monkeypatch.setattr(settings, "PUBLICO_MAX_PDF_PEDIDOS", 2, raising=False)
    a, b, c = (_dem(db, rol=f"C-{i}-2026") for i in (1, 2, 3))
    assert client.post(_url(a.id)).status_code == 202
    assert client.post(_url(b.id)).status_code == 202
    assert client.post(_url(a.id)).status_code == 202  # repeating an in-flight request is still fine
    r = client.post(_url(c.id))
    assert r.status_code == 429 and r.json() == {"detail": "Hay demasiados PDF pedidos en camino. Prueba más tarde."}
    assert _pedido_at(db, c.id) is None


def test_request_never_marks_a_con_abogado_causa(client, db):
    """Verifier issue 4: the UPDATE repeats the con_abogado filter."""
    d = _dem(db, estado=CON_ABOGADO)
    assert client.post(_url(d.id)).status_code == 404
    assert _pedido_at(db, d.id) is None
