"""S22.1-S22.2: gentle pace — jittered pauses and a persisted per-Chile-hour budget of PJUD actions."""

from datetime import date, datetime, timedelta

import pytest

from app.config import settings
from app.models.busqueda_fecha_run import BusquedaFechaRun
from app.models.busqueda_publica import BusquedaPublica
from app.services import pjud_busqueda_fecha as svc
from tests.services.test_pjud_busqueda_fecha import TRIB, D, H, HOY, FakeDriver, almacen_en_memoria  # noqa: F401 — S27.1 PDFs go to memory

# 12:30 UTC on 27/11/2026 = 09:30 in Chile (UTC-3, summer time)
AHORA = datetime(2026, 11, 27, 12, 30)
PROXIMA_HORA = datetime(2026, 11, 27, 13, 0)


class Rng:
    """Deterministic jitter: always the low or the high end of the requested range."""

    def __init__(self, alto: bool):
        self.alto = alto

    def uniform(self, a, b):
        return b if self.alto else a


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: "TEXTO")
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 150, raising=False)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_TRIBUNAL_S", 600)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 100)
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)


def _b(db, n=1):
    vals = [str(300 + i) for i in range(n)]
    b = BusquedaPublica(desde=D, hasta=H, tribunales=vals, estado="pendiente")
    db.add(b)
    db.commit()
    return b, [(v, f"T{v}") for v in vals]


def _run(db, drv, b, sleeps, ahora=AHORA, alto=False):
    """S28.1 listing phase."""
    async def sleep(s):
        sleeps.append(s)

    return svc.procesar_busqueda(db, drv, b, hoy=HOY, ahora=ahora, sleep=sleep, rng=Rng(alto))


def _confirmar(db, drv, sleeps, ahora=AHORA, alto=False, hoy=HOY):
    """S28.2 confirmation queue (the catalogue maps the fixture's tribunal name to 259)."""
    from app.models.tribunal_publico import TribunalPublico

    if db.query(TribunalPublico).filter_by(value="259").first() is None:
        db.add(TribunalPublico(value="259", nombre=TRIB, actualizado_at=datetime.utcnow()))
        db.commit()

    async def sleep(s):
        sleeps.append(s)

    return svc.confirmar_pendientes(db, drv, hoy=hoy, ahora=ahora, sleep=sleep, rng=Rng(alto))


def test_defaults():
    f = settings.model_fields
    assert f["PUBLICO_PAUSA_TRIBUNAL_S"].default == 60
    assert f["PUBLICO_PAUSA_DETALLE_S"].default == 10  # S35.2 (was 20)
    assert f["PUBLICO_MAX_ACCIONES_HORA"].default == 180  # S32: 180/h trial (Marcelo 15/12)


@pytest.mark.asyncio
@pytest.mark.parametrize("alto,factor", [(False, 0.75), (True, 1.25)])
async def test_pauses_between_tribunals_and_before_each_detail_with_25_percent_jitter(db, alto, factor):
    b, trs = _b(db, 3)
    drv = FakeDriver(tribunales=trs)
    sleeps: list[float] = []
    await _run(db, drv, b, sleeps, alto=alto)
    assert sleeps == [600 * factor] * 2  # S28.1 listing: between 3 tribunals, none before the first
    await _confirmar(db, drv, sleeps, alto=alto)
    assert len(drv.modales_abiertos) > 0
    assert sleeps.count(100 * factor) == len(drv.modales_abiertos)  # one before each modal
    assert len(sleeps) == 2 + len(drv.modales_abiertos)


@pytest.mark.asyncio
async def test_default_random_jitter_stays_inside_25_percent(db):
    b, trs = _b(db, 3)
    sleeps: list[float] = []

    async def sleep(s):
        sleeps.append(s)

    drv = FakeDriver(tribunales=trs)
    await svc.procesar_busqueda(db, drv, b, hoy=HOY, ahora=AHORA, sleep=sleep)
    await _confirmar(db, drv, [])
    await svc.confirmar_pendientes(db, FakeDriver(), hoy=HOY, ahora=AHORA, sleep=sleep)
    assert sleeps
    for s in sleeps:
        assert 75 <= s <= 125 or 450 <= s <= 750


