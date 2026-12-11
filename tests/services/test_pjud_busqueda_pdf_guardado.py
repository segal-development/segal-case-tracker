"""S27 storage code, reached through S29.3: a requested demand PDF is read right after its modal.

The PJUD token of a demand PDF expires 1 hour after it is issued (L25), so the PDF is read with
the token of the modal just opened and uploaded through the storage service under
``demandas-publicas/<id>.pdf``. Marker for "done, never retried": ``pdf_storage_key = ""``
(PJUD no longer returns the causa, or its PDF stayed unreadable after its one retry). S29.1: only a
requested PDF is read (``pedir_pdfs`` / ``pdf_solicitado_at``); the confirmation alone never reads it.
"""

import logging
from datetime import date, datetime

import pytest

from app.config import settings
from app.models.busqueda_publica import BusquedaPublica
from app.models.demanda_publica import DemandaPublica
from app.models.tribunal_publico import TribunalPublico
from app.scrapper.pjud.exceptions import PJUDBlockedError
from app.services import pjud_busqueda_fecha as svc
from tests.services.test_pjud_busqueda_fecha import (  # noqa: F401
    HOY,
    TRIB,
    D,
    FakeAlmacen,
    FakeDriver,
    PEDIDO_AT,
    H,
    almacen,
    almacen_en_memoria,
    pedir_pdfs,
)

AHORA = datetime(2026, 11, 27, 12, 30)  # 09:30 Chile
D25 = date(2026, 11, 25)
PDF = b"%PDF-1.4 demanda"
DOC_2, DOC_3 = "FAKE.JWT.DEMANDA-2", "FAKE.JWT.DEMANDA-3"
TEXTO = "Demanda por la suma de $ 2.000.000 pesos"


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: TEXTO if data else "")
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 0, raising=False)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_TRIBUNAL_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)


class Registro(FakeDriver):
    """Records every PJUD action in order; the modal of a re-open carries a fresh token."""

    def __init__(self, *, fresco: str = "FAKE", **kw):
        kw.setdefault("pdf", PDF)
        super().__init__(**kw)
        self.eventos: list[str] = []
        self.fresco = fresco

    async def buscar(self, corte, tribunal, desde, hasta):
        self.eventos.append(f"buscar:{tribunal}")
        return await super().buscar(corte, tribunal, desde, hasta)

    async def abrir_detalle(self, fila):
        self.eventos.append(f"modal:{fila.rol}")
        html = await super().abrir_detalle(fila)
        return html.replace("FAKE.JWT.DEMANDA-", f"{self.fresco}.JWT.DEMANDA-")

    async def descargar_demanda(self, valor):
        self.eventos.append(f"pdf:{valor}")
        return await super().descargar_demanda(valor)


def _busq(db, desde=D, hasta=H):
    b = BusquedaPublica(desde=desde, hasta=hasta, tribunales=["259"], estado="pendiente")
    db.add(b)
    db.commit()
    return b


def _catalogo(db):
    if db.query(TribunalPublico).filter_by(value="259").first() is None:
        db.add(TribunalPublico(value="259", nombre=TRIB, actualizado_at=datetime.utcnow()))
        db.commit()


async def _proc(db, drv, b=None, ahora=AHORA):
    """S29.3: the listing, every candidate's PDF requested, then the queue (modal + PDF at once)."""
    b = b or _busq(db)
    await svc.procesar_busqueda(db, drv, b, hoy=HOY, ahora=ahora)
    _catalogo(db)
    pedir_pdfs(db)
    await svc.confirmar_pendientes(db, drv, hoy=HOY, ahora=ahora)
    db.refresh(b)


async def _bf(db, drv, ahora=AHORA):
    return await svc.completar_pendientes(db, drv, hoy=HOY, ahora=ahora)


def _dem(db, rol):
    db.expire_all()
    return db.query(DemandaPublica).filter_by(rol=rol).one()


