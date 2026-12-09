"""S21.3-S21.5: failed tribunals are recorded, retried (max 3), braked and never end `lista`."""

from datetime import datetime, timedelta

import pytest

from app.config import settings
from app.models.busqueda_publica import BusquedaPublica
from app.models.demanda_publica import DemandaPublica
from app.services import pjud_busqueda_fecha as svc
from tests.services.test_pjud_busqueda_fecha import D, FakeDriver, H, HOY, almacen_en_memoria  # noqa: F401 — S27.1 PDFs go to memory

AHORA = datetime(2026, 11, 27, 12, 0)


class Flaky(FakeDriver):
    """Fails the tribunals in ``malos`` (every call, or only the first ``veces`` calls)."""

    def __init__(self, malos=(), veces=None, **kw):
        super().__init__(**kw)
        self.malos = set(malos)
        self.veces = veces
        self.intentos: dict[str, int] = {}

    async def buscar(self, corte, tribunal, desde, hasta):
        self.intentos[tribunal] = self.intentos.get(tribunal, 0) + 1
        if tribunal in self.malos and (self.veces is None or self.intentos[tribunal] <= self.veces):
            self.busquedas.append((corte, tribunal, desde, hasta))
            raise RuntimeError(f"boom {tribunal}")
        return await super().buscar(corte, tribunal, desde, hasta)


@pytest.fixture(autouse=True)
def _cfg(monkeypatch):
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: "TEXTO")
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 150, raising=False)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_TRIBUNAL_S", 0)  # never really sleep (S22)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)


def _b(db, n):
    vals = [str(300 + i) for i in range(n)]
    b = BusquedaPublica(desde=D, hasta=H, tribunales=vals, estado="pendiente")
    db.add(b)
    db.commit()
    return b, [(v, f"T{v}") for v in vals]


async def _run(db, drv, b):
    return await svc.procesar_busqueda(db, drv, b, hoy=HOY, ahora=AHORA)


@pytest.mark.asyncio
async def test_failed_tribunal_is_recorded_and_not_counted_as_reviewed(db):
    b, trs = _b(db, 3)
    await _run(db, Flaky(malos={"301"}, tribunales=trs), b)
    assert b.tribunales_revisados == 2
    assert b.tribunales_fallidos == 1
    assert b.tribunales_fallidos_detalle == {"301": {"intentos": 1, "ultimo_error": "RuntimeError: boom 301"}}
    assert b.estado == "en_curso" and b.terminada_at is None
    assert b.ultimo_error == "RuntimeError: boom 301"


@pytest.mark.asyncio
async def test_lista_only_when_every_tribunal_succeeded_after_a_retry(db):
    b, trs = _b(db, 3)
    drv = Flaky(malos={"301"}, veces=1, tribunales=trs)
    await _run(db, drv, b)
    assert b.estado == "en_curso"
    await _run(db, drv, b)
    assert b.estado == "lista" and b.tribunales_revisados == 3
    assert b.tribunales_fallidos == 0 and not b.tribunales_fallidos_detalle
    assert b.terminada_at is not None and b.ultimo_error is None


@pytest.mark.asyncio
async def test_retries_up_to_three_attempts_then_incompleta(db):
    b, trs = _b(db, 3)
    drv = Flaky(malos={"301"}, tribunales=trs)
    for _ in range(3):
        assert b.estado != "incompleta"
        await _run(db, drv, b)
    assert drv.intentos["301"] == 3
    assert b.estado == "incompleta" and b.terminada_at is not None
    assert (b.tribunales_revisados, b.tribunales_fallidos) == (2, 1)
    assert b.tribunales_fallidos_detalle["301"]["intentos"] == 3
    assert b.ultimo_error == "RuntimeError: boom 301"


@pytest.mark.asyncio
async def test_exhausted_tribunals_are_never_attempted_a_fourth_time(db):
    b, trs = _b(db, 2)
    drv = Flaky(malos={"301"}, tribunales=trs)
    for _ in range(3):
        await _run(db, drv, b)
    b.estado = "en_curso"
    db.commit()
    await _run(db, drv, b)
    assert drv.intentos["301"] == 3 and b.estado == "incompleta"


@pytest.mark.asyncio
async def test_resume_does_not_skip_failed_tribunals_nor_redo_successful_ones(db):
    b, trs = _b(db, 3)
    drv = Flaky(malos={"300"}, veces=1, tribunales=trs)
    await _run(db, drv, b)
    drv.busquedas.clear()
    await _run(db, drv, b)
    assert [x[1] for x in drv.busquedas] == ["300"]
    assert b.estado == "lista"


