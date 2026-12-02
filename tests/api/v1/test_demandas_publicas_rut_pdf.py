"""S24: export columns + RUT switch, no RUT on screen endpoints, /pdf/{id} auto-POST page."""
import hashlib
from datetime import date, datetime

import pytest

from app.config import settings
from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import DemandaPublica
from app.models.public_link_token import PublicLinkToken
from app.scrapper.pjud.publico_fecha import PUBLICO_DOCU_URL
from app.services import app_settings

BASE = "/api/v1/publico/demandas/"
TOKEN = "tok-secret-value-for-tests"
INVALID = {"detail": "Link no válido."}
RUT_DDO, RUT_DTE = "66666666-6", "33333333-3"
PJUD_TOKEN = "FAKE.JWT.DEMANDA-2"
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
COLUMNAS = ["rut_demandado", "nombre_demandado", "rut_demandante", "nombre_demandante", "url_pdf", "monto", "rol", "tribunal"]


@pytest.fixture(autouse=True)
def _link(db):
    db.add(PublicLinkToken(purpose="demandas_publicas", token_hash=hashlib.sha256(TOKEN.encode()).hexdigest()))
    db.commit()


def _dem(db, rol="C-1-2026", token=PJUD_TOKEN, monto=1500000, ruts=RUTS):
    d = DemandaPublica(
        rol=rol, tribunal="1º Juzgado", caratulado="A / B", fecha_ingreso=date(2026, 11, 1), litigantes=LIT,
        partes_rut=ruts, pjud_doc_token=token, monto=monto, texto_demanda="texto",
    )
    db.add(d)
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


def test_export_has_the_nine_columns(client, db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_API_BASE_URL", "https://api.example.test/", raising=False)
    d = _dem(db)
    _switch(db, 1)
    item = _item(client, _con_busqueda(db, d))
    assert item["rut_demandado"] == f"{RUT_DDO} / 77777777-7"
    assert item["nombre_demandado"] == "FICTICIO UNO / FICTICIO DOS"
    assert item["rut_demandante"] == RUT_DTE and item["nombre_demandante"] == "BANCO EJEMPLO S.A."
    assert item["url_pdf"] == f"https://api.example.test/api/v1/publico/demandas/{TOKEN}/pdf/{d.id}"
    assert item["monto"] == 1500000
    assert (item["rol"], item["tribunal"], item["fecha_ingreso"]) == ("C-1-2026", "1º Juzgado", "2026-11-01")
    assert all(c in item for c in COLUMNAS)


def test_export_url_falls_back_to_request_base(client, db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_API_BASE_URL", "", raising=False)
    d = _dem(db)
    url = _item(client, _con_busqueda(db, d))["url_pdf"]
    assert url.endswith(f"/api/v1/publico/demandas/{TOKEN}/pdf/{d.id}") and url.startswith("http")


@pytest.mark.parametrize("valor", [None, 0, 2])
def test_ruts_empty_unless_switch_is_exactly_1(client, db, valor):
    d = _dem(db)
    if valor is not None:
        _switch(db, valor)
    item = _item(client, _con_busqueda(db, d))
    assert item["rut_demandado"] == "" and item["rut_demandante"] == ""
    assert item["nombre_demandado"] == "FICTICIO UNO / FICTICIO DOS"  # columns exist, names stay


def test_no_token_means_empty_url_and_no_monto_is_null(client, db):
    d = _dem(db, token=None, monto=None, ruts=None)
    item = _item(client, _con_busqueda(db, d))
    assert item["url_pdf"] in (None, "") and item["monto"] is None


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


# --- /pdf/{id} ------------------------------------------------------------------------------------
def test_pdf_page_auto_posts_to_docu_php_with_the_stored_token(client, db):
    d = _dem(db)
    r = client.get(f"{BASE}{TOKEN}/pdf/{d.id}")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert r.headers["x-robots-tag"] == "noindex, nofollow" and r.headers["cache-control"] == "no-store"
    assert 'method="post"' in r.text.lower()
    assert f'action="{PUBLICO_DOCU_URL}"' in r.text
    assert f'name="valorEncTxtDmda" value="{PJUD_TOKEN}"' in r.text
    assert ".submit()" in r.text
    assert TOKEN not in r.text  # the secret link is not echoed


def test_pdf_page_escapes_the_token(client, db):
    d = _dem(db, token='a"><script>x</script>')
    r = client.get(f"{BASE}{TOKEN}/pdf/{d.id}")
    assert "<script>x</script>" not in r.text and "&quot;" in r.text


def test_pdf_404_for_bad_link_unknown_demanda_or_missing_token(client, db):
    d = _dem(db)
    sin = _dem(db, rol="C-2-2026", token=None)
    for url in (f"{BASE}nope/pdf/{d.id}", f"{BASE}{TOKEN}/pdf/9999", f"{BASE}{TOKEN}/pdf/{sin.id}"):
        r = client.get(url)
        assert r.status_code == 404 and r.json() == INVALID, url
        assert r.headers["x-robots-tag"] == "noindex, nofollow" and r.headers["cache-control"] == "no-store"


def test_pdf_revoked_link_404(client, db):
    d = _dem(db)
    link = db.query(PublicLinkToken).one()
    link.revoked_at = datetime.utcnow()
    db.commit()
    assert client.get(f"{BASE}{TOKEN}/pdf/{d.id}").json() == INVALID


def test_existing_detail_route_still_works(client, db):
    d = _dem(db)
    assert client.get(f"{BASE}{TOKEN}/{d.id}").json()["rol"] == "C-1-2026"
