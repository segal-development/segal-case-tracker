"""Station-loop hook for the on-request PJUD public "Búsqueda por Fecha" (S8-S12)."""

from datetime import date, datetime
from unittest.mock import AsyncMock, patch

import pytest

from app.config import settings
from app.models.busqueda_publica import BusquedaPublica
from app.models.tribunal_publico import TribunalPublico
from app.workers import sync_scheduler as ss

NOW = datetime(2026, 11, 25, 9, 0)


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(ss, "_publico_busy", False, raising=False)
    monkeypatch.setattr(ss, "_catalogo_fallo_at", None, raising=False)
    monkeypatch.setattr(settings, "PUBLICO_FECHA_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "PJUD_SCRAPING_ENABLED", True)
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 150, raising=False)


def _pendiente(db):
    db.add(BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["1"], estado="pendiente"))
    db.commit()


def _catalogo(db, at=None):
    db.add(TribunalPublico(value="1", nombre="A", actualizado_at=at or datetime.utcnow()))
    db.commit()


async def _hook(db, now=NOW, egress=(True, "9.9.9.9", "allowed")):
    run = AsyncMock(return_value={})
    with patch.object(ss, "_chile_now", return_value=now), \
         patch.object(ss, "egress_allowed", return_value=egress) as eg, \
         patch.object(ss, "_run_publico_busqueda", run):
        await ss._procesar_busquedas_publicas(db)
    return run, eg


def test_defaults():
    f = settings.model_fields
    assert f["PUBLICO_FECHA_ENABLED"].default is False
    assert f["PUBLICO_FECHA_MAX_DETALLES"].default == 0  # estacion-resiliencia S3.1: no daily cap
    assert "PUBLICO_FECHA_AFTER_HOUR" not in f and "PUBLICO_FECHA_CORTES" not in f


def test_no_automatic_daily_run_remains():
    assert not hasattr(ss, "_maybe_run_publico_fecha") and not hasattr(ss, "_publico_fecha_ranges")


@pytest.mark.asyncio
async def test_disabled_does_nothing(db, monkeypatch):
    _pendiente(db)
    monkeypatch.setattr(settings, "PUBLICO_FECHA_ENABLED", False)
    run, eg = await _hook(db)
    run.assert_not_called()
    eg.assert_not_called()


@pytest.mark.asyncio
async def test_scraping_off_does_nothing(db, monkeypatch):
    _pendiente(db)
    monkeypatch.setattr(settings, "PJUD_SCRAPING_ENABLED", False)
    run, eg = await _hook(db)
    run.assert_not_called()
    eg.assert_not_called()


@pytest.mark.asyncio
async def test_egress_refused_does_not_run(db):
    _pendiente(db)
    run, _ = await _hook(db, egress=(False, "1.2.3.4", "forbidden"))
    run.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("hh,mm", [(3, 30), (4, 0), (4, 29)])
async def test_restart_window_skips(db, hh, mm):
    _pendiente(db)
    run, eg = await _hook(db, now=datetime(2026, 11, 25, hh, mm))
    run.assert_not_called()
    eg.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("hh,mm", [(3, 29), (4, 30)])
async def test_window_edges_are_open(db, hh, mm):
    _pendiente(db)
    run, _ = await _hook(db, now=datetime(2026, 11, 25, hh, mm))
    run.assert_awaited_once()


@pytest.mark.asyncio
async def test_pending_search_runs_at_any_hour(db):
    _pendiente(db)
    _catalogo(db)
    run, _ = await _hook(db, now=datetime(2026, 11, 25, 5, 0))
    run.assert_awaited_once()


@pytest.mark.asyncio
async def test_nothing_to_do_opens_no_browser_nor_checks_egress(db):
    _catalogo(db)  # fresh catalogue, empty queue
    run, eg = await _hook(db)
    run.assert_not_called()
    eg.assert_not_called()


@pytest.mark.asyncio
async def test_finished_searches_do_not_trigger_a_run(db):
    _catalogo(db)
    db.add(BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["1"], estado="lista"))
    db.commit()
    run, _ = await _hook(db)
    run.assert_not_called()


