"""S30: automatic PDF queue after the confirmation (lowest priority).

S30.1 every ``confirmada_sin_abogado`` causa without a stored PDF is queued (existing rows and new ones).
S30.2 the queue reads the PDF with a fresh modal, stores it (S27 path) and runs the extractor.
S30.3 it never runs while ``por_confirmar`` candidates or manual requests (S29) are queued; priority
tribunals/demandantes first, then the newest; inside the hourly ledger and the PJUD block.
S30.4 a failed causa backs off and the next one proceeds.
"""

from datetime import datetime, timedelta

import pytest

from app.config import settings
from app.models.busqueda_publica import BusquedaPublica, BusquedaPublicaDemanda
from app.models.demanda_publica import CON_ABOGADO, CONFIRMADA, POR_CONFIRMAR, DemandaPublica
from app.models.tribunal_publico import TribunalPublico
from app.scrapper.pjud.exceptions import PJUDBlockedError
from app.services import pjud_busqueda_fecha as svc
from tests.services.test_pjud_busqueda_fecha import (  # noqa: F401
    HOY,
    TRIB,
    FakeAlmacen,
    almacen,
    almacen_en_memoria,
)
from tests.services.test_pjud_busqueda_pdf_pedido import AHORA, D24, D25, D26, DOC_2, PDF, RUTS, Registro

TEXTO = (
    "EN LO PRINCIPAL: demanda ejecutiva; PRIMER OTROSÍ: acompaña documentos.\n\n"
    "Demanda por la suma de $ 2.000.000 pesos"
)
PETITORIO = [
    {"titulo": "EN LO PRINCIPAL", "texto": "demanda ejecutiva"},
    {"titulo": "PRIMER OTROSÍ", "texto": "acompaña documentos"},
]
DOC_1, DOC_4 = "FAKE.JWT.DEMANDA-1", "FAKE.JWT.DEMANDA-4"
LIT = [{"participante": "DDO.", "persona": "NATURAL", "nombre": "N"}]


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: TEXTO if data else "")
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 0, raising=False)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_TRIBUNAL_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)


class PorDoc(Registro):
    """``Registro`` whose PDF read fails (or comes back unreadable) only for the given tokens."""

    def __init__(self, *, malos=(), **kw):
        super().__init__(**kw)
        self.malos = set(malos)

    async def descargar_demanda(self, valor):
        if valor in self.malos:
            self.eventos.append(f"pdf:{valor}")
            return None
        return await super().descargar_demanda(valor)


def _catalogo(db):
    db.add(TribunalPublico(value="259", nombre=TRIB, actualizado_at=datetime.utcnow()))
    db.commit()


def _fila(db, rol, fecha=D25, *, estado=CONFIRMADA, partes=RUTS, clave=None, pedido=None, caratulado="x"):
    d = DemandaPublica(rol=rol, tribunal=TRIB, caratulado=caratulado, fecha_ingreso=fecha,
                       litigantes=LIT if estado == CONFIRMADA else [], partes_rut=partes,
                       pdf_storage_key=clave, estado_confirmacion=estado, pdf_solicitado_at=pedido)
    db.add(d)
    db.commit()
    return d


async def _auto(db, drv, ahora=AHORA):
    return await svc.descargar_pdfs_automaticos(db, drv, hoy=HOY, ahora=ahora)


async def _confirmar(db, drv, ahora=AHORA):
    return await svc.confirmar_pendientes(db, drv, hoy=HOY, ahora=ahora)


def _dem(db, rol):
    db.expire_all()
    return db.query(DemandaPublica).filter_by(rol=rol).one()


def _clave(d):
    return f"demandas-publicas/{d.id}.pdf"


def _modales(drv):
    return [e for e in drv.eventos if e.startswith("modal:")]


