"""S33 public API: C-only 4-column Excel (S33.1/S33.2), ZIP per search (S33.4), C-only progress."""

import hashlib
import io
import zipfile
from datetime import date, datetime, timedelta

import pytest

from app.api.deps import PROCURADOR_ALLOWED
from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import CON_ABOGADO, CONFIRMADA, POR_CONFIRMAR, DemandaPublica
from app.models.public_link_token import PublicLinkToken
from app.models.tribunal_publico import TribunalPublico
from app.services import demandas_zip as dz
from tests.services.test_pjud_busqueda_fecha import almacen, almacen_en_memoria  # noqa: F401

BASE = "/api/v1/publico/demandas/"
TOKEN = "tok-secret-value-for-tests"  # noqa: S105 — fake link token
INVALID = {"detail": "Link no válido."}
TRIB = "1º Juzgado Civil de Santiago"
COLUMNAS = ["ROL", "FECHA", "CARATULADO", "TRIBUNAL"]
PDF = b"%PDF-1.4 demanda"


@pytest.fixture
def link(db):
    row = PublicLinkToken(purpose="demandas_publicas", token_hash=hashlib.sha256(TOKEN.encode()).hexdigest())
    db.add(row)
    db.commit()
    return row


@pytest.fixture(autouse=True)
def catalogo(db):
    db.add(TribunalPublico(value="259", nombre=TRIB, actualizado_at=datetime(2026, 11, 29, 8, 0)))
    db.commit()


def _busq(db, **kw):
    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 30), tribunales=["259"], estado="lista",
                        creada_at=datetime(2026, 11, 30, 10, 0), **kw)
    db.add(b)
    db.commit()
    return b


def _dem(db, b, rol, *, estado=CONFIRMADA, fecha: date | None = date(2026, 11, 5), caratulado="BANCO / PEREZ", pdf=False,
         tribunal=TRIB):
    d = DemandaPublica(rol=rol, tribunal=tribunal, caratulado=caratulado, fecha_ingreso=fecha, litigantes=[],
                       estado_confirmacion=estado)
    db.add(d)
    db.flush()
    if pdf:
        d.pdf_storage_key = f"demandas-publicas/{d.id}.pdf"
        almacen().objetos[d.pdf_storage_key] = PDF
    db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=d.id))
    db.commit()
    return d


def _headers_ok(r):
    assert r.headers["x-robots-tag"] == "noindex, nofollow"
    assert r.headers["cache-control"] == "no-store"


def _export(client, b, qs=""):
    return client.get(f"{BASE}{TOKEN}/export?busqueda_id={b.id}{qs}")


def _zip_url(b_id, token=TOKEN):
    return f"{BASE}{token}/busquedas/{b_id}/zip"


# --- S33.2 the 4-column Excel ---------------------------------------------------------------------------
def test_export_has_exactly_the_four_text_columns(client, db, link):
    b = _busq(db)
    _dem(db, b, "C-12-2026", fecha=date(2026, 11, 3), caratulado="COOP / ROJAS")
    _dem(db, b, "C-13-2026", fecha=None, caratulado="BANCO / SOTO")
    r = _export(client, b)
    assert r.status_code == 200
    body = r.json()
    assert (body["hoja"], body["columnas"]) == ("Listado", COLUMNAS)
    assert body["items"] == [
        {"ROL": "C-12-2026", "FECHA": "03/11/2026", "CARATULADO": "COOP / ROJAS", "TRIBUNAL": TRIB},
        {"ROL": "C-13-2026", "FECHA": "", "CARATULADO": "BANCO / SOTO", "TRIBUNAL": TRIB},
    ]
    assert all(list(i) == COLUMNAS and all(isinstance(v, str) for v in i.values()) for i in body["items"])
    _headers_ok(r)


def test_export_lists_every_c_causa_and_no_other_letter(client, db, link):
    """S33.1/S33.2: one row per C causa of the search, with or without a lawyer (its PDF is in the ZIP)."""
    b = _busq(db)
    _dem(db, b, "C-1-2026")
    _dem(db, b, "C-2-2026", estado=POR_CONFIRMAR)
    _dem(db, b, "C-3-2026", estado=CON_ABOGADO)
    _dem(db, b, "E-4-2026")
    _dem(db, b, "V-5-2026", estado=POR_CONFIRMAR)
    roles = sorted(i["ROL"] for i in _export(client, b).json()["items"])
    assert roles == ["C-1-2026", "C-2-2026", "C-3-2026"]


def test_preserve_the_screen_filters_still_apply_to_the_export(client, db, link):
    b = _busq(db)
    _dem(db, b, "C-1-2026", fecha=date(2026, 11, 5))
    _dem(db, b, "C-2-2026", fecha=date(2026, 11, 6), estado=POR_CONFIRMAR, tribunal="Juzgado de Arica")

    def roles(qs):
        return [i["ROL"] for i in _export(client, b, qs).json()["items"]]

    assert roles("&desde=2026-11-06") == ["C-2-2026"]
    assert roles("&q=arica") == ["C-2-2026"]
    assert roles("&estado_confirmacion=confirmadas") == ["C-1-2026"]
    assert roles("&estado_confirmacion=por_confirmar") == ["C-2-2026"]


