"""S24/S31 export columns + RUT switch, no RUT on screen endpoints; S27.2 /pdf/{id} serves the stored PDF."""
import hashlib
from datetime import date, datetime

import pytest

from app.config import settings
from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import DemandaPublica
from app.models.public_link_token import PublicLinkToken
from app.services import app_settings
from tests.services.test_pjud_busqueda_fecha import almacen, almacen_en_memoria  # noqa: F401

BASE = "/api/v1/publico/demandas/"
TOKEN = "tok-secret-value-for-tests"
INVALID = {"detail": "Link no válido."}
RUT_DDO, RUT_DTE = "66666666-6", "33333333-3"
PJUD_TOKEN = "FAKE.JWT.DEMANDA-2"
PDF = b"%PDF-1.4 demanda guardada"
LIT = [
    {"participante": "DTE.", "persona": "JURIDICA", "nombre": "BANCO EJEMPLO S.A."},
    {"participante": "DDO.", "persona": "NATURAL", "nombre": "FICTICIO UNO"},
    {"participante": "DDO.", "persona": "NATURAL", "nombre": "FICTICIO DOS"},
]
RUTS = [
    {"rol": "DTE.", "nombre": "BANCO EJEMPLO S.A.", "rut": RUT_DTE},
    {"rol": "DDO.", "nombre": "FICTICIO UNO", "rut": RUT_DDO},
    {"rol": "DDO.", "nombre": "FICTICIO DOS", "rut": "77777777-7"},
]
# S31.1 replaces the S24 nine columns.
COLUMNAS = [
    "RUT DEMANDADO", "DV DEMANDADO", "NOMBRE DEMANDADO", "RUT DEMANDANTE", "NOMBRE DEMANDANTE", "URL PDF", "MONTO",
]


@pytest.fixture(autouse=True)
def _link(db):
    db.add(PublicLinkToken(purpose="demandas_publicas", token_hash=hashlib.sha256(TOKEN.encode()).hexdigest()))
    db.commit()


def _dem(
    db,
    rol: str = "C-1-2026",
    token: str | None = PJUD_TOKEN,
    monto: int | None = 1500000,
    ruts: list | None = RUTS,
    pdf: bool | str | None = True,
):
    """``pdf=True`` stores PDF bytes in the in-memory storage and keeps the key; ``""``/None as given."""
    d = DemandaPublica(
        rol=rol, tribunal="1º Juzgado", caratulado="A / B", fecha_ingreso=date(2026, 11, 1), litigantes=LIT,
        partes_rut=ruts, pjud_doc_token=token, monto=monto, texto_demanda="texto",
    )
    db.add(d)
    db.flush()
    if pdf is True:
        d.pdf_storage_key = f"demandas-publicas/{d.id}.pdf"
        almacen().upload(PDF, d.pdf_storage_key, "application/pdf")
    else:
        d.pdf_storage_key = pdf
    db.commit()
    return d


def _con_busqueda(db, d):
    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["1"], estado="lista",
                        creada_at=datetime(2026, 11, 30))
    db.add(b)
    db.flush()
    db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=d.id))
    db.commit()
    return b


def _switch(db, v):
    app_settings.set_int(db, "demandas_publicas_rut_en_excel", v)
    db.commit()


def _item(client, b):
    return client.get(f"{BASE}{TOKEN}/export?busqueda_id={b.id}").json()["items"][0]


def test_switch_key_constant():
    assert app_settings.KEY_DEMANDAS_RUT_EN_EXCEL == "demandas_publicas_rut_en_excel"