@pytest.mark.asyncio
async def test_empty_catalogue_triggers_a_run_without_searches(db):
    run, _ = await _hook(db)
    run.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_catalogue_refresh_backs_off_for_an_hour(db, monkeypatch):
    """A failed refresh must not hit PJUD again on every station loop (only once per hour)."""
    monkeypatch.setattr(ss, "_catalogo_fallo_at", datetime.utcnow())
    run, eg = await _hook(db)  # empty catalogue, no search: nothing else to do
    run.assert_not_called()
    eg.assert_not_called()
    monkeypatch.setattr(ss, "_catalogo_fallo_at", datetime(2026, 1, 1))
    run, _ = await _hook(db)
    run.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_skips_catalogue_refresh_during_backoff_but_still_searches(db, monkeypatch):
    _pendiente(db)
    monkeypatch.setattr(ss, "_catalogo_fallo_at", datetime.utcnow())
    calls = []

    class FakeScraper:
        def __init__(self, headless=True):
            pass

        async def open_public_page(self):
            return object()

        async def stop(self):
            pass

    class FakeDriver:
        def __init__(self, page):
            pass

        async def listar_tribunales(self, corte):
            calls.append("listar")
            return [("1", "A")]

        async def buscar(self, corte, trib, desde, hasta):
            calls.append("buscar")
            return []

    with patch("app.scrapper.pjud.civil.CivilScraper", FakeScraper), \
         patch("app.scrapper.pjud.publico_fecha.PublicoFechaDriver", FakeDriver):
        await ss._run_publico_busqueda(db)
    assert calls == ["buscar"]


@pytest.mark.asyncio
async def test_catalogue_refresh_failure_starts_the_backoff(db):
    class FakeScraper:
        def __init__(self, headless=True):
            pass

        async def open_public_page(self):
            return object()

        async def stop(self):
            pass

    class FakeDriver:
        def __init__(self, page):
            pass

        async def listar_tribunales(self, corte):
            raise RuntimeError("Timeout 30000ms")

    with patch("app.scrapper.pjud.civil.CivilScraper", FakeScraper), \
         patch("app.scrapper.pjud.publico_fecha.PublicoFechaDriver", FakeDriver):
        await ss._run_publico_busqueda(db)
    assert ss._catalogo_fallo_at is not None


@pytest.mark.asyncio
async def test_stale_catalogue_triggers_a_run(db):
    _catalogo(db, at=datetime(2026, 1, 1))
    run, _ = await _hook(db)
    run.assert_awaited_once()


@pytest.mark.asyncio
async def test_exhausted_daily_budget_skips_the_pending_search(db, monkeypatch):
    _pendiente(db)
    _catalogo(db)
    from app.services import pjud_busqueda_fecha as svc

    # 0 now means "no daily cap" (S3.1), so exhaust a cap of 1 instead.
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 1, raising=False)
    svc._registrar_detalle(db, NOW.date())
    run, _ = await _hook(db)
    run.assert_not_called()


@pytest.mark.asyncio
async def test_daily_cap_zero_means_no_cap_and_the_pending_search_runs(db, monkeypatch):
    from app.services import pjud_busqueda_fecha as svc

    _pendiente(db)
    _catalogo(db)
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 0, raising=False)
    for _ in range(300):
        svc._registrar_detalle(db, NOW.date())
    run, _ = await _hook(db)
    run.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_concurrent_run(db):
    _pendiente(db)
    inner = []

    async def slow(_db):
        await ss._procesar_busquedas_publicas(_db)  # re-entry while one is running
        inner.append(ss._publico_busy)
        return {}

    run = AsyncMock(side_effect=slow)
    with patch.object(ss, "_chile_now", return_value=NOW), \
         patch.object(ss, "egress_allowed", return_value=(True, "1.1.1.1", "allowed")), \
         patch.object(ss, "_run_publico_busqueda", run):
        await ss._procesar_busquedas_publicas(db)
    assert run.await_count == 1 and inner == [True]
    assert ss._publico_busy is False


@pytest.mark.asyncio
async def test_failure_is_isolated_and_releases_the_lock(db):
    _pendiente(db)
    run = AsyncMock(side_effect=RuntimeError("boom"))
    with patch.object(ss, "_chile_now", return_value=NOW), \
         patch.object(ss, "egress_allowed", return_value=(True, "1.1.1.1", "allowed")), \
         patch.object(ss, "_run_publico_busqueda", run):
        await ss._procesar_busquedas_publicas(db)  # must not raise
    assert ss._publico_busy is False


