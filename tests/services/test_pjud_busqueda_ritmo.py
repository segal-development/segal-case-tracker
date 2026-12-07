"""S22.1-S22.2: gentle pace — jittered pauses and a persisted per-Chile-hour budget of PJUD actions."""

from datetime import date, datetime, timedelta

import pytest

from app.config import settings
from app.models.busqueda_fecha_run import BusquedaFechaRun
from app.models.busqueda_publica import BusquedaPublica
from app.services import pjud_busqueda_fecha as svc
from tests.services.test_pjud_busqueda_fecha import D, H, HOY, FakeDriver, almacen_en_memoria  # noqa: F401 — S27.1 PDFs go to memory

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
    async def sleep(s):
        sleeps.append(s)

    return svc.procesar_busqueda(db, drv, b, hoy=HOY, ahora=ahora, sleep=sleep, rng=Rng(alto))


def test_defaults():
    f = settings.model_fields
    assert f["PUBLICO_PAUSA_TRIBUNAL_S"].default == 60
    assert f["PUBLICO_PAUSA_DETALLE_S"].default == 20
    assert f["PUBLICO_MAX_ACCIONES_HORA"].default == 90  # estacion-resiliencia S3.1


@pytest.mark.asyncio
@pytest.mark.parametrize("alto,factor", [(False, 0.75), (True, 1.25)])
async def test_pauses_between_tribunals_and_before_each_detail_with_25_percent_jitter(db, alto, factor):
    b, trs = _b(db, 3)
    drv = FakeDriver(tribunales=trs)
    sleeps: list[float] = []
    await _run(db, drv, b, sleeps, alto=alto)
    assert len(drv.modales_abiertos) > 0
    assert sleeps.count(600 * factor) == 2  # between 3 tribunals, none before the first
    assert sleeps.count(100 * factor) == len(drv.modales_abiertos)  # one before each modal
    assert len(sleeps) == 2 + len(drv.modales_abiertos)


@pytest.mark.asyncio
async def test_default_random_jitter_stays_inside_25_percent(db):
    b, trs = _b(db, 3)
    sleeps: list[float] = []

    async def sleep(s):
        sleeps.append(s)

    await svc.procesar_busqueda(db, FakeDriver(tribunales=trs), b, hoy=HOY, ahora=AHORA, sleep=sleep)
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
    assert len(drv.busquedas) == 1 and drv.modales_abiertos == []  # the search used the whole budget
    assert b.estado == "en_curso" and b.terminada_at is None
    assert b.pausa_hasta == PROXIMA_HORA
    assert resumen["tope_hora"] is True
    assert b.tribunales_revisados == 0 and b.tribunales_fallidos == 0 and b.busquedas_fallidas == 0
    assert svc.siguiente_busqueda(db, AHORA) is None
    assert svc.siguiente_busqueda(db, PROXIMA_HORA) is not None


@pytest.mark.asyncio
async def test_hourly_cap_counts_modals_and_pdfs(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 2)
    b, trs = _b(db, 1)
    drv = FakeDriver(tribunales=trs)
    await _run(db, drv, b, [])
    assert len(drv.modales_abiertos) == 1  # search + one modal = budget spent before the second modal
    assert b.pausa_hasta == PROXIMA_HORA and b.estado == "en_curso"


@pytest.mark.asyncio
async def test_hour_ledger_survives_runs_in_the_same_hour_and_resets_next_hour(db, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 1)
    b, trs = _b(db, 1)
    drv = FakeDriver(tribunales=trs)
    await _run(db, drv, b, [])
    assert len(drv.busquedas) == 1
    await _run(db, drv, b, [], ahora=datetime(2026, 11, 27, 12, 45))  # same Chile hour: budget still spent
    assert len(drv.busquedas) == 1
    assert b.pausa_hasta == PROXIMA_HORA
    await _run(db, drv, b, [], ahora=PROXIMA_HORA)  # next hour: fresh budget
    assert len(drv.busquedas) == 2
    assert b.pausa_hasta == datetime(2026, 11, 27, 14, 0)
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


# --- S25: the daily cap shows as a pause until the next Chile midnight -----------------------------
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
@pytest.mark.parametrize(
    "hoy,ahora,medianoche",
    [
        (date(2026, 11, 27), datetime(2026, 11, 27, 12, 30), datetime(2026, 11, 28, 3, 0)),  # summer, UTC-3
        (date(2026, 7, 10), datetime(2026, 7, 10, 12, 30), datetime(2026, 7, 11, 4, 0)),  # winter, UTC-4
    ],
)
async def test_daily_cap_pauses_until_next_chile_midnight(db, _sin_pausas, monkeypatch, hoy, ahora, medianoche):
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 1, raising=False)
    b = _busq_tope(db)
    resumen = await svc.procesar_busqueda(db, FakeDriver(), b, hoy=hoy, ahora=ahora)
    assert resumen["tope"] is True and "tope_hora" not in resumen
    assert b.estado == "en_curso" and b.terminada_at is None
    assert b.pausa_hasta == medianoche
    assert b.tribunales_revisados == 0 and b.tribunales_fallidos == 0 and b.busquedas_fallidas == 0
    assert not b.tribunales_fallidos_detalle
    assert svc.siguiente_busqueda(db, ahora) is None
    assert svc.siguiente_busqueda(db, medianoche) is not None


@pytest.mark.asyncio
async def test_daily_cap_pause_resumes_after_midnight(db, _sin_pausas, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 1, raising=False)
    b = _busq_tope(db)
    await svc.procesar_busqueda(db, FakeDriver(), b, hoy=HOY, ahora=AHORA)
    midnight = b.pausa_hasta
    drv = FakeDriver()
    for _ in range(5):  # one detail per Chile day until the search is done
        if b.estado != "en_curso":
            break
        dia = (midnight - timedelta(hours=1)).date() + timedelta(days=1)
        await svc.procesar_busqueda(db, drv, b, hoy=dia, ahora=midnight)
        midnight = b.pausa_hasta
    assert b.estado == "lista" and b.pausa_hasta is None


@pytest.mark.asyncio
async def test_backfill_keeps_the_daily_cap_pause(db, _sin_pausas, monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 1, raising=False)
    b = _busq_tope(db)
    await svc.procesar_busqueda(db, FakeDriver(), b, hoy=HOY, ahora=AHORA)
    pausa = b.pausa_hasta
    await svc.completar_pendientes(db, FakeDriver(), hoy=HOY, ahora=AHORA)
    db.refresh(b)
    assert b.estado == "en_curso" and b.pausa_hasta == pausa
