"""S31: the export in the extractor's "Listado" format (7 text columns, one row per causa)."""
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
COLUMNAS = [
    "RUT DEMANDADO", "DV DEMANDADO", "NOMBRE DEMANDADO", "RUT DEMANDANTE", "NOMBRE DEMANDANTE", "URL PDF", "MONTO",
]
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


def _url(d):
    return f"{API}/api/v1/publico/demandas/{TOKEN}/pdf/{d.id}"


def test_s31_1_exactly_the_seven_columns_in_order_and_sheet_listado(client, db):
    b = _busq(db)
    _dem(db, b)
    _dem(db, b, "C-2-2026", lit=[], ruts=None, monto=None, pdf=None)
    body = _get(client, b)
    assert body["hoja"] == "Listado"
    assert body["columnas"] == COLUMNAS
    assert set(body) == {"hoja", "columnas", "items"}
    assert [list(item) for item in body["items"]] == [COLUMNAS, COLUMNAS]  # no ROL, tribunal, fecha, carátula
    vacia = _get(client, _busq(db))
    assert vacia == {"hoja": "Listado", "columnas": COLUMNAS, "items": []}


@pytest.mark.parametrize(
    ("rut_ddo", "rut_dte", "esperado"),
    [
        ("44.444.444-k", "55.555.555-5", ("44444444", "K", "555555555")),  # dots, dash, lowercase k
        ("8.888.888-K", "7654321-K", ("8888888", "K", "7654321K")),  # 7-digit body, DV K both sides
        ("11111111-1", "66.666.666-6", ("11111111", "1", "666666666")),  # no dots
    ],
)
def test_s31_2_rut_split_for_demandado_and_joined_for_demandante(client, db, rut_ddo, rut_dte, esperado):
    b = _busq(db)
    ruts = [{"rol": "DTE.", "nombre": "BANCO EJEMPLO S.A.", "rut": rut_dte},
            {"rol": "DDO.", "nombre": "FICTICIO UNO", "rut": rut_ddo}]
    _dem(db, b, ruts=ruts)
    _switch(db, 1)
    item = _get(client, b)["items"][0]
    assert (item["RUT DEMANDADO"], item["DV DEMANDADO"], item["RUT DEMANDANTE"]) == esperado


def test_s31_2_every_cell_is_text(client, db):
    b = _busq(db)
    _dem(db, b)
    _dem(db, b, "C-2-2026", lit=[], ruts=None, monto=None, pdf=None)
    _dem(db, b, "C-3-2026", monto=0, pdf="")
    _switch(db, 1)
    items = _get(client, b)["items"]
    assert len(items) == 3
    assert all(isinstance(v, str) for item in items for v in item.values())


def test_s31_3_one_row_per_causa_with_the_first_demandado_and_demandante(client, db):
    b = _busq(db)
    d = _dem(db, b)
    _switch(db, 1)
    assert _get(client, b)["items"] == [{
        "RUT DEMANDADO": "44444444", "DV DEMANDADO": "K", "NOMBRE DEMANDADO": "FICTICIO UNO",
        "RUT DEMANDANTE": "555555555", "NOMBRE DEMANDANTE": "BANCO EJEMPLO S.A.",
        "URL PDF": _url(d), "MONTO": "1500000",
    }]


def test_s31_3_an_unknown_party_leaves_its_cells_empty(client, db):
    b = _busq(db)
    solo_ddo = [{"participante": "DDO.", "persona": "NATURAL", "nombre": "FICTICIO UNO"}]
    _dem(db, b, lit=solo_ddo, ruts=[{"rol": "DDO.", "nombre": "FICTICIO UNO", "rut": "44.444.444-k"}])
    _dem(db, b, "C-2-2026", lit=[], ruts=None)  # neither party known
    _dem(db, b, "C-3-2026", ruts=[{"rol": "DDO.", "nombre": "FICTICIO UNO", "rut": "no es un rut"}])
    _switch(db, 1)
    items = _get(client, b)["items"]
    vacio = {"RUT DEMANDANTE": "", "NOMBRE DEMANDANTE": ""}
    assert {k: items[0][k] for k in vacio} == vacio
    assert (items[0]["RUT DEMANDADO"], items[0]["NOMBRE DEMANDADO"]) == ("44444444", "FICTICIO UNO")
    assert [items[1][k] for k in COLUMNAS[:5]] == ["", "", "", "", ""]
    # A malformed RUT is never guessed: empty RUT cells, the name stays.
    assert (items[2]["RUT DEMANDADO"], items[2]["DV DEMANDADO"], items[2]["RUT DEMANDANTE"]) == ("", "", "")
    assert items[2]["NOMBRE DEMANDADO"] == "FICTICIO UNO"


@pytest.mark.parametrize(("pdf", "monto", "url", "texto"), [
    (True, 1500000, True, "1500000"),
    (True, None, True, "0"),
    (None, None, False, "0"),  # not stored yet
    ("", 2000000, False, "2000000"),  # marked unreadable
])
def test_s31_4_url_only_when_stored_and_monto_digits_or_0(client, db, pdf, monto, url, texto):
    b = _busq(db)
    d = _dem(db, b, pdf=pdf, monto=monto)
    item = _get(client, b)["items"][0]
    assert item["URL PDF"] == (_url(d) if url else "")
    assert item["MONTO"] == texto


def test_s31_5_screen_filters_still_apply_and_switch_off_empties_rut_columns(client, db):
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

    def nombres(**params):
        return sorted(i["NOMBRE DEMANDADO"] for i in _get(client, b, **params)["items"])

    assert nombres() == ["DOS", "TRES", "UNO"]  # con_abogado never exported
    assert nombres(desde="2026-01-05", hasta="2026-01-05") == ["TRES", "UNO"]
    assert nombres(q="arica") == ["DOS", "TRES"]
    assert nombres(estado="nuevas") == ["DOS", "UNO"]
    assert nombres(estado="vistas") == ["TRES"]
    assert nombres(estado_confirmacion="por_confirmar") == ["DOS"]
    assert nombres(estado_confirmacion="confirmadas", q="arica") == ["TRES"]

    for valor in (None, 0, 2):  # only exactly 1 turns the RUT columns on
        if valor is not None:
            _switch(db, valor)
        for item in _get(client, b)["items"]:
            assert list(item) == COLUMNAS  # the columns stay
            assert (item["RUT DEMANDADO"], item["DV DEMANDADO"], item["RUT DEMANDANTE"]) == ("", "", "")
            assert item["NOMBRE DEMANDADO"]
    _switch(db, 1)
    assert {i["RUT DEMANDADO"] for i in _get(client, b)["items"]} == {"44444444"}
