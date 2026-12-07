"""S1 (global PJUD pause) and S2 (search waits while tracking is unhealthy) in the scheduler."""

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from app.config import settings
from app.models.busqueda_publica import BusquedaPublica
from app.models.goal import Goal
from app.models.lawyer import Lawyer
from app.models.sync_history import SyncHistory
from app.scrapper.pjud.exceptions import PJUDBlockedError
from app.services import pjud_bloqueo
from app.workers import sync_scheduler as ss

NOW = datetime(2026, 11, 25, 9, 0, tzinfo=ZoneInfo("America/Santiago"))


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(ss, "_publico_busy", False, raising=False)
    monkeypatch.setattr(ss, "_catalogo_fallo_at", None, raising=False)
    monkeypatch.setattr(settings, "PUBLICO_FECHA_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "PJUD_SCRAPING_ENABLED", True)
    pjud_bloqueo.consumir_rechazo()


@pytest.fixture
def alerts(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(pjud_bloqueo, "send_telegram", lambda text: sent.append(text) or True)
    return sent


def _pendiente(db):
    b = BusquedaPublica(desde=date(2026, 11, 1), hasta=date(2026, 11, 2), tribunales=["1"], estado="pendiente")
    db.add(b)
    db.commit()
    return b


def _hasta(db):
    row = db.query(Goal).filter_by(key="pjud_bloqueo_hasta").first()
    return None if row is None else row.value


def _pausar(db, *, desde_ahora_s):
    import time

    db.add(Goal(key="pjud_bloqueo_hasta", value=int(time.time() + desde_ahora_s)))
    db.commit()


def _historial(db, estados, horas_atras=0.5):
    lawyer = Lawyer(rut="1-9", name="L", email="l@x.cl")
    db.add(lawyer)
    db.flush()
    base = datetime.utcnow() - timedelta(hours=horas_atras)
    for i, estado in enumerate(estados):  # oldest first
        db.add(SyncHistory(lawyer_id=lawyer.id, competencia="civil", status=estado,
                           started_at=base + timedelta(minutes=i)))
    db.commit()


async def _hook(db, run):
    with patch.object(ss, "_chile_now", return_value=NOW), \
         patch.object(ss, "egress_allowed", return_value=(True, "9.9.9.9", "allowed")) as eg, \
         patch.object(ss, "_run_publico_busqueda", run):
        await ss._procesar_busquedas_publicas(db)
    return eg


# ---- S1: search ---------------------------------------------------------------------------
async def test_rejection_during_the_search_sets_the_pause_and_alerts_once(db, alerts):
    b = _pendiente(db)
    run = AsyncMock(side_effect=PJUDBlockedError(url="https://x"))
    await _hook(db, run)
    assert (_hasta(db) or 0) > 0
    assert len(alerts) == 1 and alerts[0].startswith("El PJUD rechazó la conexión de la estación")
    db.refresh(b)
    assert b.estado == "pendiente" and b.ultimo_error is None
    assert ss._publico_busy is False


async def test_active_pause_skips_the_search_without_any_lookup(db, alerts, caplog):
    _pendiente(db)
    _pausar(db, desde_ahora_s=3600)
    run = AsyncMock()
    with caplog.at_level("INFO", logger="sync_scheduler"):
        eg = await _hook(db, run)
    run.assert_not_called()
    eg.assert_not_called()
    assert alerts == []
    assert "pausa" in caplog.text.lower()


async def test_search_resumes_once_the_pause_ended(db, alerts):
    _pendiente(db)
    _pausar(db, desde_ahora_s=-1)
    run = AsyncMock(return_value={})
    await _hook(db, run)
    run.assert_called_once()


async def test_rejection_after_resuming_restarts_the_pause(db, alerts):
    _pendiente(db)
    _pausar(db, desde_ahora_s=-1)
    before = _hasta(db)
    await _hook(db, AsyncMock(side_effect=PJUDBlockedError(url="u")))
    assert (_hasta(db) or 0) > (before or 0) and len(alerts) == 1


# ---- S1: other jobs --------------------------------------------------------------------------
async def test_incorporation_skips_while_paused(db):
    _pausar(db, desde_ahora_s=3600)
    opener = AsyncMock()
    with patch.object(ss, "_chile_now", return_value=NOW), \
         patch.object(ss, "egress_allowed", return_value=(True, "1.1.1.1", "allowed")) as eg, \
         patch.object(ss, "_open_firm_consulta", opener), \
         patch("app.services.app_settings.get_ritmo", return_value={"por_dia": 5, "por_hora": 5}):
        await ss._maybe_run_sysgal_incorporacion(db)
    opener.assert_not_called()
    eg.assert_not_called()


async def test_incorporation_rejection_sets_the_pause(db, alerts):
    firm = MagicMock()
    firm.fetch = AsyncMock()
    firm.aclose = AsyncMock()
    run = AsyncMock(side_effect=PJUDBlockedError(url="u"))
    with patch.object(ss, "_chile_now", return_value=NOW), \
         patch.object(ss, "egress_allowed", return_value=(True, "1.1.1.1", "allowed")), \
         patch.object(ss, "_open_firm_consulta", return_value=firm), \
         patch("app.services.sysgal_incorporacion_pjud.run_incorporacion", run), \
         patch("app.services.app_settings.get_ritmo", return_value={"por_dia": 5, "por_hora": 5}):
        await ss._maybe_run_sysgal_incorporacion(db)
    assert _hasta(db) and len(alerts) == 1
    firm.aclose.assert_awaited()


async def test_lawyer_sync_failure_from_a_rejection_sets_the_pause(db, alerts):
    pjud_bloqueo.marcar_rechazo()  # what the scraper leaves behind even if the batch swallows it
    await ss._atender_rechazo_pjud(db)
    assert _hasta(db) and len(alerts) == 1
    await ss._atender_rechazo_pjud(db)  # nothing pending any more
    assert len(alerts) == 1


async def test_lawyer_units_are_skipped_while_paused(db):
    _pausar(db, desde_ahora_s=3600)
    sync = AsyncMock()
    sync_cls = MagicMock()
    sync_cls.return_value.needs_sync.return_value = True
    with patch.object(ss, "SessionLocal", side_effect=lambda: db), \
         patch.object(ss, "_active_lawyer_ids_by_staleness", return_value=[1, 2]), \
         patch.object(ss, "SyncService", sync_cls), \
         patch.object(ss, "sync_lawyer_cases", sync), \
         patch.object(ss, "_wait_for_allowed_egress", AsyncMock()), \
         patch.object(ss, "_maybe_run_sysgal_incorporacion", AsyncMock()), \
         patch.object(ss, "_maybe_reiniciar_estacion", AsyncMock()), \
         patch.object(ss, "COMPETENCIAS", ["civil"]), \
         patch.object(ss, "_flush_unit_metrics"), \
         patch.object(ss, "_flush_cycle_end_metrics"), \
         patch("app.services.credential_audit.scan_credential_changes", return_value=0), \
         patch("app.services.sysgal_sync.sync_sysgal_estados", MagicMock(return_value={})), \
         patch("app.services.scraping_health.revisar_y_avisar", return_value=MagicMock(requiere_aviso=False)), \
         patch.object(ss, "_maybe_take_cartera_snapshot"), \
         patch.object(ss, "_run_semaforo_alerts_safely"), \
         patch.object(ss, "_maybe_sync_sysgal_causas"), \
         patch.object(ss, "_maybe_take_avance_snapshot"), \
         patch.object(ss, "_maybe_sync_sysgal_cuotas"), \
         patch.object(db, "close"), \
         patch.object(ss.asyncio, "sleep", AsyncMock()):
        await ss._run_sync_cycle(ss.CycleTimer() if hasattr(ss, "CycleTimer") else MagicMock())
    sync.assert_not_called()


# ---- S2 -------------------------------------------------------------------------------------
async def test_search_skips_when_the_last_three_syncs_failed(db, caplog):
    b = _pendiente(db)
    _historial(db, ["completed", "failed", "failed", "failed"])
    run = AsyncMock()
    with caplog.at_level("INFO", logger="sync_scheduler"):
        eg = await _hook(db, run)
    run.assert_not_called()
    eg.assert_not_called()
    assert "skip" in caplog.text.lower()
    db.refresh(b)
    assert b.estado == "pendiente" and b.ultimo_error is None and b.pausa_hasta is None
    assert _hasta(db) is None


async def test_search_runs_again_once_a_sync_completed(db):
    _pendiente(db)
    _historial(db, ["failed", "failed", "failed", "completed"])
    run = AsyncMock(return_value={})
    await _hook(db, run)
    run.assert_called_once()


async def test_old_failures_do_not_block_the_search_forever(db):
    # Verifier B1: if syncs stop running, stale failures must not stall the search.
    _pendiente(db)
    _historial(db, ["failed", "failed", "failed"], horas_atras=7)
    run = AsyncMock(return_value={})
    await _hook(db, run)
    run.assert_called_once()


async def test_fewer_than_three_failures_do_not_block_the_search(db):
    _pendiente(db)
    _historial(db, ["failed", "failed"])
    run = AsyncMock(return_value={})
    await _hook(db, run)
    run.assert_called_once()
