"""S29: confirm without the PDF; the PDF is read only on request.

S29.1 the confirmation opens each causa once (the modal) and never reads its PDF; a confirmed row
lacking only a PDF is no longer queue work, one lacking RUTs/parties is completed by its modal only.
S29.3 requested PDFs go first (oldest request first): search tribunal+day, modal, then the PDF at once
with the fresh token, parsed and stored (S27 code); then the por_confirmar confirmation. An unreadable
PDF is marked ``""`` after its one retry and the request is cleared.
"""

from datetime import date, datetime, timedelta

import pytest

from app.config import settings
from app.models.busqueda_publica import BusquedaPublica
from app.models.demanda_publica import CON_ABOGADO, CONFIRMADA, POR_CONFIRMAR, DemandaPublica
from app.models.tribunal_publico import TribunalPublico
from app.scrapper.pjud.exceptions import PJUDBlockedError
from app.services import pjud_busqueda_fecha as svc
from tests.services.test_pjud_busqueda_fecha import (  # noqa: F401
    HOY,
    TRIB,
    D,
    FakeAlmacen,
    FakeDriver,
    H,
    almacen,
    almacen_en_memoria,
)

AHORA = datetime(2026, 11, 27, 12, 30)  # 09:30 Chile
D24, D25, D26 = date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 26)
PDF = b"%PDF-1.4 demanda"
TEXTO = "Demanda por la suma de $ 2.000.000 pesos"
DOC_2, DOC_3 = "FAKE.JWT.DEMANDA-2", "FAKE.JWT.DEMANDA-3"
RUTS = [{"rol": "DDO.", "nombre": "N", "rut": "1-9"}]
LIT = [{"participante": "DDO.", "persona": "NATURAL", "nombre": "N"}]


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: TEXTO if data else "")
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 0, raising=False)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_TRIBUNAL_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)


class Registro(FakeDriver):
    """Records every PJUD action in order; a re-opened modal carries a fresh PDF token."""

    def __init__(self, *, fresco: str = "FAKE", **kw):
        kw.setdefault("pdf", PDF)
        super().__init__(**kw)
        self.eventos: list[str] = []
        self.fresco = fresco

    async def buscar(self, corte, tribunal, desde, hasta):
        self.eventos.append(f"buscar:{tribunal}:{desde.day}-{hasta.day}")
        return await super().buscar(corte, tribunal, desde, hasta)

    async def abrir_detalle(self, fila):
        self.eventos.append(f"modal:{fila.rol}")
        html = await super().abrir_detalle(fila)
        return html.replace("FAKE.JWT.DEMANDA-", f"{self.fresco}.JWT.DEMANDA-")

    async def descargar_demanda(self, valor):
        self.eventos.append(f"pdf:{valor}")
        return await super().descargar_demanda(valor)


def _catalogo(db):
    db.add(TribunalPublico(value="259", nombre=TRIB, actualizado_at=datetime.utcnow()))
    db.commit()


def _busq(db, desde=D, hasta=H):
    b = BusquedaPublica(desde=desde, hasta=hasta, tribunales=["259"], estado="pendiente")
    db.add(b)
    db.commit()
    return b


def _fila(db, rol, fecha=D25, *, estado=CONFIRMADA, partes=RUTS, clave=None, pedido=None):
    d = DemandaPublica(rol=rol, tribunal=TRIB, caratulado="x", fecha_ingreso=fecha,
                       litigantes=LIT if estado == CONFIRMADA else [], partes_rut=partes,
                       pdf_storage_key=clave, estado_confirmacion=estado, pdf_solicitado_at=pedido)
    db.add(d)
    db.commit()
    return d


async def _confirmar(db, drv, ahora=AHORA):
    return await svc.confirmar_pendientes(db, drv, hoy=HOY, ahora=ahora)


def _dem(db, rol):
    db.expire_all()
    return db.query(DemandaPublica).filter_by(rol=rol).one()


def _clave(d):
    return f"demandas-publicas/{d.id}.pdf"