def _clave(d):
    return f"demandas-publicas/{d.id}.pdf"


# --- S27.1 read inline, store privately ------------------------------------------------------------
@pytest.mark.asyncio
async def test_search_reads_each_pdf_right_after_its_modal_and_stores_it(db):
    drv = Registro()
    b = _busq(db)
    await _proc(db, drv, b)
    i2, i3 = drv.eventos.index("modal:C-1002-2026"), drv.eventos.index("modal:C-1003-2026")
    assert drv.eventos[i2 + 1] == f"pdf:{DOC_2}" and drv.eventos[i3 + 1] == f"pdf:{DOC_3}"
    assert [e for e in drv.eventos if e.startswith("pdf:")] == [f"pdf:{DOC_2}", f"pdf:{DOC_3}"]  # sin abogado only
    d2, d3 = _dem(db, "C-1002-2026"), _dem(db, "C-1003-2026")
    assert (d2.pdf_storage_key, d3.pdf_storage_key) == (_clave(d2), _clave(d3))
    assert almacen().objetos == {_clave(d2): PDF, _clave(d3): PDF}
    assert set(almacen().tipos.values()) == {"application/pdf"}
    assert d2.texto_demanda == TEXTO and d2.monto == 2000000 and d2.petitorio == []
    assert d2.procedimiento == "Ejecutivo Obligación de Dar" and d2.partes_rut
    assert (b.estado, b.guardadas, b.encontradas) == ("lista", 4, 2)
    assert svc.hay_pendientes_backfill(db) is False


@pytest.mark.asyncio
async def test_search_counts_search_modals_and_pdfs_in_the_hourly_ledger(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 1000)
    drv = Registro()
    await _proc(db, drv)
    assert len(drv.pdfs) == 2
    assert svc.acciones_usadas_hora(db, AHORA) == len(drv.busquedas) + len(drv.modales_abiertos) + len(drv.pdfs)


@pytest.mark.asyncio
@pytest.mark.parametrize("pdf", [None, RuntimeError("docu.php timeout"), b"<html>expirado</html>"],
                         ids=["no-pdf", "error", "not-a-pdf"])
async def test_unreadable_pdf_in_the_search_saves_the_causa_without_pdf(db, pdf):
    b = _busq(db)
    await _proc(db, Registro(pdf=pdf), b)
    d = _dem(db, "C-1002-2026")
    assert (d.pdf_storage_key, d.texto_demanda, d.monto) == (None, None, None)
    assert d.partes_rut and almacen().objetos == {}
    assert d.estado_confirmacion == "confirmada_sin_abogado"  # confirmed before its PDF
    assert (b.estado, b.encontradas) == ("lista", 2)
    assert d.pdf_solicitado_at == PEDIDO_AT  # S29.3: the request is kept for its one retry
    assert svc.hay_por_confirmar(db) is True  # the queue retries the PDF once


@pytest.mark.asyncio
async def test_upload_failure_keeps_the_causa_with_its_text_and_logs_a_warning(db, monkeypatch, caplog):
    from app.services import storage_service

    roto = FakeAlmacen(fallo=RuntimeError("bucket down"))
    monkeypatch.setattr(storage_service, "get_storage_backend", lambda *a, **k: roto)
    b = _busq(db)
    with caplog.at_level(logging.WARNING, logger=svc.logger.name):
        await _proc(db, Registro(), b)
    d = _dem(db, "C-1002-2026")
    assert d.pdf_storage_key is None and d.texto_demanda == TEXTO and d.monto == 2000000
    assert (b.estado, b.encontradas) == ("lista", 2)
    assert any("upload" in r.getMessage().lower() and r.levelno == logging.WARNING for r in caplog.records)


@pytest.mark.asyncio
async def test_pjud_block_on_the_inline_pdf_propagates_and_keeps_the_causa(db):
    b = _busq(db)
    with pytest.raises(PJUDBlockedError):
        await _proc(db, Registro(pdf=PJUDBlockedError("La URL solicitada ha sido rechazada")), b)
    d = _dem(db, "C-1002-2026")
    assert d.pdf_storage_key is None and d.partes_rut


