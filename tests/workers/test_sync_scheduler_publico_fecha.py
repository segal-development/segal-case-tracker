"""Station-loop hook for the on-request PJUD public "Búsqueda por Fecha" (S8-S12)."""

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from app.config import settings
from app.models.busqueda_publica import BusquedaPublica
from app.models.tribunal_publico import TribunalPublico
from app.workers import sync_scheduler as ss
from tests.services.test_pjud_busqueda_fecha import almacen_en_memoria  # noqa: F401 — PDFs to memory, never to disk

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
async def test_exhausted_daily_modal_cap_does_not_stop_the_listing(db, monkeypatch):
    """Was ``..._skips_the_pending_search``: S28.1 the listing opens no modal, so the daily modal cap
    (S25) only stops the confirmation queue."""
    _pendiente(db)
    _catalogo(db)
    from app.services import pjud_busqueda_fecha as svc

    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 1, raising=False)
    svc._registrar_detalle(db, NOW.date())
    run, _ = await _hook(db)
    run.assert_awaited_once()


@pytest.mark.asyncio
async def test_exhausted_daily_modal_cap_skips_the_confirmation(db, monkeypatch):
    from app.services import pjud_busqueda_fecha as svc

    _catalogo(db)
    _guardada(db)
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 1, raising=False)
    svc._registrar_detalle(db, NOW.date())
    run, eg = await _hook(db)
    run.assert_not_called()
    eg.assert_not_called()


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
async def test_confirmed_causa_without_a_stored_pdf_triggers_a_run_until_stored_or_marked(db, hecho):
    """S30.1 (was S29.1 "only when requested"): a confirmed causa without a stored PDF is work of the
    automatic PDF queue, requested or not, until its PDF is stored or marked ("") as unreadable; a
    causa inside its S30.4 backoff is not work until the backoff ends."""
    from app.models.demanda_publica import DemandaPublica

    _catalogo(db)
    db.add(DemandaPublica(rol="C-3-2026", tribunal="A", caratulado="x", fecha_ingreso=date(2026, 11, 1),
                          litigantes=[], partes_rut=[{"rol": "DDO.", "nombre": "N", "rut": "1-9"}],
                          pjud_doc_token="T.T.T", texto_demanda="texto"))
    db.commit()
    run, _ = await _hook(db)
    run.assert_awaited_once()
    d = db.query(DemandaPublica).one()
    d.pdf_intentos, d.pdf_reintento_at = 1, datetime.utcnow() + timedelta(hours=1)
    db.commit()
    run, _ = await _hook(db)
    run.assert_not_called()
    d.pdf_reintento_at = datetime.utcnow() - timedelta(minutes=1)
    db.commit()
    run, _ = await _hook(db)
    run.assert_awaited_once()
    d.pdf_storage_key = hecho
    db.commit()
    run, _ = await _hook(db)
    run.assert_not_called()


@pytest.mark.asyncio
async def test_automatic_pdf_work_waits_for_the_pjud_pause_and_tracking_health(db, monkeypatch):
    """S30.3: the automatic queue sits behind the PJUD block pause and the tracking-health gate."""
    from app.models.demanda_publica import DemandaPublica
    from app.services import pjud_busqueda_fecha as svc

    _catalogo(db)
    db.add(DemandaPublica(rol="C-3-2026", tribunal="A", caratulado="x", fecha_ingreso=date(2026, 11, 1),
                          litigantes=[], partes_rut=[{"rol": "DDO.", "nombre": "N", "rut": "1-9"}]))
    db.commit()
    with patch.object(ss, "_pjud_en_pausa", return_value=True):
        run, eg = await _hook(db)
    run.assert_not_called()
    eg.assert_not_called()
    monkeypatch.setattr(svc, "seguimiento_fallando", lambda _db: True)
    run, eg = await _hook(db)
    run.assert_not_called()
    eg.assert_not_called()


@pytest.mark.asyncio
async def test_a_requested_pdf_waits_while_tracking_is_failing(db, monkeypatch):
    """S29.3: the PDF requests run behind the same tracking-health gate as the confirmation."""
    from app.models.demanda_publica import DemandaPublica
    from app.services import pjud_busqueda_fecha as svc

    _catalogo(db)
    db.add(DemandaPublica(rol="C-3-2026", tribunal="A", caratulado="x", fecha_ingreso=date(2026, 11, 1),
                          litigantes=[], partes_rut=[{"rol": "DDO.", "nombre": "N", "rut": "1-9"}],
                          pdf_solicitado_at=datetime(2026, 11, 25, 8, 0)))
    db.commit()
    monkeypatch.setattr(svc, "seguimiento_fallando", lambda _db: True)
    run, eg = await _hook(db)
    run.assert_not_called()
    eg.assert_not_called()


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
async def test_run_confirms_only_when_no_search_has_listing_work(db, monkeypatch):
    """S28.5 (was ``test_run_backfills_only_when_the_search_has_no_work``): one run lists first and,
    in the same browser session, goes on with the confirmation queue once the listing has no work,
    instead of leaving it for the next 5-minute fire."""
    from app.services import pjud_busqueda_fecha as svc

    _catalogo(db)
    _guardada(db)
    calls = []

    async def fake_confirmar(_db, driver, **kw):
        calls.append("confirmar")
        return {"confirmadas": 1}

    async def fake_procesar(_db, driver, b, **kw):
        calls.append("listar")
        b.estado = "lista"
        _db.commit()
        return {}

    monkeypatch.setattr(svc, "confirmar_pendientes", fake_confirmar)
    monkeypatch.setattr(svc, "procesar_busqueda", fake_procesar)
    scraper, driver = _fakes(calls)
    with patch("app.scrapper.pjud.civil.CivilScraper", scraper), \
         patch("app.scrapper.pjud.publico_fecha.PublicoFechaDriver", driver):
        stats = await ss._run_publico_busqueda(db)
        assert calls == ["confirmar"] and stats["confirmacion"] == {"confirmadas": 1}
        calls.clear()
        _pendiente(db)  # a search with listing work goes first; the queue follows in the same run
        stats = await ss._run_publico_busqueda(db)
        assert calls == ["listar", "confirmar"]