def test_export_has_the_listado_columns(client, db, monkeypatch):
    """S31.1–S31.3: first party only (no " / " join), RUT demandado split from its DV, demandante joined."""
    monkeypatch.setattr(settings, "PUBLICO_API_BASE_URL", "https://api.example.test/", raising=False)
    d = _dem(db)
    _switch(db, 1)
    item = _item(client, _con_busqueda(db, d))
    assert (item["RUT DEMANDADO"], item["DV DEMANDADO"]) == ("66666666", "6")
    assert item["NOMBRE DEMANDADO"] == "FICTICIO UNO"
    assert item["RUT DEMANDANTE"] == "333333333" and item["NOMBRE DEMANDANTE"] == "BANCO EJEMPLO S.A."
    assert item["URL PDF"] == f"https://api.example.test/api/v1/publico/demandas/{TOKEN}/pdf/{d.id}"
    assert item["MONTO"] == "1500000"
    assert list(item) == COLUMNAS


def test_export_url_falls_back_to_request_base(client, db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_API_BASE_URL", "", raising=False)
    d = _dem(db)
    url = _item(client, _con_busqueda(db, d))["URL PDF"]
    assert url.endswith(f"/api/v1/publico/demandas/{TOKEN}/pdf/{d.id}") and url.startswith("http")


@pytest.mark.parametrize("valor", [None, 0, 2])
def test_ruts_empty_unless_switch_is_exactly_1(client, db, valor):
    d = _dem(db)
    if valor is not None:
        _switch(db, valor)
    item = _item(client, _con_busqueda(db, d))
    assert (item["RUT DEMANDADO"], item["DV DEMANDADO"], item["RUT DEMANDANTE"]) == ("", "", "")
    assert list(item) == COLUMNAS and item["NOMBRE DEMANDADO"] == "FICTICIO UNO"  # columns exist, names stay


@pytest.mark.parametrize("pdf", [None, ""], ids=["not-stored-yet", "marked-unreadable"])
def test_no_stored_pdf_means_empty_url_even_with_a_pjud_token(client, db, pdf):
    """S27.2: the export fills URL PDF only when the PDF is stored (the PJUD token expires in 1 h)."""
    d = _dem(db, monto=None, ruts=None, pdf=pdf)
    item = _item(client, _con_busqueda(db, d))
    assert item["URL PDF"] == "" and item["MONTO"] == "0"  # S31.4: text cells, 0 when unknown


def test_export_never_contains_the_pjud_token(client, db):
    d = _dem(db)
    _switch(db, 1)
    r = client.get(f"{BASE}{TOKEN}/export?busqueda_id={_con_busqueda(db, d).id}")
    assert PJUD_TOKEN not in r.text


def test_screen_endpoints_never_return_ruts_nor_the_pjud_token(client, db):
    d = _dem(db)
    _switch(db, 1)
    b = _con_busqueda(db, d)
    urls = [
        BASE + TOKEN, f"{BASE}{TOKEN}?busqueda_id={b.id}", f"{BASE}{TOKEN}/{d.id}",
        f"{BASE}{TOKEN}/busquedas", f"{BASE}{TOKEN}/busquedas/actual",
    ]
    for u in urls:
        r = client.get(u)
        assert r.status_code == 200, u
        for secreto in (RUT_DDO, RUT_DTE, "77777777", PJUD_TOKEN, "partes_rut", "pjud_doc_token"):
            assert secreto not in r.text, (u, secreto)


# --- /pdf/{id} (S27.2) ------------------------------------------------------------------------------
def test_pdf_returns_the_stored_pdf_inline_without_pjud(client, db):
    d = _dem(db)
    r = client.get(f"{BASE}{TOKEN}/pdf/{d.id}")
    assert r.status_code == 200 and r.content == PDF
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-disposition"].startswith("inline")
    assert r.headers["x-robots-tag"] == "noindex, nofollow" and r.headers["cache-control"] == "no-store"
    assert b"valorEncTxtDmda" not in r.content and b"docu.php" not in r.content  # no PJUD auto-POST form


def test_pdf_404_for_bad_link_unknown_demanda_or_no_stored_pdf(client, db):
    d = _dem(db)
    sin = _dem(db, rol="C-2-2026", pdf=None)  # has a PJUD token, no stored PDF
    marcada = _dem(db, rol="C-3-2026", pdf="")
    perdida = _dem(db, rol="C-4-2026", pdf="demandas-publicas/borrado-por-retencion.pdf")  # S27.3
    urls = (f"{BASE}nope/pdf/{d.id}", f"{BASE}{TOKEN}/pdf/9999", f"{BASE}{TOKEN}/pdf/{sin.id}",
            f"{BASE}{TOKEN}/pdf/{marcada.id}", f"{BASE}{TOKEN}/pdf/{perdida.id}")
    for url in urls:
        r = client.get(url)
        assert r.status_code == 404 and r.json() == INVALID, url
        assert r.headers["x-robots-tag"] == "noindex, nofollow" and r.headers["cache-control"] == "no-store"


def test_pdf_revoked_link_404(client, db):
    d = _dem(db)
    link = db.query(PublicLinkToken).one()
    link.revoked_at = datetime.utcnow()
    db.commit()
    assert client.get(f"{BASE}{TOKEN}/pdf/{d.id}").json() == INVALID


def test_pdf_never_serves_a_key_other_than_its_own_demand_pdf(client, db):
    # Verifier A3: a tampered key must not reach other objects of the bucket.
    otro = b"%PDF-1.4 resolucion de otra causa"
    almacen().upload(otro, "cases/1/resolution_x.pdf", "application/pdf")
    d = _dem(db, pdf="cases/1/resolution_x.pdf")
    r = client.get(f"{BASE}{TOKEN}/pdf/{d.id}")
    assert r.status_code == 404 and r.json() == INVALID and otro not in r.content


def test_pdf_referrer_policy_and_no_validators(client, db):
    d = _dem(db)
    r = client.get(f"{BASE}{TOKEN}/pdf/{d.id}")
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["content-disposition"] == f'inline; filename="demanda-{d.id}.pdf"'
    assert not {"etag", "last-modified", "set-cookie"} & set(r.headers)


def test_existing_detail_route_still_works(client, db):
    d = _dem(db)
    assert client.get(f"{BASE}{TOKEN}/{d.id}").json()["rol"] == "C-1-2026"


def test_pdf_and_vista_404_for_a_con_abogado_causa(client, db):
    """Verifier B1/A4 (S28.2): a causa found with a lawyer leaks nothing, not even its stored PDF."""
    d = _dem(db)
    d.estado_confirmacion = "con_abogado"
    db.commit()
    r = client.get(f"{BASE}{TOKEN}/pdf/{d.id}")
    assert r.status_code == 404 and r.json() == INVALID and PDF not in r.content
    assert client.post(f"{BASE}{TOKEN}/{d.id}/vista").status_code == 404


def test_con_abogado_drops_its_personal_data():
    """Verifier B1 (S28.2, L27): RUTs, text and the PDF key are not kept for a con_abogado causa."""
    from app.services import pjud_busqueda_fecha as svc

    d = DemandaPublica(rol="C-9-2026", tribunal="T", partes_rut=RUTS, texto_demanda="t",
                       pdf_storage_key="demandas-publicas/9.pdf", monto=5, pjud_doc_token="tok")
    svc._descartar_datos_personales(d)
    assert (d.partes_rut, d.texto_demanda, d.pdf_storage_key, d.monto, d.pjud_doc_token) == ([], None, "", None, None)


def test_priority_lists_are_bounded(client, db):
    """Verifier A1: at most 50 priority entries of up to 200 characters."""
    b = _con_busqueda(db, _dem(db))
    r = client.patch(f"{BASE}{TOKEN}/busquedas/{b.id}/prioridad", json={"prioridad_demandantes": ["x"] * 51})
    assert r.status_code == 422
    r = client.patch(f"{BASE}{TOKEN}/busquedas/{b.id}/prioridad", json={"prioridad_demandantes": ["x" * 201]})
    assert r.status_code == 422