# --- S29.1 confirmation without the PDF ----------------------------------------------------------
@pytest.mark.asyncio
async def test_confirmation_opens_the_modal_only_and_never_reads_the_pdf(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 1000)
    _catalogo(db)
    await svc.procesar_busqueda(db, Registro(), _busq(db), hoy=HOY, ahora=AHORA)
    listado = svc.acciones_usadas_hora(db, AHORA)
    drv = Registro()
    r = await _confirmar(db, drv)
    assert drv.pdfs == [] and not any(e.startswith("pdf:") for e in drv.eventos)
    assert sorted(drv.modales_abiertos) == ["C-1001-2026", "C-1002-2026", "C-1003-2026", "C-1004-2026"]
    # one PJUD action per causa (its modal) plus the tribunal search
    assert svc.acciones_usadas_hora(db, AHORA) - listado == len(drv.busquedas) + 4
    d2 = _dem(db, "C-1002-2026")
    assert d2.estado_confirmacion == CONFIRMADA and d2.partes_rut and d2.litigantes
    assert d2.pjud_doc_token == DOC_2 and d2.procedimiento == "Ejecutivo Obligación de Dar"
    assert (d2.texto_demanda, d2.monto, d2.pdf_storage_key, d2.pdf_solicitado_at) == (None, None, None, None)
    assert not d2.petitorio and almacen().objetos == {}
    assert (r["confirmadas"], r["con_abogado"], r["pdfs"]) == (2, 2, 0)
    assert svc.hay_por_confirmar(db) is False  # a confirmed row lacking only its PDF is not work
    drv2 = Registro()
    await _confirmar(db, drv2)
    assert drv2.eventos == []


@pytest.mark.asyncio
async def test_a_confirmed_row_lacking_only_its_pdf_is_not_auto_completed(db):
    _catalogo(db)
    _fila(db, "C-1002-2026")  # RUTs stored, no PDF, not requested
    assert svc.hay_por_confirmar(db) is False
    drv = Registro()
    await _confirmar(db, drv)
    assert drv.eventos == [] and _dem(db, "C-1002-2026").pdf_storage_key is None


@pytest.mark.asyncio
async def test_a_confirmed_row_lacking_ruts_is_completed_by_its_modal_only(db):
    _catalogo(db)
    _fila(db, "C-1003-2026", partes=None)
    drv = Registro(fresco="NUEVO")
    r = await _confirmar(db, drv)
    assert drv.eventos == ["buscar:259:25-25", "modal:C-1003-2026"]
    d = _dem(db, "C-1003-2026")
    assert {p["rut"] for p in d.partes_rut if p["rol"] == "DDO."} == {"88888888-8", "99999999-9"}
    assert d.pjud_doc_token == "NUEVO.JWT.DEMANDA-3"  # noqa: S105 — fake PJUD token
    assert (d.pdf_storage_key, d.texto_demanda) == (None, None)  # never marked: it can be requested later
    assert r["completadas"] == 1 and svc.hay_por_confirmar(db) is False


# --- S29.3 requested PDFs first ------------------------------------------------------------------
@pytest.mark.asyncio
async def test_requested_pdfs_go_first_oldest_request_first_then_the_confirmation(db):
    _catalogo(db)
    t = datetime(2026, 11, 27, 10, 0)
    _fila(db, "C-1002-2026", pedido=t + timedelta(minutes=5))
    _fila(db, "C-1003-2026", pedido=t)
    _fila(db, "C-1001-2026", D26, estado=POR_CONFIRMAR, partes=None)  # newest: first under S28.3 order
    drv = Registro(fresco="NUEVO")
    r = await _confirmar(db, drv)
    modales = [e for e in drv.eventos if e.startswith("modal:")]
    assert modales == ["modal:C-1003-2026", "modal:C-1002-2026", "modal:C-1001-2026"]
    i3, i2 = drv.eventos.index("modal:C-1003-2026"), drv.eventos.index("modal:C-1002-2026")
    assert drv.eventos[i3 + 1] == "pdf:NUEVO.JWT.DEMANDA-3"  # right after its modal, fresh token
    assert drv.eventos[i2 + 1] == "pdf:NUEVO.JWT.DEMANDA-2"
    assert drv.eventos[0].startswith("buscar:259:")  # the search of tribunal + day comes before
    assert [e for e in drv.eventos if e.startswith("pdf:")] == ["pdf:NUEVO.JWT.DEMANDA-3", "pdf:NUEVO.JWT.DEMANDA-2"]
    for rol in ("C-1002-2026", "C-1003-2026"):
        d = _dem(db, rol)
        assert d.pdf_storage_key == _clave(d) and almacen().objetos[_clave(d)] == PDF
        assert d.texto_demanda == TEXTO and d.monto == 2000000 and d.petitorio == []
        assert d.pdf_solicitado_at is None  # the request is cleared once stored
    assert _dem(db, "C-1001-2026").estado_confirmacion == CON_ABOGADO
    assert r["pdfs"] == 2
    drv2 = Registro()
    await _confirmar(db, drv2)
    assert drv2.eventos == [] and svc.hay_por_confirmar(db) is False


