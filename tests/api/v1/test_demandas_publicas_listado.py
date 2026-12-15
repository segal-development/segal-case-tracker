"""S33.2 (supersedes S31): the export's "Listado" sheet: ROL, FECHA, CARATULADO, TRIBUNAL, every cell text.

The S31 tests here (7 columns, RUT split/join, URL PDF, MONTO, RUT switch) were rewritten for S33.2: the
sheet has no RUT nor any other personal column, so the RUT switch no longer changes the export.
"""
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
TOKEN = "tok-secret-value-for-tests"  # noqa: S105 — test-only link token
API = "https://api.example.test"
COLUMNAS = ["ROL", "FECHA", "CARATULADO", "TRIBUNAL"]
# Fictitious parties only (no real person or company data).
LIT = [
    {"participante": "DTE.", "persona": "JURIDICA", "nombre": "BANCO EJEMPLO S.A."},
    {"participante": "DTE.", "persona": "JURIDICA", "nombre": "OTRO DEMANDANTE FICTICIO"},
    {"participante": "AB.DTE", "persona": "NATURAL", "nombre": "ABOGADO FICTICIO"},
    {"participante": "DDO.", "persona": "NATURAL", "nombre": "FICTICIO UNO"},
    {"participante": "DDO.", "persona": "NATURAL", "nombre": "FICTICIO DOS"},
]
RUTS = [
    {"rol": "DTE.", "nombre": "BANCO EJEMPLO S.A.", "rut": "55.555.555-5"},
    {"rol": "DTE.", "nombre": "OTRO DEMANDANTE FICTICIO", "rut": "33333333-3"},
    {"rol": "AB.DTE", "nombre": "ABOGADO FICTICIO", "rut": "22222222-2"},
    {"rol": "DDO.", "nombre": "FICTICIO UNO", "rut": "44.444.444-k"},
    {"rol": "DDO.", "nombre": "FICTICIO DOS", "rut": "77777777-7"},
]


@pytest.fixture(autouse=True)
def _cfg(db, monkeypatch):
    db.add(PublicLinkToken(purpose="demandas_publicas", token_hash=hashlib.sha256(TOKEN.encode()).hexdigest()))
    db.commit()
    monkeypatch.setattr(settings, "PUBLICO_API_BASE_URL", API + "/", raising=False)


def _busq(db):
    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["1"], estado="lista",
                        creada_at=datetime(2026, 11, 30))
    db.add(b)
    db.commit()
    return b


def _dem(db, b, rol: str = "C-1-2026", *, lit: list = LIT, ruts: list | None = RUTS, monto: int | None = 1500000,
         pdf: bool | str | None = True, fecha: date = date(2026, 11, 1), tribunal: str = "1º Juzgado",
         estado: str | None = None):
    """``pdf=True`` stores PDF bytes in the in-memory storage and keeps the key; ``""``/None as given."""
    d = DemandaPublica(rol=rol, tribunal=tribunal, caratulado="A / B", fecha_ingreso=fecha, litigantes=lit,
                       partes_rut=ruts, monto=monto, texto_demanda="texto",
                       **({"estado_confirmacion": estado} if estado else {}))
    db.add(d)
    db.flush()
    if pdf is True:
        d.pdf_storage_key = f"demandas-publicas/{d.id}.pdf"
        almacen().upload(b"%PDF-1.4", d.pdf_storage_key, "application/pdf")
    else:
        d.pdf_storage_key = pdf
    db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=d.id))
    db.commit()
    return d


def _switch(db, v):
    app_settings.set_int(db, app_settings.KEY_DEMANDAS_RUT_EN_EXCEL, v)
    db.commit()


def _get(client, b, **params):
    r = client.get(f"{BASE}{TOKEN}/export", params={"busqueda_id": b.id, **params})
    assert r.status_code == 200
    return r.json()


def test_s33_2_exactly_the_four_columns_in_order_and_sheet_listado(client, db):
    """Was ``test_s31_1_exactly_the_seven_columns_in_order_and_sheet_listado``."""
    b = _busq(db)
    _dem(db, b)
    _dem(db, b, "C-2-2026", lit=[], ruts=None, monto=None, pdf=None)
    body = _get(client, b)
    assert body["hoja"] == "Listado"
    assert body["columnas"] == COLUMNAS
    assert set(body) == {"hoja", "columnas", "items"}
    assert [list(item) for item in body["items"]] == [COLUMNAS, COLUMNAS]
    vacia = _get(client, _busq(db))
    assert vacia == {"hoja": "Listado", "columnas": COLUMNAS, "items": []}