@pytest.mark.asyncio
async def test_zero_pauses_never_sleep(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_TRIBUNAL_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 0)
    b, trs = _b(db, 2)
    sleeps: list[float] = []
    await _run(db, FakeDriver(tribunales=trs), b, sleeps)
    assert sleeps == []


@pytest.mark.asyncio
async def test_hourly_cap_stops_the_run_and_pauses_until_next_hour(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 1)
    b, trs = _b(db, 2)
    drv = FakeDriver(tribunales=trs)
    resumen = await _run(db, drv, b, [])
    assert len(drv.busquedas) == 1 and drv.modales_abiertos == []  # the first search used the whole budget
    assert b.estado == "en_curso" and b.terminada_at is None
    assert b.pausa_hasta == PROXIMA_HORA
    assert resumen["tope_hora"] is True
    assert b.tribunales_revisados == 1 and b.tribunales_fallidos == 0 and b.busquedas_fallidas == 0
    assert svc.siguiente_busqueda(db, AHORA) is None
    assert svc.siguiente_busqueda(db, PROXIMA_HORA) is not None


@pytest.mark.asyncio
async def test_hourly_cap_counts_modals_and_pdfs(db, monkeypatch):
    from tests.services.test_pjud_busqueda_fecha import pedir_pdfs

    b, trs = _b(db, 1)
    drv = FakeDriver(tribunales=trs)
    await _run(db, drv, b, [], ahora=datetime(2026, 11, 27, 11, 0))  # listed in the previous hour
    pedir_pdfs(db)  # S29.3: a PDF is read only when requested
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 3)
    r = await _confirmar(db, drv, [])
    # search + C-1001 (con abogado: no PDF) + C-1002 and its PDF (counted, never blocking a paid modal)
    assert drv.modales_abiertos == ["C-1001-2026", "C-1002-2026"] and len(drv.pdfs) == 1
    assert r["tope_hora"] is True and svc.acciones_usadas_hora(db, AHORA) == 4


@pytest.mark.asyncio
async def test_hour_ledger_survives_runs_in_the_same_hour_and_resets_next_hour(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 1)
    b, trs = _b(db, 2)
    drv = FakeDriver(tribunales=trs)
    await _run(db, drv, b, [])
    assert len(drv.busquedas) == 1
    await _run(db, drv, b, [], ahora=datetime(2026, 11, 27, 12, 45))  # same Chile hour: budget still spent
    assert len(drv.busquedas) == 1
    assert b.pausa_hasta == PROXIMA_HORA
    await _run(db, drv, b, [], ahora=PROXIMA_HORA)  # next hour: fresh budget
    assert len(drv.busquedas) == 2
    assert b.estado == "lista" and b.pausa_hasta is None
    run = db.query(BusquedaFechaRun).filter_by(fecha=date(2026, 11, 27)).one()
    assert run.contadores["acciones_por_hora"] == {"2026-11-27T09": 1, "2026-11-27T10": 1}


@pytest.mark.asyncio
async def test_cap_zero_disables_the_hourly_limit(db):
    b, trs = _b(db, 2)
    drv = FakeDriver(tribunales=trs)
    resumen = await _run(db, drv, b, [])
    assert b.estado == "lista" and b.pausa_hasta is None
    assert "tope_hora" not in resumen


@pytest.mark.asyncio
async def test_resumed_search_finishes_once_the_hour_rolls_over(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 1000)
    b, trs = _b(db, 1)
    drv = FakeDriver(tribunales=trs)
    await _run(db, drv, b, [])
    assert b.estado == "lista"
    run = db.query(BusquedaFechaRun).filter_by(fecha=date(2026, 11, 27)).one()
    assert run.contadores["acciones_por_hora"]["2026-11-27T09"] >= 1 + len(drv.modales_abiertos)


# --- S34: the listing's own share of the hour ------------------------------------------------------
def test_s34_listing_cap_default():
    assert settings.model_fields["PUBLICO_LISTADO_MAX_ACCIONES_HORA"].default == 40