# --- S30.1 what enters the queue -----------------------------------------------------------------
@pytest.mark.asyncio
async def test_only_confirmed_rows_without_a_pdf_are_picked(db):
    _catalogo(db)
    _fila(db, "C-1002-2026")  # confirmed, no PDF: picked
    _fila(db, "C-1003-2026", clave="demandas-publicas/otro.pdf")  # already stored
    _fila(db, "C-1004-2026", D24, clave="")  # marked unreadable / not returned
    _fila(db, "C-1001-2026", D26, estado=CON_ABOGADO, partes=[])  # con_abogado, key NULL
    _fila(db, "C-9001-2026", D26, estado=POR_CONFIRMAR, partes=[])  # por_confirmar "no disponible", key NULL
    assert svc.hay_por_confirmar(db) is False
    assert svc.hay_pdf_automatico(db, AHORA) is True
    drv = Registro(fresco="NUEVO")
    r = await _auto(db, drv)
    assert drv.eventos == ["buscar:259:25-25", "modal:C-1002-2026", "pdf:NUEVO.JWT.DEMANDA-2"]
    assert r["pdfs"] == 1
    assert _dem(db, "C-1003-2026").pdf_storage_key == "demandas-publicas/otro.pdf"
    assert (_dem(db, "C-1001-2026").pdf_storage_key, _dem(db, "C-9001-2026").pdf_storage_key) == (None, None)
    assert svc.hay_pdf_automatico(db, AHORA) is False
    drv2 = Registro()
    await _auto(db, drv2)
    assert drv2.eventos == []


@pytest.mark.asyncio
async def test_rows_confirmed_by_the_confirmation_queue_enter_the_automatic_queue(db):
    _catalogo(db)
    _fila(db, "C-1002-2026", estado=POR_CONFIRMAR, partes=None)
    _fila(db, "C-1003-2026", estado=POR_CONFIRMAR, partes=None)
    await _confirmar(db, Registro())
    assert {_dem(db, r).estado_confirmacion for r in ("C-1002-2026", "C-1003-2026")} == {CONFIRMADA}
    drv = Registro()
    await _auto(db, drv)
    assert sorted(_modales(drv)) == ["modal:C-1002-2026", "modal:C-1003-2026"]
    for rol in ("C-1002-2026", "C-1003-2026"):
        d = _dem(db, rol)
        assert d.pdf_storage_key == _clave(d)


# --- S30.2 stored PDF + extractor ----------------------------------------------------------------
@pytest.mark.asyncio
async def test_the_pdf_is_stored_and_text_monto_petitorio_and_missing_ruts_are_persisted(db):
    _catalogo(db)
    _fila(db, "C-1003-2026", partes=None)  # RUTs missing: filled from the same modal
    r = await _auto(db, Registro(fresco="NUEVO"))
    d = _dem(db, "C-1003-2026")
    assert d.pdf_storage_key == _clave(d) and almacen().objetos[_clave(d)] == PDF
    assert almacen().tipos[_clave(d)] == "application/pdf"
    assert d.texto_demanda == TEXTO and d.monto == 2000000 and d.petitorio == PETITORIO
    assert {p["rut"] for p in d.partes_rut if p["rol"] == "DDO."} == {"88888888-8", "99999999-9"}
    assert d.pjud_doc_token == "NUEVO.JWT.DEMANDA-3"  # noqa: S105 — fake PJUD token
    assert (d.pdf_solicitado_at, d.pdf_intentos, d.pdf_reintento_at) == (None, 0, None)
    assert d.estado_confirmacion == CONFIRMADA and svc.pdf_estado(d) == "disponible"
    assert r["pdfs"] == 1 and r["fallos"] == 0


# --- S30.3 priority and limits -------------------------------------------------------------------
@pytest.mark.asyncio
async def test_nothing_runs_while_por_confirmar_candidates_are_queued(db):
    _catalogo(db)
    _fila(db, "C-1002-2026")
    _fila(db, "C-1003-2026", estado=POR_CONFIRMAR, partes=None)
    assert svc.hay_pdf_automatico(db, AHORA) is False
    assert svc.pdf_automatico_con_presupuesto(db, HOY, AHORA) is False
    drv = Registro()
    r = await _auto(db, drv)
    assert drv.eventos == [] and r.get("espera") is True
    assert _dem(db, "C-1002-2026").pdf_storage_key is None
    await _confirmar(db, Registro())  # C-1003 confirmed: the queue may now run
    assert svc.pdf_automatico_con_presupuesto(db, HOY, AHORA) is True
    drv2 = Registro()
    await _auto(db, drv2)
    assert sorted(_modales(drv2)) == ["modal:C-1002-2026", "modal:C-1003-2026"]


@pytest.mark.asyncio
async def test_a_manual_request_goes_before_the_automatic_queue(db):
    _catalogo(db)
    _fila(db, "C-1002-2026")  # automatic
    _fila(db, "C-1003-2026", pedido=datetime(2026, 11, 27, 10, 0))  # requested from the page (S29)
    assert svc.hay_pdf_automatico(db, AHORA) is False
    drv = Registro()
    assert (await _auto(db, drv)).get("espera") is True and drv.eventos == []
    await _confirmar(db, Registro())  # the S29 queue serves the request
    d3 = _dem(db, "C-1003-2026")
    assert (d3.pdf_storage_key, d3.pdf_solicitado_at) == (_clave(d3), None)
    drv2 = Registro()
    await _auto(db, drv2)
    assert _modales(drv2) == ["modal:C-1002-2026"]