@pytest.mark.asyncio
async def test_run_refreshes_catalogue_then_processes_oldest_search(db):
    """_run_publico_busqueda with a fake browser/driver: one session, catalogue first."""
    _pendiente(db)
    calls = []

    class FakeScraper:
        def __init__(self, headless=True):
            calls.append("scraper")

        async def open_public_page(self):
            calls.append("open")
            return object()

        async def stop(self):
            calls.append("stop")

    class FakeDriver:
        def __init__(self, page):
            pass

        async def listar_tribunales(self, corte):
            calls.append(("listar", corte))
            return [("1", "A")]

        async def buscar(self, corte, trib, desde, hasta):
            calls.append(("buscar", corte, trib))
            return []

    with patch("app.scrapper.pjud.civil.CivilScraper", FakeScraper), \
         patch("app.scrapper.pjud.publico_fecha.PublicoFechaDriver", FakeDriver):
        stats = await ss._run_publico_busqueda(db)
    assert calls == ["scraper", "open", ("listar", "0"), ("buscar", "0", "1"), "stop"]
    assert stats["catalogo"] == 1
    assert db.query(BusquedaPublica).one().estado == "lista"


# --- S13: its own 5-minute station job ---------------------------------------------------------
def _start_with_fake_scheduler(monkeypatch):
    from unittest.mock import MagicMock

    fake = MagicMock(running=False)
    monkeypatch.setattr(ss, "_scheduler", fake)
    ss.start_scheduler()
    return {c.kwargs["id"]: c for c in fake.add_job.call_args_list}


def test_job_is_registered_every_5_minutes_in_the_station(monkeypatch):
    from datetime import timedelta

    jobs = _start_with_fake_scheduler(monkeypatch)
    call = jobs["publico_busquedas"]
    assert call.args[0] is ss._publico_busquedas_job
    assert call.kwargs["trigger"].interval == timedelta(minutes=5)
    assert call.kwargs["max_instances"] == 1 and call.kwargs["coalesce"] is True
    assert call.kwargs["replace_existing"] is True
    assert "sync_all_lawyers" in jobs


def test_job_is_not_registered_when_scraping_is_disabled(monkeypatch):
    monkeypatch.setattr(settings, "PJUD_SCRAPING_ENABLED", False)
    jobs = _start_with_fake_scheduler(monkeypatch)
    assert "publico_busquedas" not in jobs and "sync_all_lawyers" in jobs


@pytest.mark.asyncio
async def test_job_runs_the_hook_with_its_own_short_lived_session(monkeypatch):
    from unittest.mock import MagicMock

    session = MagicMock()
    hook = AsyncMock()
    monkeypatch.setattr(ss, "SessionLocal", lambda: session)
    monkeypatch.setattr(ss, "_procesar_busquedas_publicas", hook)
    await ss._publico_busquedas_job()
    hook.assert_awaited_once_with(session)
    session.close.assert_called_once()


@pytest.mark.asyncio
async def test_job_closes_its_session_even_when_the_hook_raises(monkeypatch):
    from unittest.mock import MagicMock

    session = MagicMock()
    monkeypatch.setattr(ss, "SessionLocal", lambda: session)
    monkeypatch.setattr(ss, "_procesar_busquedas_publicas", AsyncMock(side_effect=RuntimeError("x")))
    with pytest.raises(RuntimeError):
        await ss._publico_busquedas_job()
    session.close.assert_called_once()


@pytest.mark.asyncio
async def test_job_does_not_overlap_a_running_search(db, monkeypatch):
    from unittest.mock import MagicMock

    _pendiente(db)
    monkeypatch.setattr(ss, "SessionLocal", lambda: db)
    monkeypatch.setattr(ss, "_publico_busy", True)
    run = AsyncMock(return_value={})
    with patch.object(ss, "_chile_now", return_value=NOW), \
         patch.object(ss, "egress_allowed", return_value=(True, "1.1.1.1", "allowed")), \
         patch.object(ss, "_run_publico_busqueda", run), \
         patch.object(db, "close", MagicMock()):
        await ss._publico_busquedas_job()
    run.assert_not_called()


def test_the_lawyer_loop_no_longer_runs_the_public_searches():
    import inspect

    src = inspect.getsource(ss)
    assert src.count("_procesar_busquedas_publicas(") == 2  # its definition + the job's only call
    assert "_publico_busquedas_job" in src


@pytest.mark.asyncio
async def test_paused_search_does_not_trigger_a_run_until_the_pause_ends(db):
    from datetime import timedelta

    _catalogo(db)
    db.add(BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["1"], estado="en_curso",
                           pausa_hasta=datetime.utcnow() + timedelta(minutes=20)))
    db.commit()
    run, eg = await _hook(db)
    run.assert_not_called()
    eg.assert_not_called()
    b = db.query(BusquedaPublica).one()
    b.pausa_hasta = datetime.utcnow() - timedelta(seconds=1)
    db.commit()
    run, _ = await _hook(db)
    run.assert_awaited_once()


