"""S24.1-S24.4: capture RUTs/token/monto at save, and the station backfill inside the S22 budget (+ S27.4 PDF)."""
from datetime import date, datetime

import pytest

from app.config import settings
from app.models.busqueda_fecha_run import BusquedaFechaRun
from app.models.busqueda_publica import BusquedaPublica
from app.models.demanda_publica import DemandaPublica
from app.models.tribunal_publico import TribunalPublico
from app.services import pjud_busqueda_fecha as svc
from tests.services.test_pjud_busqueda_fecha import D, H, HOY, TRIB, FakeDriver, almacen_en_memoria  # noqa: F401

AHORA = datetime(2026, 11, 27, 12, 30)  # 09:30 Chile


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: "Demanda por la suma de $ 1.500.000 pesos")
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 150, raising=False)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_TRIBUNAL_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)


def _busq(db):
    b = BusquedaPublica(desde=D, hasta=H, tribunales=["259"], estado="pendiente")
    db.add(b)
    db.commit()
    return b


@pytest.mark.asyncio
async def test_capture_at_save_ruts_token_and_monto(db):
    await svc.procesar_busqueda(db, FakeDriver(), _busq(db), hoy=HOY)
    d = db.query(DemandaPublica).filter_by(rol="C-1002-2026").one()
    assert d.pjud_doc_token == "FAKE.JWT.DEMANDA-2"
    assert d.monto == 1500000  # S27.1: the PDF is read at save again, so is the monto
    assert {"rol": "DDO.", "nombre": "DEMANDADA FICTICIA TRES", "rut": "66666666-6"} in d.partes_rut
    assert {"rol": "DTE.", "nombre": "BANCO EJEMPLO S.A", "rut": "33333333-3"} in d.partes_rut or any(
        p["rut"] == "33333333-3" and p["rol"] == "DTE." for p in d.partes_rut
    )
    assert len(d.partes_rut) == 4
    assert "66666666" not in str(d.litigantes)  # the screen JSON stays RUT-free


@pytest.mark.asyncio
async def test_no_monto_in_text_leaves_it_null(db, monkeypatch):
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: "sin monto")
    await svc.procesar_busqueda(db, FakeDriver(), _busq(db), hoy=HOY)
    assert {d.monto for d in db.query(DemandaPublica).all()} == {None}


# --- S24.4 backfill ------------------------------------------------------------------------------
def _viejas(db, n=2, texto="por la suma de $ 2.000.000"):
    db.add(TribunalPublico(value="259", nombre=TRIB, actualizado_at=datetime.utcnow()))
    roles = ["C-1002-2026", "C-1003-2026", "C-9999-2026"][:n]
    for r in roles:
        db.add(DemandaPublica(rol=r, tribunal=TRIB, caratulado="A / B", fecha_ingreso=date(2026, 11, 25),
                              litigantes=[], texto_demanda=texto))
    db.commit()


class Rng:
    def uniform(self, a, b):
        return a


async def _bf(db, drv, ahora=AHORA):
    async def sleep(s):
        pass

    return await svc.completar_pendientes(db, drv, hoy=HOY, ahora=ahora, sleep=sleep, rng=Rng())


@pytest.mark.asyncio
async def test_backfill_fills_token_ruts_and_monto_and_is_idempotent(db):
    _viejas(db)
    drv = FakeDriver()
    r = await _bf(db, drv)
    assert r["completadas"] == 2
    d = db.query(DemandaPublica).filter_by(rol="C-1003-2026").one()
    assert d.pjud_doc_token == "FAKE.JWT.DEMANDA-3"
    assert {p["rut"] for p in d.partes_rut if p["rol"] == "DDO."} == {"88888888-8", "99999999-9"}
    assert d.monto == 2000000
    assert drv.pdfs == ["FAKE.JWT.DEMANDA-2", "FAKE.JWT.DEMANDA-3"]  # S27.4: read at once with the fresh token
    assert d.pdf_storage_key == f"demandas-publicas/{d.id}.pdf"
    assert drv.busquedas == [("0", "259", date(2026, 11, 25), date(2026, 11, 25))]  # one search per tribunal+day
    assert sorted(drv.modales_abiertos) == ["C-1002-2026", "C-1003-2026"]
    drv2 = FakeDriver()
    r2 = await _bf(db, drv2)
    assert r2["completadas"] == 0 and drv2.busquedas == [] and drv2.modales_abiertos == []
    assert svc.hay_pendientes_backfill(db) is False


@pytest.mark.asyncio
async def test_backfill_consumes_the_hourly_budget_and_resumes(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 2)
    _viejas(db)
    drv = FakeDriver()
    r = await _bf(db, drv)
    assert r.get("tope_hora") is True
    assert drv.modales_abiertos == ["C-1002-2026"]  # search + one modal = the budget
    run = db.query(BusquedaFechaRun).filter_by(fecha=HOY).one()
    # S27.4: + its PDF, counted but never blocking (the modal is paid, the token expires in 1 h)
    assert run.contadores["acciones_por_hora"]["2026-11-27T09"] == 3
    assert svc.hay_pendientes_backfill(db) is True
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)
    drv2 = FakeDriver()
    await _bf(db, drv2, ahora=datetime(2026, 11, 27, 13, 0))
    assert drv2.modales_abiertos == ["C-1003-2026"]  # resumes where it stopped
    assert svc.hay_pendientes_backfill(db) is False


@pytest.mark.asyncio
async def test_backfill_respects_the_daily_modal_cap(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 1, raising=False)
    _viejas(db)
    drv = FakeDriver()
    await _bf(db, drv)
    assert len(drv.modales_abiertos) == 1


@pytest.mark.asyncio
async def test_backfill_causa_not_found_in_pjud_is_marked_and_not_retried(db):
    _viejas(db, n=3)  # C-9999 is not in the PJUD answer
    drv = FakeDriver()
    await _bf(db, drv)
    d = db.query(DemandaPublica).filter_by(rol="C-9999-2026").one()
    assert d.partes_rut == [] and d.pjud_doc_token is None
    drv2 = FakeDriver()
    await _bf(db, drv2)
    assert drv2.busquedas == []


@pytest.mark.asyncio
async def test_backfill_failure_leaves_row_pending(db):
    _viejas(db)
    drv = FakeDriver(fail_modal={"C-1002-2026"})
    r = await _bf(db, drv)
    assert r["completadas"] == 1 and r["fallos"] == 1
    assert db.query(DemandaPublica).filter_by(rol="C-1002-2026").one().partes_rut is None


@pytest.mark.asyncio
async def test_backfill_monto_is_filled_from_stored_text_without_pjud(db):
    _viejas(db, n=1)
    d = db.query(DemandaPublica).one()
    d.partes_rut, d.pjud_doc_token = [], "T"  # already has token + ruts, only monto missing
    db.commit()
    drv = FakeDriver()
    await _bf(db, drv)
    assert db.query(DemandaPublica).one().monto == 2000000
    assert drv.busquedas == [] and drv.modales_abiertos == []


@pytest.mark.asyncio
async def test_backfill_skips_tribunal_missing_from_catalogue_without_pjud(db):
    db.add(DemandaPublica(rol="C-1002-2026", tribunal="Otro", caratulado="x", fecha_ingreso=date(2026, 11, 25),
                          litigantes=[], texto_demanda="t"))
    db.commit()
    drv = FakeDriver()
    await _bf(db, drv)
    assert drv.busquedas == [] and svc.hay_pendientes_backfill(db) is False