@pytest.mark.asyncio
@pytest.mark.parametrize("prioridad", ["tribunal", "demandante"])
async def test_priority_tribunals_and_demandantes_first_then_the_newest(db, prioridad):
    _catalogo(db)
    _fila(db, "C-1002-2026", D25)
    _fila(db, "C-1001-2026", D26)
    viejo = _fila(db, "C-1004-2026", D24, caratulado="BANCO PRIORITARIO / N")
    b = BusquedaPublica(desde=D24, hasta=D26, tribunales=["259"], estado="lista",
                        **({"prioridad_tribunales": ["259"]} if prioridad == "tribunal"
                           else {"prioridad_demandantes": ["prioritario"]}))
    db.add(b)
    db.flush()
    db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=viejo.id))
    db.commit()
    drv = Registro()
    await _auto(db, drv)
    assert _modales(drv) == ["modal:C-1004-2026", "modal:C-1001-2026", "modal:C-1002-2026"]


@pytest.mark.asyncio
async def test_the_queue_spends_the_hourly_ledger_and_resumes_next_hour(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 2)
    _catalogo(db)
    _fila(db, "C-1002-2026")
    _fila(db, "C-1004-2026", D24)
    drv = Registro()
    r = await _auto(db, drv)
    assert r.get("tope_hora") is True
    assert drv.eventos == ["buscar:259:24-25", "modal:C-1002-2026", f"pdf:{DOC_2}"]
    assert svc.acciones_usadas_hora(db, AHORA) == 3  # the PDF is counted, never blocking a paid modal
    assert svc.pdf_automatico_con_presupuesto(db, HOY, AHORA) is False
    later = AHORA + timedelta(hours=1)
    assert svc.pdf_automatico_con_presupuesto(db, HOY, later) is True
    drv2 = Registro()
    await _auto(db, drv2, ahora=later)
    assert drv2.eventos == ["buscar:259:24-24", "modal:C-1004-2026", f"pdf:{DOC_4}"]
    assert svc.hay_pdf_automatico(db, later) is False


@pytest.mark.asyncio
async def test_a_pjud_block_propagates_and_the_row_is_not_backed_off(db):
    _catalogo(db)
    _fila(db, "C-1002-2026")
    with pytest.raises(PJUDBlockedError):
        await _auto(db, Registro(pdf=PJUDBlockedError("La URL solicitada ha sido rechazada")))
    d = _dem(db, "C-1002-2026")
    assert (d.pdf_storage_key, d.pdf_intentos, d.pdf_reintento_at) == (None, 0, None)
    assert svc.hay_pdf_automatico(db, AHORA) is True


# --- S30.4 backoff, never blocking ---------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("fallo", ["modal", "pdf-ilegible", "subida"])
async def test_a_failed_row_backs_off_and_the_next_row_proceeds(db, monkeypatch, fallo):
    _catalogo(db)
    _fila(db, "C-1001-2026", D26)  # newest: first
    _fila(db, "C-1002-2026", D25)
    kw = {"fail_modal": ("C-1001-2026",)} if fallo == "modal" else {}
    drv = PorDoc(malos=(DOC_1,) if fallo == "pdf-ilegible" else (), **kw)
    if fallo == "subida":
        from app.services import storage_service

        roto, sano = FakeAlmacen(fallo=RuntimeError("bucket down")), almacen()

        class UnaVez:
            def __init__(self):
                self.n = 0

            def upload(self, data, key, content_type="application/pdf"):
                self.n += 1
                return (roto if self.n == 1 else sano).upload(data, key, content_type)

        una = UnaVez()
        monkeypatch.setattr(storage_service, "get_storage_backend", lambda *a, **k: una)
    r = await _auto(db, drv)
    assert _modales(drv) == ["modal:C-1001-2026", "modal:C-1002-2026"]
    d1, d2 = _dem(db, "C-1001-2026"), _dem(db, "C-1002-2026")
    assert d2.pdf_storage_key == _clave(d2)
    assert (d1.pdf_storage_key, d1.pdf_intentos) == (None, 1)
    assert d1.pdf_reintento_at == AHORA + svc.PDF_AUTO_ESPERA
    assert svc.pdf_estado(d1) is None  # a backed-off row is not "pedido" nor "no_disponible"
    assert r["fallos"] == 1 and r["pdfs"] == 1
    # inside the backoff it is not work; after it, it is retried and the wait doubles
    assert svc.hay_pdf_automatico(db, AHORA + timedelta(minutes=30)) is False
    drv2 = Registro()
    await _auto(db, drv2, ahora=AHORA + timedelta(minutes=30))
    assert drv2.eventos == []
    retry = AHORA + svc.PDF_AUTO_ESPERA
    drv3 = PorDoc(malos=(DOC_1,))
    await _auto(db, drv3, ahora=retry)
    assert _modales(drv3) == ["modal:C-1001-2026"]
    d1 = _dem(db, "C-1001-2026")
    assert (d1.pdf_intentos, d1.pdf_reintento_at) == (2, retry + 2 * svc.PDF_AUTO_ESPERA)
    drv4 = Registro()
    await _auto(db, drv4, ahora=retry + 2 * svc.PDF_AUTO_ESPERA)
    d1 = _dem(db, "C-1001-2026")
    assert (d1.pdf_storage_key, d1.pdf_intentos, d1.pdf_reintento_at) == (_clave(d1), 0, None)