# --- S33.1 progress counts only C causas ------------------------------------------------------------------
def test_progress_and_counts_ignore_other_letters(client, db, link):
    b = _busq(db)
    _dem(db, b, "C-1-2026", estado=POR_CONFIRMAR)
    _dem(db, b, "C-2-2026", pdf=True)
    _dem(db, b, "C-3-2026", estado=CON_ABOGADO)  # no PDF yet: still work (S33.3)
    _dem(db, b, "E-4-2026", estado=POR_CONFIRMAR)
    _dem(db, b, "V-5-2026")
    item = client.get(BASE + TOKEN + "/busquedas").json()["items"][0]
    assert item["progreso"] == {"total": 3, "confirmadas": 1, "con_pdf": 1, "pendientes": 2}
    assert (item["confirmadas"], item["por_confirmar"], item["con_abogado"]) == (1, 1, 1)


# --- S33.4 ZIP ----------------------------------------------------------------------------------------------
def test_post_zip_answers_202_and_builds_it_in_the_background(client, db, link):
    b = _busq(db)
    _dem(db, b, "C-1-2026", pdf=True)
    _dem(db, b, "E-2-2026", pdf=True)
    r = client.post(_zip_url(b.id))
    assert r.status_code == 202
    assert r.json()["id"] == b.id and r.json()["zip_estado"] == dz.ZIP_PREPARANDO
    _headers_ok(r)
    db.expire_all()
    b = db.get(BusquedaPublica, b.id)  # the background task already ran (TestClient runs it inline)
    assert (b.zip_estado, b.zip_pdfs) == (dz.ZIP_LISTA, 1)
    item = client.get(BASE + TOKEN + "/busquedas").json()["items"][0]
    assert (item["zip_estado"], item["zip_pdfs"], item["zip_bytes"]) == (dz.ZIP_LISTA, 1, b.zip_bytes)
    assert item["zip_generado_at"] is not None
    assert "zip_storage_key" not in item


def test_get_zip_downloads_the_ready_file_only_through_the_link(client, db, link):
    b = _busq(db)
    _dem(db, b, "C-1-2026", pdf=True)
    client.post(_zip_url(b.id))
    r = client.get(_zip_url(b.id))
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"
    assert r.headers["content-disposition"] == f'attachment; filename="busqueda-{b.id}.zip"'
    _headers_ok(r)
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert sorted(zf.namelist()) == ["C-1-2026_1o_Juzgado_Civil_de_Santiago.pdf", "listado.xlsx"]


def test_post_zip_while_preparing_is_409(client, db, link):
    b = _busq(db, zip_estado=dz.ZIP_PREPARANDO, zip_generado_at=datetime.utcnow())
    r = client.post(_zip_url(b.id))
    assert r.status_code == 409 and r.json() == {"detail": dz.ZIP_EN_PREPARACION}
    _headers_ok(r)


def test_get_zip_states_without_a_file(client, db, link):
    nunca = _busq(db)
    r = client.get(_zip_url(nunca.id))
    assert r.status_code == 404 and r.json() == {"detail": dz.ZIP_NO_PREPARADO}
    _headers_ok(r)
    preparando = _busq(db, zip_estado=dz.ZIP_PREPARANDO, zip_generado_at=datetime.utcnow())
    r = client.get(_zip_url(preparando.id))
    assert r.status_code == 409 and r.json() == {"detail": dz.ZIP_EN_PREPARACION}
    fallido = _busq(db, zip_estado=dz.ZIP_ERROR, zip_generado_at=datetime.utcnow())
    r = client.get(_zip_url(fallido.id))
    assert r.status_code == 409 and r.json() == {"detail": dz.ZIP_FALLIDO}
    borrado = _busq(db, zip_estado=dz.ZIP_LISTA, zip_generado_at=datetime.utcnow() - timedelta(days=91),
                    zip_storage_key="demandas-publicas/zips/999.zip", zip_bytes=10, zip_pdfs=1)
    r = client.get(_zip_url(borrado.id))  # the object is gone (90-day bucket rule)
    assert r.status_code == 404 and r.json() == {"detail": dz.ZIP_NO_PREPARADO}


def test_zip_of_an_unknown_search_is_404(client, db, link):
    for r in (client.post(_zip_url(999)), client.get(_zip_url(999))):
        assert r.status_code == 404 and r.json() == {"detail": "Búsqueda no encontrada."}


def test_zip_with_an_invalid_or_revoked_link_is_404(client, db, link):
    b = _busq(db)
    _dem(db, b, "C-1-2026", pdf=True)
    for r in (client.post(_zip_url(b.id, "nope")), client.get(_zip_url(b.id, "nope"))):
        assert r.status_code == 404 and r.json() == INVALID
        _headers_ok(r)
    db.expire_all()
    assert db.get(BusquedaPublica, b.id).zip_estado is None  # nothing started
    client.post(_zip_url(b.id))
    link.revoked_at = datetime.utcnow()
    db.commit()
    r = client.get(_zip_url(b.id))
    assert r.status_code == 404 and r.json() == INVALID


def test_zip_routes_are_allow_listed_for_procuradores():
    assert ("POST", "/publico/demandas/{token}/busquedas/{busqueda_id}/zip") in PROCURADOR_ALLOWED
    assert ("GET", "/publico/demandas/{token}/busquedas/{busqueda_id}/zip") in PROCURADOR_ALLOWED