@pytest.mark.asyncio
async def test_run_does_not_confirm_while_the_listing_is_paused_for_the_hour(db, monkeypatch):
    from app.services import pjud_busqueda_fecha as svc

    _catalogo(db)
    _guardada(db)
    _pendiente(db)
    calls = []

    async def fake_procesar(_db, driver, b, **kw):
        calls.append("listar")
        b.pausa_hasta = datetime.utcnow() + timedelta(minutes=30)
        _db.commit()
        return {"tope_hora": True}

    async def fake_confirmar(_db, driver, **kw):
        calls.append("confirmar")
        return {}

    monkeypatch.setattr(svc, "procesar_busqueda", fake_procesar)
    monkeypatch.setattr(svc, "confirmar_pendientes", fake_confirmar)
    scraper, driver = _fakes(calls)
    with patch("app.scrapper.pjud.civil.CivilScraper", scraper), \
         patch("app.scrapper.pjud.publico_fecha.PublicoFechaDriver", driver):
        await ss._run_publico_busqueda(db)
    assert calls == ["listar"]


@pytest.mark.asyncio
async def test_run_does_not_confirm_when_tracking_started_failing(db, monkeypatch):
    from app.services import pjud_busqueda_fecha as svc

    _catalogo(db)
    _guardada(db)
    calls = []

    async def fake_confirmar(_db, driver, **kw):
        calls.append("confirmar")
        return {}

    monkeypatch.setattr(svc, "confirmar_pendientes", fake_confirmar)
    monkeypatch.setattr(svc, "seguimiento_fallando", lambda _db: True)
    scraper, driver = _fakes(calls)
    with patch("app.scrapper.pjud.civil.CivilScraper", scraper), \
         patch("app.scrapper.pjud.publico_fecha.PublicoFechaDriver", driver):
        await ss._run_publico_busqueda(db)
    assert calls == []


@pytest.mark.asyncio
async def test_run_serves_confirmation_and_requests_before_the_automatic_pdf_queue(db, monkeypatch):
    """S30.3: in one run, the S29 queue (por_confirmar + manual requests) goes first; the automatic
    PDF queue follows in the same browser only once nothing is left to confirm or request."""
    from app.models.demanda_publica import CONFIRMADA, POR_CONFIRMAR, DemandaPublica
    from app.services import pjud_busqueda_fecha as svc
    from tests.services.test_pjud_busqueda_fecha import TRIB
    from tests.services.test_pjud_busqueda_pdf_pedido import RUTS, Registro

    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 0, raising=False)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: "TEXTO")
    db.add(TribunalPublico(value="259", nombre=TRIB, actualizado_at=datetime.utcnow()))
    d25 = date(2026, 11, 25)
    db.add_all([
        DemandaPublica(rol="C-1002-2026", tribunal=TRIB, caratulado="x", fecha_ingreso=d25, litigantes=[],
                       partes_rut=RUTS, estado_confirmacion=CONFIRMADA),  # automatic
        DemandaPublica(rol="C-1003-2026", tribunal=TRIB, caratulado="x", fecha_ingreso=d25, litigantes=[],
                       partes_rut=RUTS, estado_confirmacion=CONFIRMADA,
                       pdf_solicitado_at=datetime(2026, 11, 25, 8, 0)),  # requested (S29)
        DemandaPublica(rol="C-1004-2026", tribunal=TRIB, caratulado="x", fecha_ingreso=date(2026, 11, 24),
                       litigantes=[], estado_confirmacion=POR_CONFIRMAR),  # candidate
    ])
    db.commit()
    drv = Registro()

    class FakeScraper:
        def __init__(self, headless=True):
            pass

        async def open_public_page(self):
            return object()

        async def stop(self):
            pass

    with patch("app.scrapper.pjud.civil.CivilScraper", FakeScraper), \
         patch("app.scrapper.pjud.publico_fecha.PublicoFechaDriver", lambda page: drv):
        stats = await ss._run_publico_busqueda(db)
    modales = [e for e in drv.eventos if e.startswith("modal:")]
    assert modales == ["modal:C-1003-2026", "modal:C-1004-2026", "modal:C-1002-2026"]
    assert stats["confirmacion"]["pdfs"] == 1 and stats["pdf_automatico"]["pdfs"] == 1
    db.expire_all()
    assert all(d.pdf_storage_key for d in db.query(DemandaPublica).filter(DemandaPublica.rol != "C-1004-2026"))