@pytest.mark.asyncio
async def test_s34_listing_cap_pauses_only_the_listing_until_the_next_hour(db, monkeypatch):
    """S34.1: at PUBLICO_LISTADO_MAX_ACCIONES_HORA the listing stops (not a failure) and waits for the
    next hour; the hour's total budget keeps its room for the active search."""
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 10)
    monkeypatch.setattr(settings, "PUBLICO_LISTADO_MAX_ACCIONES_HORA", 2)
    b, trs = _b(db, 4)
    drv = FakeDriver(tribunales=trs)
    resumen = await _run(db, drv, b, [])
    assert len(drv.busquedas) == 2
    assert resumen.get("tope_listado") is True and "tope_hora" not in resumen
    assert b.estado == "en_curso" and b.pausa_hasta == PROXIMA_HORA
    assert b.tribunales_revisados == 2 and b.tribunales_fallidos == 0 and b.busquedas_fallidas == 0
    assert svc.acciones_listado_hora(db, AHORA) == 2 and svc.acciones_usadas_hora(db, AHORA) == 2
    assert svc._hay_presupuesto(db, HOY, AHORA) is True
    await _run(db, drv, b, [], ahora=PROXIMA_HORA)  # next hour: the listing resumes
    assert len(drv.busquedas) == 4 and b.estado == "lista"
    assert svc.acciones_listado_hora(db, PROXIMA_HORA) == 2


@pytest.mark.asyncio
async def test_s34_preserve_the_total_cap_still_stops_the_listing_first(db, monkeypatch):
    """S34.3: when the hour's total budget is spent before the listing's share, it is the total cap
    (``tope_hora``) that stops the run, as before."""
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 1)
    monkeypatch.setattr(settings, "PUBLICO_LISTADO_MAX_ACCIONES_HORA", 5)
    b, trs = _b(db, 2)
    resumen = await _run(db, FakeDriver(tribunales=trs), b, [])
    assert resumen["tope_hora"] is True and "tope_listado" not in resumen
    assert b.pausa_hasta == PROXIMA_HORA


# --- S25 under S28: the daily modal cap stops the confirmation, never the listing ------------------
@pytest.fixture
def _sin_pausas(monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_TRIBUNAL_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 0)


def _busq_tope(db):
    b = BusquedaPublica(desde=D, hasta=H, tribunales=["259"], estado="pendiente")
    db.add(b)
    db.commit()
    return b


@pytest.mark.asyncio
async def test_spent_daily_cap_never_pauses_the_listing(db, _sin_pausas, monkeypatch):
    """Was ``test_daily_cap_pauses_until_next_chile_midnight``: S28.1 the listing opens no modal."""
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 1, raising=False)
    svc._registrar_detalle(db, HOY)
    b = _busq_tope(db)
    drv = FakeDriver()
    resumen = await svc.procesar_busqueda(db, drv, b, hoy=HOY, ahora=AHORA)
    assert resumen["tope"] is False and drv.modales_abiertos == []
    assert b.estado == "lista" and b.pausa_hasta is None and b.tribunales_revisados == 1


@pytest.mark.asyncio
async def test_daily_cap_stops_the_confirmation_until_the_next_chile_day(db, _sin_pausas, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 1, raising=False)
    b = _busq_tope(db)
    await svc.procesar_busqueda(db, FakeDriver(), b, hoy=HOY, ahora=AHORA)
    drv = FakeDriver()
    r = await _confirmar(db, drv, [])
    assert r["tope"] is True and len(drv.modales_abiertos) == 1
    assert svc.confirmacion_con_presupuesto(db, HOY, AHORA) is False
    dia = HOY
    for _ in range(5):  # one modal per Chile day until the queue is empty
        if not svc.hay_por_confirmar(db):
            break
        dia += timedelta(days=1)
        assert svc.confirmacion_con_presupuesto(db, dia, AHORA) is True
        await _confirmar(db, drv, [], hoy=dia)
    assert svc.hay_por_confirmar(db) is False and len(drv.modales_abiertos) == 4
    db.refresh(b)
    assert b.estado == "lista" and b.pausa_hasta is None  # the confirmation never touches the search