# --- S27.4 backfill: re-open + PDF at once -----------------------------------------------------------
def _fila(db, rol, *, partes: "bool | list | None" = True, clave=None, texto=None, fecha=D25, tribunal=TRIB, token=None,
          pedido=True):
    """A saved causa; ``pedido`` (S29.3): its PDF was requested, so a missing PDF is queue work."""
    d = DemandaPublica(rol=rol, tribunal=tribunal, caratulado="x", fecha_ingreso=fecha, litigantes=[],
                       partes_rut=[{"rol": "DDO.", "nombre": "N", "rut": "1-9"}] if partes is True else partes,
                       pdf_storage_key=clave, texto_demanda=texto, pjud_doc_token=token,
                       pdf_solicitado_at=PEDIDO_AT if pedido else None)
    db.add(d)
    db.commit()
    return d


@pytest.mark.asyncio
async def test_pending_is_rows_without_ruts_or_a_requested_pdf_that_are_not_marked(db):
    """S29.1/S29.3 (was ``..._without_ruts_or_pdf_...``): a missing PDF is work only once requested."""
    _catalogo(db)
    _fila(db, "C-1002-2026", partes=None, clave="demandas-publicas/x.pdf", pedido=False)  # lacks RUTs
    _fila(db, "C-1003-2026", clave=None)  # lacks the PDF, requested
    _fila(db, "C-1004-2026", clave="")  # marked: never retried
    _fila(db, "C-1001-2026", partes=[], clave=None, pedido=False)  # T24 mark: PJUD no longer returned it
    _fila(db, "C-1005-2026", clave="demandas-publicas/y.pdf")  # complete
    _fila(db, "C-1006-2026", clave=None, pedido=False)  # lacks only the PDF, not requested: not work
    drv = Registro()
    await _bf(db, drv)
    assert sorted(drv.modales_abiertos) == ["C-1002-2026", "C-1003-2026"]
    assert svc.hay_pendientes_backfill(db) is False


@pytest.mark.asyncio
async def test_backfill_reopens_reads_the_pdf_with_the_fresh_token_uploads_and_parses(db):
    _catalogo(db)
    await _proc(db, Registro(pdf=None), _busq(db, D25, D25))  # the search could not read the PDFs
    drv = Registro(fresco="NUEVO")
    r = await _bf(db, drv)
    assert drv.eventos == [
        "buscar:259",  # one search of tribunal + day, reused for both causas
        "modal:C-1002-2026", "pdf:NUEVO.JWT.DEMANDA-2",
        "modal:C-1003-2026", "pdf:NUEVO.JWT.DEMANDA-3",
    ]
    d = _dem(db, "C-1002-2026")
    assert d.pdf_storage_key == _clave(d) and almacen().objetos[_clave(d)] == PDF
    assert d.texto_demanda == TEXTO and d.monto == 2000000
    assert r["pdfs"] == 2 and r["fallos"] == 0
    drv2 = Registro()
    await _bf(db, drv2)
    assert drv2.eventos == [] and svc.hay_pendientes_backfill(db) is False


@pytest.mark.asyncio
async def test_backfill_never_reads_a_pdf_with_a_stored_token(db):
    _catalogo(db)
    _fila(db, "C-1002-2026", token="VIEJO.JWT.EXPIRADO")  # noqa: S106 — fake PJUD token
    drv = Registro(fresco="NUEVO")
    await _bf(db, drv)
    assert drv.eventos == ["buscar:259", "modal:C-1002-2026", "pdf:NUEVO.JWT.DEMANDA-2"]