@pytest.mark.asyncio
async def test_run_does_not_start_the_automatic_queue_when_tracking_started_failing(db, monkeypatch):
    from app.models.demanda_publica import DemandaPublica
    from app.services import pjud_busqueda_fecha as svc

    _catalogo(db)
    db.add(DemandaPublica(rol="C-3-2026", tribunal="A", caratulado="x", fecha_ingreso=date(2026, 11, 1),
                          litigantes=[], partes_rut=[{"rol": "DDO.", "nombre": "N", "rut": "1-9"}]))
    db.commit()
    calls = []

    async def fake_auto(_db, driver, **kw):
        calls.append("auto")
        return {}

    monkeypatch.setattr(svc, "descargar_pdfs_automaticos", fake_auto)
    monkeypatch.setattr(svc, "seguimiento_fallando", lambda _db: True)
    scraper, driver = _fakes(calls)
    with patch("app.scrapper.pjud.civil.CivilScraper", scraper), \
         patch("app.scrapper.pjud.publico_fecha.PublicoFechaDriver", driver):
        await ss._run_publico_busqueda(db)
    assert calls == []


# --- S28.5: pace. Fakes + a fake clock drive the real 5-minute job for hours --------------------
class _Reloj:
    """Fake wall clock (naive UTC) shared by the service, the driver and the scheduler."""

    def __init__(self, inicio):
        self.t = inicio

    def avanzar(self, segundos):
        from datetime import timedelta

        self.t += timedelta(seconds=segundos)


def _instalar_reloj(monkeypatch, reloj):
    import types
    from datetime import UTC
    from zoneinfo import ZoneInfo

    from app.services import pjud_busqueda_fecha as svc

    class FakeDT(datetime):
        @classmethod
        def utcnow(cls):
            return reloj.t

        @classmethod
        def now(cls, tz=None):
            return reloj.t.replace(tzinfo=UTC).astimezone(tz) if tz else reloj.t

    async def dormir(segundos):
        reloj.avanzar(segundos)

    monkeypatch.setattr(svc, "datetime", FakeDT)
    monkeypatch.setattr(svc, "asyncio", types.SimpleNamespace(sleep=dormir))
    monkeypatch.setattr(svc, "random", types.SimpleNamespace(uniform=lambda a, b: (a + b) / 2))
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: "TEXTO")
    chile = ZoneInfo("America/Santiago")
    monkeypatch.setattr(ss, "_chile_now", lambda: reloj.t.replace(tzinfo=UTC).astimezone(chile).replace(tzinfo=None))
    monkeypatch.setattr(ss, "egress_allowed", lambda: (True, "9.9.9.9", "allowed"))


def _sim_fakes(reloj, acciones, *, filas_por_tribunal=10, durs=(15, 10, 5), vida_token=None, todos=None,
               traza=None):
    """Scraper + driver whose PJUD calls take fake time and are logged with their Chile hour.

    ``vida_token`` (seconds) models the detalle JWT of a search answer (~30 min, L7): a modal opened
    with an older token waits for the modal 60 s and fails (logged as ``modal_vencido``). ``todos``
    (catalogue values) adds the single corte-"Todos" search (S3.3): one call answers all of them.
    ``traza`` (S34), when given, also gets ``(chile hour, time, kind, (tribunal, desde, hasta) or rol)`` per call.
    """
    from datetime import timedelta
    from pathlib import Path

    from app.scrapper.pjud.publico_fecha import FilaResultado
    from app.services import pjud_busqueda_fecha as svc

    fix = Path(__file__).resolve().parents[1] / "fixtures" / "pjud_publico"
    sin = (fix / "modal_sin_abogado.html").read_text(encoding="utf-8")
    con = (fix / "modal_con_abogado.html").read_text(encoding="utf-8")
    t_buscar, t_modal, t_pdf = durs
    abiertos = {"browsers": 0}
    emitidos: dict[str, datetime] = {}

    class Scraper:
        def __init__(self, headless=True):
            pass

        async def open_public_page(self):
            abiertos["browsers"] += 1
            return object()

        async def stop(self):
            pass

    def _filas(trib, desde):
        out = []
        for i in range(filas_por_tribunal):
            tok = f"tok-{trib}-{i}-{len(emitidos)}"
            emitidos[tok] = reloj.t
            out.append(FilaResultado(rol=f"C-{trib}{i:02d}-2026", fecha=desde, caratulado=f"BANCO {i} / PERSONA {i}",
                                     tribunal=f"Juzgado {trib}", detalle=tok))
        return out

    class Driver:
        def __init__(self, page):
            pass

        def _log(self, que, arg=None):
            acciones.append((svc._clave_hora(reloj.t), que))
            if traza is not None:
                traza.append((svc._clave_hora(reloj.t), reloj.t, que, arg))

        async def buscar(self, corte, trib, desde, hasta):
            reloj.avanzar(t_buscar)
            self._log("buscar", (trib, desde, hasta))
            return _filas(trib, desde)

        async def buscar_todos(self, desde, hasta):
            if todos is None:
                raise RuntimeError("PJUD rejected the search: Debe seleccionar un tribunal")
            reloj.avanzar(t_buscar)
            self._log("buscar")
            return [f for v in todos for f in _filas(v, desde)]

        async def abrir_detalle(self, fila):
            if vida_token is not None and reloj.t - emitidos[fila.detalle] > timedelta(seconds=vida_token):
                reloj.avanzar(60)
                self._log("modal_vencido")
                raise RuntimeError("Page.wait_for_function: Timeout 60000ms exceeded")
            reloj.avanzar(t_modal)
            self._log("modal", fila.rol)
            return con if int(fila.rol.split("-")[1][-2:]) % 3 == 0 else sin

        async def descargar_demanda(self, valor):
            reloj.avanzar(t_pdf)
            self._log("pdf")
            return b"%PDF-1.4"

    return Scraper, Driver, abiertos