@pytest.mark.asyncio
async def test_a_requested_candidate_is_confirmed_and_its_pdf_read_or_dropped_if_it_has_a_lawyer(db):
    _catalogo(db)
    t = datetime(2026, 11, 27, 10, 0)
    _fila(db, "C-1002-2026", estado=POR_CONFIRMAR, partes=None, pedido=t)
    _fila(db, "C-1001-2026", D26, estado=POR_CONFIRMAR, partes=None, pedido=t + timedelta(minutes=1))
    drv = Registro()
    await _confirmar(db, drv)
    assert drv.eventos == ["buscar:259:25-25", "modal:C-1002-2026", f"pdf:{DOC_2}",
                           "buscar:259:25-26", "modal:C-1001-2026"]
    d2 = _dem(db, "C-1002-2026")
    assert (d2.estado_confirmacion, d2.pdf_storage_key, d2.pdf_solicitado_at) == (CONFIRMADA, _clave(d2), None)
    assert d2.partes_rut and d2.monto == 2000000
    d1 = _dem(db, "C-1001-2026")
    assert (d1.estado_confirmacion, d1.pdf_storage_key, d1.pdf_solicitado_at) == (CON_ABOGADO, "", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("pdf", [None, RuntimeError("docu.php timeout"), b"<html>expirado</html>"],
                         ids=["no-pdf", "error", "not-a-pdf"])
async def test_an_unreadable_requested_pdf_is_retried_once_then_marked_and_the_request_cleared(db, pdf):
    _catalogo(db)
    pedido = datetime(2026, 11, 27, 10, 0)
    _fila(db, "C-1002-2026", pedido=pedido)
    drv = Registro(pdf=pdf)
    await _confirmar(db, drv)
    d = _dem(db, "C-1002-2026")
    assert (d.pdf_storage_key, d.pdf_solicitado_at) == (None, pedido)  # kept for its one retry
    assert svc.pdf_estado(d) == "pedido" and svc.hay_por_confirmar(db) is True
    drv2 = Registro(pdf=pdf)
    await _confirmar(db, drv2, ahora=AHORA + timedelta(hours=1))
    assert drv2.eventos == ["buscar:259:25-25", "modal:C-1002-2026", f"pdf:{DOC_2}"]
    d = _dem(db, "C-1002-2026")
    assert (d.pdf_storage_key, d.pdf_solicitado_at) == (svc.SIN_PDF, None)
    assert svc.pdf_estado(d) == "no_disponible" and almacen().objetos == {}
    drv3 = Registro()
    await _confirmar(db, drv3, ahora=AHORA + timedelta(hours=2))
    assert drv3.eventos == [] and svc.hay_por_confirmar(db) is False


@pytest.mark.asyncio
async def test_a_requested_causa_pjud_no_longer_returns_is_marked_and_the_request_cleared(db):
    _catalogo(db)
    _fila(db, "C-9999-2026", pedido=datetime(2026, 11, 27, 10, 0))
    drv = Registro()
    await _confirmar(db, drv)
    assert drv.eventos == ["buscar:259:25-25"]
    d = _dem(db, "C-9999-2026")
    assert (d.pdf_storage_key, d.pdf_solicitado_at) == (svc.SIN_PDF, None)
    assert svc.hay_por_confirmar(db) is False


@pytest.mark.asyncio
async def test_an_upload_failure_keeps_the_request_and_counts_a_failure(db, monkeypatch):
    from app.services import storage_service

    _catalogo(db)
    pedido = datetime(2026, 11, 27, 10, 0)
    _fila(db, "C-1002-2026", pedido=pedido)
    roto = FakeAlmacen(fallo=RuntimeError("bucket down"))
    monkeypatch.setattr(storage_service, "get_storage_backend", lambda *a, **k: roto)
    r = await _confirmar(db, Registro())
    d = _dem(db, "C-1002-2026")
    assert (d.pdf_storage_key, d.pdf_solicitado_at, d.texto_demanda) == (None, pedido, TEXTO)
    assert r["fallos"] == 1 and svc.hay_por_confirmar(db) is True


@pytest.mark.asyncio
async def test_requested_pdfs_spend_the_hourly_budget_and_resume_next_hour(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 2)
    _catalogo(db)
    t = datetime(2026, 11, 27, 10, 0)
    _fila(db, "C-1002-2026", pedido=t)
    _fila(db, "C-1003-2026", pedido=t + timedelta(minutes=1))
    drv = Registro()
    r = await _confirmar(db, drv)
    assert r.get("tope_hora") is True
    assert drv.eventos == ["buscar:259:25-25", "modal:C-1002-2026", f"pdf:{DOC_2}"]
    assert svc.acciones_usadas_hora(db, AHORA) == 3  # the PDF is counted, never blocking a paid modal
    assert svc.confirmacion_con_presupuesto(db, HOY, AHORA) is False
    drv2 = Registro()
    await _confirmar(db, drv2, ahora=AHORA + timedelta(hours=1))
    assert drv2.eventos == ["buscar:259:25-25", "modal:C-1003-2026", f"pdf:{DOC_3}"]
    assert _dem(db, "C-1003-2026").pdf_solicitado_at is None and svc.hay_por_confirmar(db) is False


@pytest.mark.asyncio
async def test_a_pjud_block_on_a_requested_pdf_propagates_and_keeps_the_request(db):
    _catalogo(db)
    pedido = datetime(2026, 11, 27, 10, 0)
    _fila(db, "C-1002-2026", pedido=pedido)
    with pytest.raises(PJUDBlockedError):
        await _confirmar(db, Registro(pdf=PJUDBlockedError("La URL solicitada ha sido rechazada")))
    d = _dem(db, "C-1002-2026")
    assert (d.pdf_storage_key, d.pdf_solicitado_at) == (None, pedido)
    assert svc.hay_por_confirmar(db) is True


@pytest.mark.asyncio
async def test_three_failed_requests_in_a_row_brake_the_run(db):
    _catalogo(db)
    t = datetime(2026, 11, 27, 10, 0)
    for i, (rol, fecha) in enumerate([("C-1002-2026", D25), ("C-1003-2026", D25), ("C-1004-2026", D24),
                                      ("C-1001-2026", D26)]):
        _fila(db, rol, fecha, pedido=t + timedelta(minutes=i))
    drv = Registro(fail_modal=("C-1002-2026", "C-1003-2026", "C-1004-2026"))
    r = await _confirmar(db, drv)
    assert drv.modales_abiertos == ["C-1002-2026", "C-1003-2026", "C-1004-2026"] and r["fallos"] == 3
    assert {_dem(db, x).pdf_solicitado_at is not None for x in ("C-1001-2026", "C-1002-2026")} == {True}


# --- S29.4 pdf_estado ----------------------------------------------------------------------------
def test_pdf_estado_of_each_row(db):
    disponible = _fila(db, "C-1-2026", clave="demandas-publicas/1.pdf")
    pedido = _fila(db, "C-2-2026", pedido=datetime(2026, 11, 27, 10, 0))
    marcado = _fila(db, "C-3-2026", clave="")
    nada = _fila(db, "C-4-2026")
    assert [svc.pdf_estado(d) for d in (disponible, pedido, marcado, nada)] == [
        "disponible", "pedido", "no_disponible", None,
    ]