# --- S24.4: backfill of saved causas, only when the active search has no work -------------------
def _guardada(db, nombre="A"):
    from app.models.demanda_publica import DemandaPublica

    db.add(DemandaPublica(rol="C-1-2026", tribunal=nombre, caratulado="x", fecha_ingreso=date(2026, 11, 1), litigantes=[]))
    db.commit()


@pytest.mark.asyncio
async def test_causa_pending_backfill_triggers_a_run(db):
    _catalogo(db)
    _guardada(db)
    run, eg = await _hook(db)
    run.assert_awaited_once()
    eg.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("hecho", ["demandas-publicas/1.pdf", ""], ids=["stored", "marked-unreadable"])
async def test_causa_without_a_stored_pdf_triggers_a_run(db, hecho):
    """S27.4 (was S3.2's "token, no text yet"): a causa with RUTs but no stored PDF is backfill work,
    until its PDF is stored or it is marked ("") as unreadable / no longer returned."""
    from app.models.demanda_publica import DemandaPublica

    _catalogo(db)
    db.add(DemandaPublica(rol="C-3-2026", tribunal="A", caratulado="x", fecha_ingreso=date(2026, 11, 1),
                          litigantes=[], partes_rut=[{"rol": "DDO.", "nombre": "N", "rut": "1-9"}],
                          pjud_doc_token="T.T.T", texto_demanda="texto"))
    db.commit()
    run, _ = await _hook(db)
    run.assert_awaited_once()
    db.query(DemandaPublica).one().pdf_storage_key = hecho
    db.commit()
    run, _ = await _hook(db)
    run.assert_not_called()


@pytest.mark.asyncio
async def test_backfill_not_pending_when_tribunal_is_not_searchable_or_done(db):
    from app.models.demanda_publica import DemandaPublica

    _catalogo(db)
    _guardada(db, nombre="Desconocido")
    run, _ = await _hook(db)
    run.assert_not_called()
    _guardada_ok = DemandaPublica(rol="C-2-2026", tribunal="A", caratulado="x", litigantes=[], partes_rut=[])
    db.add(_guardada_ok)
    db.commit()
    run, _ = await _hook(db)
    run.assert_not_called()


@pytest.mark.asyncio
async def test_backfill_does_not_trigger_when_the_hour_budget_is_spent(db, monkeypatch):
    from app.models.busqueda_fecha_run import BusquedaFechaRun
    from app.services import pjud_busqueda_fecha as svc

    _catalogo(db)
    _guardada(db)
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 1, raising=False)
    now = datetime(2026, 11, 25, 9, 0)
    db.add(BusquedaFechaRun(fecha=now.date(), corte="0", status="done", started_at=datetime.utcnow(),
                            contadores={"acciones_por_hora": {now.strftime("%Y-%m-%dT%H"): 1}}))
    db.commit()
    monkeypatch.setattr(svc, "_hora_chile", lambda t: now)
    run, _ = await _hook(db, now=now)
    run.assert_not_called()


def _fakes(calls, *, backfill_result=None):
    class FakeScraper:
        def __init__(self, headless=True):
            pass

        async def open_public_page(self):
            return object()

        async def stop(self):
            pass

    class FakeDriver:
        def __init__(self, page):
            pass

    return FakeScraper, FakeDriver


@pytest.mark.asyncio
async def test_run_backfills_only_when_the_search_has_no_work(db, monkeypatch):
    from app.services import pjud_busqueda_fecha as svc

    _catalogo(db)
    _guardada(db)
    calls = []

    async def fake_completar(_db, driver, **kw):
        calls.append("backfill")
        return {"completadas": 1}

    async def fake_procesar(_db, driver, b, **kw):
        calls.append("search")
        b.estado = "lista"
        _db.commit()
        return {}

    monkeypatch.setattr(svc, "completar_pendientes", fake_completar)
    monkeypatch.setattr(svc, "procesar_busqueda", fake_procesar)
    scraper, driver = _fakes(calls)
    with patch("app.scrapper.pjud.civil.CivilScraper", scraper), \
         patch("app.scrapper.pjud.publico_fecha.PublicoFechaDriver", driver):
        stats = await ss._run_publico_busqueda(db)
        assert calls == ["backfill"] and stats["backfill"] == {"completadas": 1}
        calls.clear()
        _pendiente(db)  # an active search with work: it goes first and the backfill waits
        stats = await ss._run_publico_busqueda(db)
        assert calls == ["search"] and "backfill" not in stats