async def _simular(db, reloj, horas):
    """Fire the job on its 5-minute slots; a slot that falls inside a running run is skipped
    (APScheduler ``max_instances=1``), so the next run starts on the first slot after it ends."""
    from datetime import timedelta

    fin = reloj.t + timedelta(hours=horas)
    slot = reloj.t
    while slot < fin:
        reloj.t = max(reloj.t, slot)
        await ss._procesar_busquedas_publicas(db)
        slot += timedelta(minutes=5)
        while slot < reloj.t:
            slot += timedelta(minutes=5)


def _sim_busqueda(db, reloj, n_tribunales=20):
    vals = [str(500 + i) for i in range(n_tribunales)]
    for v in vals:
        db.add(TribunalPublico(value=v, nombre=f"Juzgado {v}", actualizado_at=reloj.t))
    b = BusquedaPublica(desde=date(2026, 12, 1), hasta=date(2026, 12, 5), tribunales=vals, estado="pendiente",
                        creada_at=reloj.t)
    db.add(b)
    db.commit()
    return b


@pytest.mark.asyncio
async def test_pace_reaches_the_hourly_budget_with_the_default_pauses(db, monkeypatch):
    """S28.5: 20 tribunals × 10 C causas, pauses 60 s / 20 s (the defaults before S35.2), budget 90, tracking healthy.
    Every full hour must spend (almost) the whole budget, never more."""
    from collections import Counter

    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 90)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_TRIBUNAL_S", 60)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 20)
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 0, raising=False)
    reloj = _Reloj(datetime(2026, 12, 9, 12, 0))  # 09:00 Chile
    _instalar_reloj(monkeypatch, reloj)
    acciones: list = []
    scraper, driver, _ = _sim_fakes(reloj, acciones)
    _sim_busqueda(db, reloj)
    with patch("app.scrapper.pjud.civil.CivilScraper", scraper), \
         patch("app.scrapper.pjud.publico_fecha.PublicoFechaDriver", driver):
        await _simular(db, reloj, horas=3)
    por_hora = Counter(h for h, _ in acciones)
    assert [por_hora[h] for h in ("2026-12-09T09", "2026-12-09T10")] >= [81, 81], por_hora
    assert max(por_hora.values()) <= 91, por_hora  # a PDF after a paid modal may pass the cap by one


def _pace_cfg(monkeypatch):
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 90)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_TRIBUNAL_S", 60)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 20)
    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 0, raising=False)


@pytest.mark.asyncio
async def test_pace_stays_at_the_budget_when_detalle_tokens_expire(db, monkeypatch):
    """S28.5 reproduction: a "todos" search answered by ONE single search (S3.3, ~690 C causas). Its
    detalle tokens live ~30 min (L7). Modal + inline PDF (S27.1) cost ~50 s per causa, so the old
    one-phase run outlived the answer: after ~30 min every modal waited 60 s and failed, the hour's
    budget was never reached, and the run kept going on the dead answer for hours (useful pace ~0).
    Two phases (S28) re-search a tribunal right before confirming its causas, so every full hour
    after the listing spends the budget on useful actions."""
    from collections import Counter

    _pace_cfg(monkeypatch)
    reloj = _Reloj(datetime(2026, 12, 9, 12, 0))  # 09:00 Chile
    _instalar_reloj(monkeypatch, reloj)
    acciones: list = []
    vals = [str(500 + i) for i in range(230)]
    scraper, driver, _ = _sim_fakes(reloj, acciones, filas_por_tribunal=3, durs=(15, 20, 10), vida_token=30 * 60,
                                    todos=vals)
    for v in vals:
        db.add(TribunalPublico(value=v, nombre=f"Juzgado {v}", actualizado_at=reloj.t))
    db.add(BusquedaPublica(desde=date(2026, 12, 8), hasta=date(2026, 12, 8), tribunales=["todos"],
                           estado="pendiente", creada_at=reloj.t))
    db.commit()
    with patch("app.scrapper.pjud.civil.CivilScraper", scraper), \
         patch("app.scrapper.pjud.publico_fecha.PublicoFechaDriver", driver):
        await _simular(db, reloj, horas=4)
    utiles = Counter(h for h, que in acciones if que != "modal_vencido")
    vencidos = Counter(h for h, que in acciones if que == "modal_vencido")
    horas = ("2026-12-09T10", "2026-12-09T11", "2026-12-09T12")
    assert [utiles[h] >= 81 for h in horas] == [True, True, True], (utiles, vencidos)
    assert sum(vencidos.values()) == 0, vencidos