@pytest.mark.asyncio
async def test_all_tribunals_failing_ends_incompleta_with_every_one_listed(db):
    b, trs = _b(db, 2)
    drv = Flaky(malos={"300", "301"}, tribunales=trs)
    for _ in range(3):
        await _run(db, drv, b)
    assert b.estado == "incompleta" and b.tribunales_fallidos == 2 and b.tribunales_revisados == 0
    assert db.query(DemandaPublica).count() == 0


@pytest.mark.asyncio
async def test_brake_after_three_consecutive_failures_pauses_30_minutes(db):
    b, trs = _b(db, 6)
    drv = Flaky(malos={"300", "301", "302", "303", "304", "305"}, tribunales=trs)
    res = await _run(db, drv, b)
    assert [x[1] for x in drv.busquedas] == ["300", "301", "302"]  # the 4th was never attempted
    assert b.estado == "en_curso" and b.terminada_at is None
    assert b.pausa_hasta == AHORA + timedelta(minutes=30)
    assert b.tribunales_fallidos == 3 and res.get("pausa") is True


@pytest.mark.asyncio
async def test_a_success_resets_the_consecutive_failure_count(db):
    b, trs = _b(db, 6)
    drv = Flaky(malos={"300", "301", "303", "304"}, tribunales=trs)
    await _run(db, drv, b)
    # 300,301 fail, 302 ok, 303,304 fail, 305 ok: never 3 in a row, so the whole queue ran
    assert set(drv.intentos) == {"300", "301", "302", "303", "304", "305"}
    assert b.tribunales_revisados == 2 and b.tribunales_fallidos == 4


@pytest.mark.asyncio
async def test_after_the_pause_the_next_run_continues_with_the_rest(db):
    b, trs = _b(db, 5)
    drv = Flaky(malos={"300", "301", "302"}, veces=1, tribunales=trs)
    await _run(db, drv, b)
    assert b.pausa_hasta is not None and b.tribunales_revisados == 0
    await _run(db, drv, b)
    assert b.pausa_hasta is None or b.pausa_hasta <= AHORA  # a run clears the pause it was waiting on
    assert b.estado == "lista" and b.tribunales_revisados == 5


@pytest.mark.asyncio
async def test_drained_queue_with_retries_left_also_waits_30_minutes(db):
    b, trs = _b(db, 3)
    await _run(db, Flaky(malos={"301"}, tribunales=trs), b)
    assert b.estado == "en_curso" and b.pausa_hasta == AHORA + timedelta(minutes=30)


@pytest.mark.asyncio
async def test_every_attempt_goes_through_the_driver_so_failed_ones_are_counted(db):
    b, trs = _b(db, 3)
    drv = Flaky(malos={"300", "301", "302"}, tribunales=trs)
    await _run(db, drv, b)
    assert len(drv.busquedas) == 3  # failed attempts are real driver calls (each takes the limiter)


@pytest.mark.asyncio
async def test_daily_cap_exhaustion_never_stops_the_listing(db, monkeypatch):
    """S28.1: the listing opens no modal, so the daily modal cap (S25) never stops it."""
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 1, raising=False)
    svc._registrar_detalle(db, HOY)
    b, trs = _b(db, 2)
    drv = FakeDriver(tribunales=trs)
    res = await _run(db, drv, b)
    assert res["tope"] is False and drv.modales_abiertos == []
    assert (b.estado, b.tribunales_fallidos, b.tribunales_revisados) == ("lista", 0, 2)


def test_siguiente_busqueda_skips_a_paused_search(db):
    b, _ = _b(db, 1)
    b.estado = "en_curso"
    b.pausa_hasta = AHORA + timedelta(minutes=5)
    db.commit()
    assert svc.siguiente_busqueda(db, ahora=AHORA) is None
    for ahora in (AHORA + timedelta(minutes=5), AHORA + timedelta(hours=1)):
        sig = svc.siguiente_busqueda(db, ahora=ahora)
        assert sig is not None and sig.id == b.id


def test_siguiente_busqueda_ignores_incompleta(db):
    b, _ = _b(db, 1)
    b.estado = "incompleta"
    db.commit()
    assert svc.siguiente_busqueda(db) is None