@pytest.mark.parametrize("switch", [None, 0, 1])
def test_s33_2_no_rut_nor_personal_column_whatever_the_switch(client, db, switch):
    """Was ``test_s31_2_rut_split_for_demandado_and_joined_for_demandante``: S33.2 exports no RUT."""
    b = _busq(db)
    _dem(db, b)
    if switch is not None:
        _switch(db, switch)
    r = client.get(f"{BASE}{TOKEN}/export", params={"busqueda_id": b.id})
    assert r.status_code == 200
    for fragmento in ("44444444", "44.444.444", "555555555", "55.555.555", "FICTICIO", "BANCO EJEMPLO"):
        assert fragmento not in r.text


def test_s33_2_every_cell_is_text(client, db):
    """Was ``test_s31_2_every_cell_is_text`` (same rule, the four S33.2 columns)."""
    b = _busq(db)
    _dem(db, b)
    _dem(db, b, "C-2-2026", lit=[], ruts=None, monto=None, pdf=None)
    _dem(db, b, "C-3-2026", monto=0, pdf="")
    _switch(db, 1)
    items = _get(client, b)["items"]
    assert len(items) == 3
    assert all(isinstance(v, str) for item in items for v in item.values())


def test_s33_2_one_row_per_c_causa_with_rol_fecha_caratulado_tribunal(client, db):
    """Was ``test_s31_3_one_row_per_causa_with_the_first_demandado_and_demandante``."""
    b = _busq(db)
    _dem(db, b, fecha=date(2026, 11, 2))
    assert _get(client, b)["items"] == [
        {"ROL": "C-1-2026", "FECHA": "02/11/2026", "CARATULADO": "A / B", "TRIBUNAL": "1º Juzgado"},
    ]


@pytest.mark.parametrize(("pdf", "monto"), [(True, 1500000), (None, None), ("", 2000000)])
def test_s33_2_no_url_pdf_nor_monto(client, db, pdf, monto):
    """Was ``test_s31_4_url_only_when_stored_and_monto_digits_or_0``: the PDFs now travel in the ZIP
    (S33.4), so the sheet carries neither the link nor the monto."""
    b = _busq(db)
    _dem(db, b, pdf=pdf, monto=monto)
    r = client.get(f"{BASE}{TOKEN}/export", params={"busqueda_id": b.id})
    assert list(r.json()["items"][0]) == COLUMNAS
    assert "/pdf/" not in r.text and str(monto or "x") not in r.text


def test_s33_2_screen_filters_still_apply(client, db):
    """Was ``test_s31_5_screen_filters_still_apply_and_switch_off_empties_rut_columns``. S33.1: every C
    causa of the search is listed, con_abogado included (its PDF is in the ZIP too); no RUT whatever
    the switch."""
    b = _busq(db)

    def lit(nombre):
        return [{"participante": "DDO.", "persona": "NATURAL", "nombre": nombre}]

    def ruts(nombre):
        return [{"rol": "DDO.", "nombre": nombre, "rut": "44.444.444-k"}]

    _dem(db, b, "C-1-2026", lit=lit("UNO"), ruts=ruts("UNO"), fecha=date(2026, 1, 5), tribunal="Juzgado Civil")
    _dem(db, b, "C-2-2026", lit=lit("DOS"), ruts=ruts("DOS"), fecha=date(2026, 1, 6), tribunal="Juzgado de Arica",
         estado="por_confirmar")
    tres = _dem(db, b, "C-3-2026", lit=lit("TRES"), ruts=ruts("TRES"), fecha=date(2026, 1, 5),
                tribunal="Juzgado de Arica")
    tres.vista_at = datetime(2026, 12, 1)
    db.commit()
    _dem(db, b, "C-4-2026", lit=lit("CUATRO"), ruts=ruts("CUATRO"), estado="con_abogado")

    def roles(**params):
        return sorted(i["ROL"] for i in _get(client, b, **params)["items"])

    assert roles() == ["C-1-2026", "C-2-2026", "C-3-2026", "C-4-2026"]  # S33.1: con_abogado too
    assert roles(desde="2026-01-05", hasta="2026-01-05") == ["C-1-2026", "C-3-2026"]
    assert roles(q="arica") == ["C-2-2026", "C-3-2026"]
    assert roles(estado="nuevas") == ["C-1-2026", "C-2-2026", "C-4-2026"]
    assert roles(estado="vistas") == ["C-3-2026"]
    assert roles(estado_confirmacion="por_confirmar") == ["C-2-2026"]
    assert roles(estado_confirmacion="confirmadas", q="arica") == ["C-3-2026"]
    _switch(db, 1)
    assert all(list(i) == COLUMNAS for i in _get(client, b)["items"])  # the RUT switch adds nothing