# --- S32: one search at a time, complete ----------------------------------------------------------
def _de_busqueda(db, rol="C-5-2026", estado="por_confirmar"):
    """A listed search with one causa still to confirm (work of the active search)."""
    from app.models.busqueda_publica import BusquedaPublicaDemanda
    from app.models.demanda_publica import DemandaPublica

    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["1"], estado="lista")
    d = DemandaPublica(rol=rol, tribunal="A", caratulado="x", fecha_ingreso=date(2026, 11, 1), litigantes=[],
                       estado_confirmacion=estado)
    db.add_all([b, d])
    db.flush()
    db.add(BusquedaPublicaDemanda(busqueda_id=b.id, demanda_id=d.id))
    db.commit()
    return b


def _registrar_colas(monkeypatch, calls):
    from app.services import pjud_busqueda_fecha as svc

    async def fake_activa(_db, driver, **kw):
        calls.append("activa")
        return {"pdfs": 1}

    async def fake_confirmar(_db, driver, **kw):
        calls.append("confirmar")
        return {}

    async def fake_auto(_db, driver, **kw):
        calls.append("auto")
        return {}

    async def fake_procesar(_db, driver, b, **kw):
        calls.append("listar")
        b.estado = "lista"
        _db.commit()
        return {}

    monkeypatch.setattr(svc, "trabajar_busqueda_activa", fake_activa)
    monkeypatch.setattr(svc, "confirmar_pendientes", fake_confirmar)
    monkeypatch.setattr(svc, "descargar_pdfs_automaticos", fake_auto)
    monkeypatch.setattr(svc, "procesar_busqueda", fake_procesar)


async def _correr(db, calls):
    scraper, driver = _fakes(calls)
    with patch("app.scrapper.pjud.civil.CivilScraper", scraper), \
         patch("app.scrapper.pjud.publico_fecha.PublicoFechaDriver", driver):
        return await ss._run_publico_busqueda(db)


@pytest.mark.asyncio
async def test_run_works_the_active_search_instead_of_the_global_queues(db, monkeypatch):
    """S32.1: while a search has work, the run serves it (requests first, inside the worker) and the
    global confirmation and automatic PDF queues wait."""
    _catalogo(db)
    _de_busqueda(db)
    calls: list = []
    _registrar_colas(monkeypatch, calls)
    stats = await _correr(db, calls)
    assert calls == ["activa"] and stats["busqueda_activa"] == {"pdfs": 1}


@pytest.mark.asyncio
async def test_preserve_the_listing_goes_before_the_active_search(db, monkeypatch):
    _catalogo(db)
    _de_busqueda(db)
    _pendiente(db)
    calls: list = []
    _registrar_colas(monkeypatch, calls)
    await _correr(db, calls)
    assert calls == ["listar", "activa"]


@pytest.mark.asyncio
async def test_preserve_without_any_search_work_the_global_queues_run_as_before(db, monkeypatch):
    _catalogo(db)
    _guardada(db)  # not linked to any search; confirmed without a PDF, so the S30 queue follows
    calls: list = []
    _registrar_colas(monkeypatch, calls)
    await _correr(db, calls)
    assert calls == ["confirmar", "auto"]


@pytest.mark.asyncio
async def test_preserve_tracking_failing_keeps_the_active_search_waiting(db, monkeypatch):
    from app.services import pjud_busqueda_fecha as svc

    _catalogo(db)
    _de_busqueda(db)
    calls: list = []
    _registrar_colas(monkeypatch, calls)
    monkeypatch.setattr(svc, "seguimiento_fallando", lambda _db: True)
    await _correr(db, calls)
    assert calls == []
    run, eg = await _hook(db)
    run.assert_not_called()
    eg.assert_not_called()


@pytest.mark.asyncio
async def test_preserve_the_pjud_pause_and_the_hourly_ledger_hold_the_active_search(db, monkeypatch):
    from app.models.busqueda_fecha_run import BusquedaFechaRun
    from app.services import pjud_busqueda_fecha as svc

    _catalogo(db)
    _de_busqueda(db, estado="confirmada_sin_abogado")  # confirmed, PDF still to read
    run, _ = await _hook(db)
    run.assert_awaited_once()
    with patch.object(ss, "_pjud_en_pausa", return_value=True):
        run, eg = await _hook(db)
    run.assert_not_called()
    eg.assert_not_called()
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 1, raising=False)
    db.add(BusquedaFechaRun(fecha=NOW.date(), corte="0", status="done", started_at=datetime.utcnow(),
                            contadores={"acciones_por_hora": {NOW.strftime("%Y-%m-%dT%H"): 1}}))
    db.commit()
    monkeypatch.setattr(svc, "_hora_chile", lambda t: NOW)
    assert svc.busqueda_activa_con_presupuesto(db, NOW.date()) is False
    run, _ = await _hook(db)
    run.assert_not_called()


