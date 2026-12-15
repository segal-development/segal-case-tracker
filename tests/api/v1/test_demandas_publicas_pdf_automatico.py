"""S30.5: the PDF link works as soon as the automatic queue stores the PDF; no link otherwise.

S33.2 removes ``URL PDF`` / ``MONTO`` from the export (the PDFs travel in the S33.4 ZIP), so these tests
now check the stored-PDF link through ``pdf_estado`` (list) and ``/pdf/{id}``, and that the export row stays
the four S33.2 columns.
"""
import hashlib
from datetime import date, datetime

import pytest

from app.config import settings
from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import DemandaPublica
from app.models.public_link_token import PublicLinkToken
from app.models.tribunal_publico import TribunalPublico
from app.services import pjud_busqueda_fecha as svc
from tests.services.test_pjud_busqueda_fecha import HOY, TRIB, almacen, almacen_en_memoria  # noqa: F401
from tests.services.test_pjud_busqueda_pdf_pedido import AHORA, D25, D26, RUTS, Registro

BASE = "/api/v1/publico/demandas/"
TOKEN = "tok-secret-value-for-tests"
LIT = [{"participante": "DDO.", "persona": "NATURAL", "nombre": "N"}]


@pytest.fixture(autouse=True)
def _cfg(db, monkeypatch):
    db.add(PublicLinkToken(purpose="demandas_publicas", token_hash=hashlib.sha256(TOKEN.encode()).hexdigest()))
    db.add(TribunalPublico(value="259", nombre=TRIB, actualizado_at=datetime.utcnow()))
    db.commit()
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: "Demanda por la suma de $ 2.000.000 pesos")
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 0, raising=False)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)


def _confirmadas(db, *filas):
    b = BusquedaPublica(desde=date(2026, 11, 24), hasta=date(2026, 11, 26), tribunales=["259"], estado="lista",
                        creada_at=datetime(2026, 11, 26))
    db.add(b)
    db.flush()
    out = {}
    for rol, fecha in filas:
        d = DemandaPublica(rol=rol, tribunal=TRIB, caratulado="BANCO / N", fecha_ingreso=fecha, litigantes=LIT,
                           partes_rut=RUTS)
        db.add(d)
        db.flush()
        db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=d.id))
        out[rol] = d
    db.commit()
    return b, out


def _export(client, b):
    return client.get(f"{BASE}{TOKEN}/export?busqueda_id={b.id}").json()["items"]


COLUMNAS = ["ROL", "FECHA", "CARATULADO", "TRIBUNAL"]


def _pdf_estado(client, d):
    """S31.1 drops ``pdf_estado`` from the export; the list endpoint still carries it (S29.4)."""
    return {i["id"]: i["pdf_estado"] for i in client.get(BASE + TOKEN).json()["items"]}[d.id]


@pytest.mark.asyncio
async def test_the_link_appears_once_the_automatic_queue_stores_the_pdf_and_stays_empty_otherwise(client, db):
    b, filas = _confirmadas(db, ("C-1001-2026", D26), ("C-1002-2026", D25))
    d1, d2 = filas["C-1001-2026"], filas["C-1002-2026"]
    assert (_pdf_estado(client, d1), _pdf_estado(client, d2)) == (None, None)
    await svc.descargar_pdfs_automaticos(db, Registro(fail_modal=("C-1001-2026",)), hoy=HOY, ahora=AHORA)
    items = _export(client, b)
    assert sorted(i["ROL"] for i in items) == ["C-1001-2026", "C-1002-2026"]
    assert all(list(i) == COLUMNAS for i in items)  # no URL PDF nor MONTO in the S33.2 sheet
    assert _pdf_estado(client, d2) == "disponible"
    assert _pdf_estado(client, d1) is None  # backed off: no link either
    assert client.get(f"{BASE}{TOKEN}/pdf/{d1.id}").status_code == 404
    db.expire_all()
    assert db.get(DemandaPublica, d2.id).monto == 2000000  # the extractor still runs
    r = client.get(f"{BASE}{TOKEN}/pdf/{d2.id}")
    assert r.status_code == 200 and r.content == b"%PDF-1.4 demanda"


def test_preserve_a_confirmed_row_without_a_stored_pdf_has_no_link(client, db):
    b, filas = _confirmadas(db, ("C-1002-2026", D25))
    filas["C-1002-2026"].pjud_doc_token = "FAKE.JWT.DEMANDA-2"  # noqa: S105 — a PJUD token alone is no link
    db.commit()
    [item] = _export(client, b)
    assert list(item) == COLUMNAS
    assert _pdf_estado(client, filas["C-1002-2026"]) is None
    assert client.get(f"{BASE}{TOKEN}/pdf/{filas['C-1002-2026'].id}").status_code == 404