@pytest.mark.asyncio
async def test_backfill_fills_ruts_of_old_rows_and_stores_their_pdf(db):
    _catalogo(db)
    _fila(db, "C-1003-2026", partes=None, texto="texto viejo")
    await _bf(db, Registro())
    d = _dem(db, "C-1003-2026")
    assert {p["rut"] for p in d.partes_rut if p["rol"] == "DDO."} == {"88888888-8", "99999999-9"}
    assert d.pdf_storage_key == _clave(d)


@pytest.mark.asyncio
@pytest.mark.parametrize("pdf", [None, RuntimeError("docu.php timeout"), b"<html>"], ids=["no-pdf", "error", "not-a-pdf"])
async def test_backfill_marks_an_unreadable_pdf_after_its_one_retry(db, pdf):
    _catalogo(db)
    await _proc(db, Registro(pdf=None), _busq(db, D25, D25))
    drv = Registro(pdf=pdf)
    await _bf(db, drv)
    assert len(drv.pdfs) == 2
    d = _dem(db, "C-1002-2026")
    assert d.pdf_storage_key == "" and almacen().objetos == {}
    drv2 = Registro()
    await _bf(db, drv2)
    assert drv2.eventos == [] and svc.hay_pendientes_backfill(db) is False


@pytest.mark.asyncio
async def test_backfill_marks_a_causa_pjud_no_longer_returns(db):
    _catalogo(db)
    _fila(db, "C-9999-2026")  # has RUTs, lacks the PDF, absent from the PJUD answer
    _fila(db, "C-9998-2026", partes=None)
    drv = Registro()
    await _bf(db, drv)
    assert drv.eventos == ["buscar:259"]
    assert _dem(db, "C-9999-2026").pdf_storage_key == ""
    assert (_dem(db, "C-9998-2026").partes_rut, _dem(db, "C-9998-2026").pdf_storage_key) == ([], "")
    drv2 = Registro()
    await _bf(db, drv2)
    assert drv2.eventos == [] and svc.hay_pendientes_backfill(db) is False


@pytest.mark.asyncio
async def test_backfill_upload_failure_keeps_the_row_pending(db, monkeypatch):
    from app.services import storage_service

    _catalogo(db)
    _fila(db, "C-1002-2026")
    roto = FakeAlmacen(fallo=RuntimeError("bucket down"))
    monkeypatch.setattr(storage_service, "get_storage_backend", lambda *a, **k: roto)
    r = await _bf(db, Registro())
    d = _dem(db, "C-1002-2026")
    assert d.pdf_storage_key is None and d.texto_demanda == TEXTO and r["fallos"] == 1
    assert svc.hay_pendientes_backfill(db) is True


@pytest.mark.asyncio
async def test_backfill_counts_search_modal_and_pdf_in_the_hourly_budget_and_resumes(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 2)
    _catalogo(db)
    _fila(db, "C-1002-2026")
    _fila(db, "C-1003-2026")
    drv = Registro()
    r = await _bf(db, drv)
    assert r.get("tope_hora") is True
    assert drv.eventos == ["buscar:259", "modal:C-1002-2026", f"pdf:{DOC_2}"]
    assert svc.acciones_usadas_hora(db, AHORA) == 3  # the PDF is counted; it never blocks a paid modal
    assert svc.backfill_con_presupuesto(db, HOY, AHORA) is False
    drv2 = Registro()
    await _bf(db, drv2, ahora=datetime(2026, 11, 27, 13, 0))
    assert drv2.eventos == ["buscar:259", "modal:C-1003-2026", f"pdf:{DOC_3}"]
    assert svc.hay_pendientes_backfill(db) is False


@pytest.mark.asyncio
async def test_pjud_block_during_the_backfill_pdf_propagates_and_keeps_the_row_pending(db):
    _catalogo(db)
    _fila(db, "C-1002-2026")
    with pytest.raises(PJUDBlockedError):
        await _bf(db, Registro(pdf=PJUDBlockedError("rechazada")))
    assert _dem(db, "C-1002-2026").pdf_storage_key is None
    assert svc.hay_pendientes_backfill(db) is True