@pytest.mark.asyncio
async def test_run_completes_one_search_then_the_next_then_the_loose_causas(db, monkeypatch):
    """S32.1/S33.3 end to end: each causa of search A (older) is opened once and its PDF read in the same
    pass; then search B the same way; a causa linked to no search is served afterwards by the S28 queue.
    The trace was the S32.2 two-phase one (modal, modal, PDF) and is now the S33.3 one (modal, PDF)."""
    from app.models.busqueda_publica import BusquedaPublicaDemanda
    from app.models.demanda_publica import CON_ABOGADO, CONFIRMADA, POR_CONFIRMAR, DemandaPublica
    from app.services import pjud_busqueda_fecha as svc
    from tests.services.test_pjud_busqueda_fecha import TRIB
    from tests.services.test_pjud_busqueda_pdf_pedido import Registro

    monkeypatch.setattr(settings, "PUBLICO_FECHA_MAX_DETALLES", 0, raising=False)
    monkeypatch.setattr(settings, "PUBLICO_PAUSA_DETALLE_S", 0)
    monkeypatch.setattr(settings, "PUBLICO_MAX_ACCIONES_HORA", 0)
    monkeypatch.setattr(svc, "extraer_texto_pdf", lambda data: "TEXTO")
    db.add(TribunalPublico(value="259", nombre=TRIB, actualizado_at=datetime.utcnow()))
    a = BusquedaPublica(desde=date(2026, 11, 24), hasta=date(2026, 11, 26), tribunales=["259"], estado="lista",
                        creada_at=datetime(2026, 11, 20, 10, 0))
    b = BusquedaPublica(desde=date(2026, 11, 24), hasta=date(2026, 11, 26), tribunales=["259"], estado="lista",
                        creada_at=datetime(2026, 11, 22, 10, 0))
    db.add_all([b, a])
    filas = {
        "C-1002-2026": (date(2026, 11, 25), a),
        "C-1003-2026": (date(2026, 11, 25), b),
        "C-1004-2026": (date(2026, 11, 24), None),
    }
    for rol, (fecha, busq) in filas.items():
        d = DemandaPublica(rol=rol, tribunal=TRIB, caratulado="x", fecha_ingreso=fecha, litigantes=[],
                           estado_confirmacion=POR_CONFIRMAR)
        db.add(d)
        db.flush()
        if busq is not None:
            db.add(BusquedaPublicaDemanda(busqueda_id=busq.id, demanda_id=d.id))
    db.commit()
    drv = Registro()

    class FakeScraper:
        def __init__(self, headless=True):
            pass

        async def open_public_page(self):
            return object()

        async def stop(self):
            pass

    with patch("app.scrapper.pjud.civil.CivilScraper", FakeScraper), \
         patch("app.scrapper.pjud.publico_fecha.PublicoFechaDriver", lambda page: drv):
        stats = await ss._run_publico_busqueda(db)
    pasos = [e for e in drv.eventos if not e.startswith("buscar:")]
    assert pasos == ["modal:C-1002-2026", "pdf:FAKE.JWT.DEMANDA-2",
                     "modal:C-1003-2026", "pdf:FAKE.JWT.DEMANDA-3",
                     "modal:C-1004-2026"]
    assert stats["busqueda_activa"]["busquedas"] == [a.id, b.id] and stats["busqueda_activa"]["pdfs"] == 2
    db.expire_all()
    estados = {d.rol: (d.estado_confirmacion, bool(d.pdf_storage_key)) for d in db.query(DemandaPublica)}
    assert estados == {"C-1002-2026": (CONFIRMADA, True), "C-1003-2026": (CONFIRMADA, True),
                       "C-1004-2026": (CON_ABOGADO, False)}


@pytest.mark.asyncio
async def test_with_the_pdf_switch_off_a_fully_confirmed_search_triggers_no_run(db):
    """S32.6: at 0 the automatic PDF step is skipped, so a search whose causas are all confirmed is done."""
    from app.models.demanda_publica import DemandaPublica
    from app.services import app_settings

    _catalogo(db)
    _de_busqueda(db, estado="confirmada_sin_abogado")
    d = db.query(DemandaPublica).one()
    d.partes_rut = [{"rol": "DDO.", "nombre": "N", "rut": "1-9"}]  # confirmed with its RUTs, no PDF
    db.commit()
    run, _ = await _hook(db)
    run.assert_awaited_once()  # switch on (default): its PDF is still work
    app_settings.set_int(db, app_settings.KEY_DEMANDAS_PDF_AUTOMATICO, 0)
    db.commit()
    run, eg = await _hook(db)
    run.assert_not_called()
    eg.assert_not_called()


# --- S34: a listing shares the run and the hour with the active search ------------------------------
LISTADO_S34 = [str(500 + i) for i in range(20)]
ACTIVA_S34 = ["600", "601", "602", "603"]
SIM_INICIO = datetime(2026, 12, 9, 12, 0)  # 09:00 Chile
B_RANGO = (date(2026, 12, 1), date(2026, 12, 5))