def test_the_backoff_is_capped():
    assert svc._espera_pdf(1) == svc.PDF_AUTO_ESPERA
    assert svc._espera_pdf(3) == 4 * svc.PDF_AUTO_ESPERA
    assert svc._espera_pdf(50) == svc.PDF_AUTO_ESPERA_MAX


@pytest.mark.asyncio
async def test_a_row_pjud_no_longer_returns_backs_off_instead_of_being_marked(db):
    _catalogo(db)
    _fila(db, "C-9999-2026")
    drv = Registro()
    r = await _auto(db, drv)
    assert drv.eventos == ["buscar:259:25-25"]
    d = _dem(db, "C-9999-2026")
    assert (d.pdf_storage_key, d.pdf_intentos, d.pdf_reintento_at) == (None, 1, AHORA + svc.PDF_AUTO_ESPERA)
    assert r["fallos"] == 1


@pytest.mark.asyncio
async def test_three_pjud_failures_in_a_row_brake_the_run_and_back_off_those_rows(db):
    _catalogo(db)
    for rol, fecha in [("C-1002-2026", D25), ("C-1003-2026", D25), ("C-1004-2026", D24), ("C-1001-2026", D24)]:
        _fila(db, rol, fecha)
    drv = Registro(fail_modal=("C-1002-2026", "C-1003-2026", "C-1004-2026"))
    r = await _auto(db, drv)
    assert len(_modales(drv)) == 3 and r["fallos"] == 3
    assert _dem(db, "C-1001-2026").pdf_intentos == 0  # untouched, served by the next run
    assert svc.hay_pdf_automatico(db, AHORA) is True


# --- PRESERVE: the confirmation and the S29 manual flow -------------------------------------------
@pytest.mark.asyncio
async def test_preserve_the_confirmation_never_reads_a_pdf_even_with_automatic_work_queued(db):
    _catalogo(db)
    _fila(db, "C-1003-2026")  # confirmed, no PDF
    _fila(db, "C-1002-2026", estado=POR_CONFIRMAR, partes=None)
    drv = Registro()
    r = await _confirmar(db, drv)
    assert drv.eventos == ["buscar:259:25-25", "modal:C-1002-2026"]
    assert r["confirmadas"] == 1 and r["pdfs"] == 0 and almacen().objetos == {}
    assert _dem(db, "C-1003-2026").pdf_storage_key is None


@pytest.mark.asyncio
async def test_preserve_a_manual_request_is_still_served_by_the_confirmation_queue(db):
    _catalogo(db)
    pedido = datetime(2026, 11, 27, 10, 0)
    _fila(db, "C-1002-2026", pedido=pedido)
    assert svc.hay_por_confirmar(db) is True
    drv = PorDoc(malos=(DOC_2,))
    await _confirmar(db, drv)
    d = _dem(db, "C-1002-2026")
    assert (d.pdf_storage_key, d.pdf_solicitado_at) == (None, pedido)  # S29: kept for its one retry
    drv2 = PorDoc(malos=(DOC_2,))
    await _confirmar(db, drv2, ahora=AHORA + timedelta(hours=1))
    d = _dem(db, "C-1002-2026")
    assert (d.pdf_storage_key, d.pdf_solicitado_at) == (svc.SIN_PDF, None)
    assert svc.pdf_estado(d) == "no_disponible"