def _s34_escenario(db, reloj, *, listado=LISTADO_S34, activa=ACTIVA_S34):
    """L44: an older listed search A (the active one) whose C causas are still to open, and a newer
    pending search B still to list. Returns (A, B); either is None when its tribunals are empty."""
    from app.models.busqueda_publica import BusquedaPublicaDemanda
    from app.models.demanda_publica import POR_CONFIRMAR, DemandaPublica

    for v in [*listado, *activa]:
        db.add(TribunalPublico(value=v, nombre=f"Juzgado {v}", actualizado_at=reloj.t))
    a = b = None
    if activa:
        a = BusquedaPublica(desde=date(2026, 11, 10), hasta=date(2026, 11, 10), tribunales=list(activa),
                            estado="lista", creada_at=reloj.t - timedelta(days=1))
        db.add(a)
        db.flush()
        for v in activa:
            for i in range(10):
                d = DemandaPublica(rol=f"C-{v}{i:02d}-2026", tribunal=f"Juzgado {v}", caratulado="x",
                                   fecha_ingreso=date(2026, 11, 10), litigantes=[],
                                   estado_confirmacion=POR_CONFIRMAR)
                db.add(d)
                db.flush()
                db.add(BusquedaPublicaDemanda(busqueda_id=a.id, demanda_id=d.id))
    if listado:
        b = BusquedaPublica(desde=B_RANGO[0], hasta=B_RANGO[1], tribunales=list(listado),
                            estado="pendiente", creada_at=reloj.t)
        db.add(b)
    db.commit()
    return a, b


async def _s34_correr(db, reloj, *, horas=None, driver_cls=None, **fakes):
    """One hook run (``horas`` None) or the 5-minute job for ``horas``; returns (traza, abiertos)."""
    traza: list = []
    scraper, driver, abiertos = _sim_fakes(reloj, [], traza=traza, **fakes)
    with patch("app.scrapper.pjud.civil.CivilScraper", scraper), \
         patch("app.scrapper.pjud.publico_fecha.PublicoFechaDriver", (driver_cls or (lambda d: d))(driver)):
        if horas is None:
            await ss._procesar_busquedas_publicas(db)
        else:
            await _simular(db, reloj, horas)
    return traza, abiertos


def _listados(traza, tribunales=LISTADO_S34, hora=None):
    """Times of the listing's tribunal searches (optionally only those of one Chile hour): B's whole range,
    unlike the active search's own search of a causa's tribunal (its day only)."""
    return [t for h, t, que, arg in traza
            if que == "buscar" and arg[0] in tribunales and arg[1:] == B_RANGO and hora in (None, h)]


def _modales(traza, prefijo="C-60", hora=None):
    """Times of the modals opened for the active search A's causas (ROL C-60xxx)."""
    return [t for h, t, que, arg in traza if que == "modal" and arg.startswith(prefijo) and hora in (None, h)]


@pytest.mark.asyncio
async def test_s34_listing_and_active_search_both_progress_in_the_same_run(db, monkeypatch):
    """S34.1/S34.2 (L44): one station run lists B one tribunal at a time and works the active search A
    in each pause between tribunals, instead of listing B alone while A waits. The listing's pause
    between its own requests still holds."""
    _pace_cfg(monkeypatch)
    reloj = _Reloj(SIM_INICIO)
    _instalar_reloj(monkeypatch, reloj)
    _s34_escenario(db, reloj)
    traza, abiertos = await _s34_correr(db, reloj)
    assert abiertos["browsers"] == 1
    listado, modales = _listados(traza), _modales(traza)
    assert len(listado) >= 3 and modales
    entre = [t for t in modales if listado[0] < t < listado[-1]]
    assert len(entre) >= len(listado) - 1, (len(entre), len(listado))
    assert min((b - a).total_seconds() for a, b in zip(listado, listado[1:], strict=False)) >= 60


@pytest.mark.asyncio
async def test_s34_the_listing_cap_is_honored_and_the_active_search_keeps_working(db, monkeypatch):
    """S34.1: the listing uses at most PUBLICO_LISTADO_MAX_ACCIONES_HORA per hour; then it waits for the
    next hour while the active search goes on in the same hour, and it resumes in the next one."""
    _pace_cfg(monkeypatch)
    monkeypatch.setattr(settings, "PUBLICO_LISTADO_MAX_ACCIONES_HORA", 5)
    reloj = _Reloj(SIM_INICIO)
    _instalar_reloj(monkeypatch, reloj)
    _s34_escenario(db, reloj)
    traza, _ = await _s34_correr(db, reloj, horas=2)
    hora_1, hora_2 = "2026-12-09T09", "2026-12-09T10"
    listado_1 = _listados(traza, hora=hora_1)
    assert len(listado_1) == 5
    assert [t for t in _modales(traza, hora=hora_1) if t > listado_1[-1]]
    assert 0 < len(_listados(traza, hora=hora_2)) <= 5


@pytest.mark.asyncio
async def test_s34_while_a_listing_runs_the_hour_reaches_the_budget_and_never_passes_it(db, monkeypatch):
    """L44: with a listing running, the hour used 15-30 actions. S34.1/S34.3: the hour now reaches the
    total budget (90 here) and never passes it; the listing stays inside its own share (40)."""
    from collections import Counter

    _pace_cfg(monkeypatch)
    reloj = _Reloj(SIM_INICIO)
    _instalar_reloj(monkeypatch, reloj)
    listado = [str(500 + i) for i in range(60)]
    _s34_escenario(db, reloj, listado=listado, activa=[str(600 + i) for i in range(8)])
    traza, _ = await _s34_correr(db, reloj, horas=2)
    por_hora = Counter(h for h, *_ in traza)
    for hora in ("2026-12-09T09", "2026-12-09T10"):
        assert 0 < len(_listados(traza, listado, hora)) <= 40, hora
        assert 81 <= por_hora[hora] <= 91, por_hora  # a PDF after a paid modal may pass the cap by one


@pytest.mark.asyncio
async def test_s34_preserve_the_active_search_alone_works_as_before(db, monkeypatch):
    """No listing: causas follow each other with only the detail pause (20 s + modal 10 s + PDF 5 s, plus
    a 15 s search on a new tribunal), never a listing pause, and the hour reaches the budget."""
    from collections import Counter

    _pace_cfg(monkeypatch)
    reloj = _Reloj(SIM_INICIO)
    _instalar_reloj(monkeypatch, reloj)
    _s34_escenario(db, reloj, listado=[])
    traza, _ = await _s34_correr(db, reloj, horas=1)
    modales = _modales(traza)
    assert len(modales) == 40
    assert {(b - a).total_seconds() for a, b in zip(modales, modales[1:], strict=False)} == {35, 50}
    assert 81 <= Counter(h for h, *_ in traza)["2026-12-09T09"] <= 91


@pytest.mark.asyncio
async def test_s34_preserve_a_listing_alone_keeps_its_pause_between_tribunals(db, monkeypatch):
    """No active-search work: the listing runs as before, one search per tribunal, 60 s apart."""
    _pace_cfg(monkeypatch)
    reloj = _Reloj(SIM_INICIO)
    _instalar_reloj(monkeypatch, reloj)
    _, b = _s34_escenario(db, reloj, activa=[])
    traza, _ = await _s34_correr(db, reloj, filas_por_tribunal=0)
    listado = _listados(traza)
    assert len(listado) == 20 and [que for _, _, que, _ in traza] == ["buscar"] * 20
    assert {(b - a).total_seconds() for a, b in zip(listado, listado[1:], strict=False)} == {75}  # 60 s + search
    assert b is not None
    db.refresh(b)
    assert b.estado == "lista"


@pytest.mark.asyncio
async def test_s34_preserve_tracking_failing_lists_without_working_the_active_search(db, monkeypatch):
    """S34.3: the tracking-health gate still holds the active search (a run already started lists only);
    the hook starts no run at all."""
    from app.services import pjud_busqueda_fecha as svc

    _pace_cfg(monkeypatch)
    reloj = _Reloj(SIM_INICIO)
    _instalar_reloj(monkeypatch, reloj)
    _s34_escenario(db, reloj)
    monkeypatch.setattr(svc, "seguimiento_fallando", lambda _db: True)
    traza, abiertos = await _s34_correr(db, reloj)
    assert abiertos["browsers"] == 0
    scraper, driver, _ = _sim_fakes(reloj, [], traza=traza)
    with patch("app.scrapper.pjud.civil.CivilScraper", scraper), \
         patch("app.scrapper.pjud.publico_fecha.PublicoFechaDriver", driver):
        await ss._run_publico_busqueda(db)
    assert len(_listados(traza)) == 20 and _modales(traza) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("caso", ["ventana", "pausa_pjud"])
async def test_s34_preserve_window_and_pjud_pause_hold_the_listing_and_the_active_search(db, caso):
    """S34.3: with a listing and active-search work both pending, the 03:30-04:30 window and the PJUD
    pause still start no run."""
    _catalogo(db)
    _de_busqueda(db)
    _pendiente(db)
    run, _ = await _hook(db)
    run.assert_awaited_once()
    if caso == "ventana":
        run, eg = await _hook(db, now=NOW.replace(hour=4, minute=0))
    else:
        with patch.object(ss, "_pjud_en_pausa", return_value=True):
            run, eg = await _hook(db)
    run.assert_not_called()
    eg.assert_not_called()


@pytest.mark.asyncio
async def test_s34_preserve_a_pjud_block_met_in_a_listing_pause_ends_the_run(db, monkeypatch):
    """S34.3: a PJUD block met by the active search while the listing waits propagates like any other
    block: the hook hands it to the PJUD pause, and no further tribunal is listed in that run."""
    from app.scrapper.pjud.exceptions import PJUDBlockedError

    _pace_cfg(monkeypatch)
    reloj = _Reloj(SIM_INICIO)
    _instalar_reloj(monkeypatch, reloj)
    _s34_escenario(db, reloj)

    def bloqueado(driver):
        class Bloqueado(driver):
            async def abrir_detalle(self, fila):
                raise PJUDBlockedError(url="https://oficinajudicialvirtual.pjud.cl/")
        return Bloqueado

    atender = AsyncMock()
    with patch.object(ss, "_atender_rechazo_pjud", atender):
        traza, _ = await _s34_correr(db, reloj, driver_cls=bloqueado)
    atender.assert_awaited_once()
    assert atender.await_args is not None
    assert isinstance(atender.await_args.args[1], PJUDBlockedError)
    assert len(_listados(traza)) == 1
