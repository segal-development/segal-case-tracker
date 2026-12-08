"""Scheduler hook: the remote restart runs only in the scraping station, in its own job.

odd/tasks/estacion-resiliencia.md S7: the check is an independent 1-minute job, so a hung
sync cycle can no longer block it, and an applied request exits the worker process.
"""

import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import settings
from app.services import estacion_reinicio as er
from app.workers import sync_scheduler as ss


@pytest.fixture
def exits(monkeypatch):
    """Record process exits instead of killing the test run."""
    codes: list[int] = []
    monkeypatch.setattr(ss.os, "_exit", lambda code: codes.append(code))
    return codes


@pytest.mark.asyncio
async def test_station_applies_pending_request(exits):
    apply = AsyncMock(return_value="reiniciado")
    db = MagicMock()
    with patch.object(ss.settings, "PJUD_SCRAPING_ENABLED", True), \
         patch("app.services.estacion_reinicio.aplicar_si_pendiente", apply):
        await ss._maybe_reiniciar_estacion(db)
    apply.assert_awaited_once()
    assert apply.await_args.args[0] is db
    assert apply.await_args.args[1] == ss._PROCESS_STARTED_AT


@pytest.mark.asyncio
async def test_vm_process_does_not_act(exits):
    apply = AsyncMock()
    with patch.object(ss.settings, "PJUD_SCRAPING_ENABLED", False), \
         patch("app.services.estacion_reinicio.aplicar_si_pendiente", apply):
        await ss._maybe_reiniciar_estacion(MagicMock())
    apply.assert_not_called()
    assert exits == []


@pytest.mark.asyncio
async def test_failure_is_isolated(exits):
    with patch.object(ss.settings, "PJUD_SCRAPING_ENABLED", True), \
         patch("app.services.estacion_reinicio.aplicar_si_pendiente", AsyncMock(side_effect=RuntimeError("x"))):
        await ss._maybe_reiniciar_estacion(MagicMock())  # must not raise
    assert exits == []


# --- S7: exit the process after an applied request ---------------------------------------------
@pytest.mark.asyncio
async def test_applied_request_exits_the_process_with_a_non_zero_code(exits):
    with patch.object(ss.settings, "PJUD_SCRAPING_ENABLED", True), \
         patch("app.services.estacion_reinicio.aplicar_si_pendiente", AsyncMock(return_value="reiniciado")):
        await ss._maybe_reiniciar_estacion(MagicMock())
    assert exits == [ss.ESTACION_REINICIO_EXIT_CODE]
    assert ss.ESTACION_REINICIO_EXIT_CODE != 0


@pytest.mark.asyncio
@pytest.mark.parametrize("resultado", ["sin_pendiente", "ignorado", "error"])
async def test_no_exit_unless_the_request_was_applied(exits, resultado):
    with patch.object(ss.settings, "PJUD_SCRAPING_ENABLED", True), \
         patch("app.services.estacion_reinicio.aplicar_si_pendiente", AsyncMock(return_value=resultado)):
        await ss._maybe_reiniciar_estacion(MagicMock())
    assert exits == []


@pytest.mark.asyncio
async def test_done_time_is_recorded_before_the_exit(db, monkeypatch):
    """Real request in the DB: when the process exits, hecho_at is already committed."""
    monkeypatch.setattr(settings, "PJUD_SCRAPING_ENABLED", True)
    now = ss._PROCESS_STARTED_AT + timedelta(minutes=5)
    monkeypatch.setattr(ss, "_wall_now", lambda: now)
    er.solicitar(db, now)
    db.commit()
    seen: list[dict] = []

    def fake_exit(code):
        db.expire_all()
        seen.append({"code": code, **er.estado(db)})

    monkeypatch.setattr(ss.os, "_exit", fake_exit)
    with patch("app.services.estacion_reinicio._reiniciar_suave", AsyncMock(return_value={})):
        await ss._maybe_reiniciar_estacion(db)
    assert len(seen) == 1
    assert seen[0]["code"] == ss.ESTACION_REINICIO_EXIT_CODE
    assert seen[0]["pendiente"] is False and seen[0]["hecho_at"] is not None


# --- S7: its own 1-minute job, independent of the sync cycle -----------------------------------
def _jobs(monkeypatch):
    fake = MagicMock(running=False)
    monkeypatch.setattr(ss, "_scheduler", fake)
    ss.start_scheduler()
    return fake, {c.kwargs["id"]: c for c in fake.add_job.call_args_list}


def test_restart_job_is_registered_every_minute_in_the_station(monkeypatch):
    monkeypatch.setattr(settings, "PJUD_SCRAPING_ENABLED", True)
    fake, jobs = _jobs(monkeypatch)
    call = jobs["estacion_reinicio"]
    assert call.args[0] is ss._estacion_reinicio_job
    assert call.kwargs["trigger"].interval == timedelta(minutes=1)
    assert call.kwargs["max_instances"] == 1 and call.kwargs["coalesce"] is True
    assert call.kwargs["replace_existing"] is True
    # The main sync job stays the last add_job call.
    assert fake.add_job.call_args.kwargs["id"] == "sync_all_lawyers"


def test_restart_job_is_not_registered_when_scraping_is_disabled(monkeypatch):
    monkeypatch.setattr(settings, "PJUD_SCRAPING_ENABLED", False)
    _fake, jobs = _jobs(monkeypatch)
    assert "estacion_reinicio" not in jobs and "sync_all_lawyers" in jobs


@pytest.mark.asyncio
async def test_restart_job_uses_its_own_short_lived_session(monkeypatch):
    db = MagicMock()
    hook = AsyncMock()
    monkeypatch.setattr(ss, "SessionLocal", MagicMock(return_value=db))
    monkeypatch.setattr(ss, "_maybe_reiniciar_estacion", hook)
    await ss._estacion_reinicio_job()
    hook.assert_awaited_once_with(db)
    db.close.assert_called_once()


@pytest.mark.asyncio
async def test_restart_job_runs_and_exits_while_the_sync_cycle_hangs(exits, monkeypatch):
    """L7: the cycle hung for 12 h and the restart request was never taken."""
    monkeypatch.setattr(settings, "PJUD_SCRAPING_ENABLED", True)
    hung = asyncio.Event()

    async def hanging_cycle(_timer):
        hung.set()
        await asyncio.Event().wait()

    apply = AsyncMock(return_value="reiniciado")
    monkeypatch.setattr(ss, "_run_sync_cycle", hanging_cycle)
    monkeypatch.setattr(ss, "SessionLocal", MagicMock(return_value=MagicMock()))
    monkeypatch.setattr("app.services.estacion_reinicio.aplicar_si_pendiente", apply)
    cycle = asyncio.create_task(ss.sync_all_lawyers())
    try:
        await asyncio.wait_for(hung.wait(), timeout=5)
        await asyncio.wait_for(ss._estacion_reinicio_job(), timeout=5)
        assert not cycle.done()
    finally:
        cycle.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cycle
    apply.assert_awaited_once()
    assert exits == [ss.ESTACION_REINICIO_EXIT_CODE]


@pytest.mark.asyncio
async def test_the_sync_cycle_no_longer_runs_the_restart_check():
    calls = []

    async def fake_hook(db):
        calls.append("hook")

    fake_sync = AsyncMock(return_value={"success": True})
    fake_service = MagicMock()
    fake_service.needs_sync.return_value = True
    timer = MagicMock()
    timer.started_at = 0
    timer.totals = {}
    with patch.object(ss, "_maybe_reiniciar_estacion", fake_hook), \
         patch.object(ss, "_active_lawyer_ids_by_staleness", return_value=[1, 2]), \
         patch.object(ss, "SessionLocal", return_value=MagicMock()), \
         patch.object(ss, "SyncService", return_value=fake_service), \
         patch.object(ss, "sync_lawyer_cases", fake_sync), \
         patch.object(ss, "_wait_for_allowed_egress", AsyncMock()), \
         patch.object(ss, "_maybe_run_sysgal_incorporacion", AsyncMock()), \
         patch.object(ss, "_maybe_sync_sysgal_causas"), patch.object(ss, "_maybe_take_avance_snapshot"), \
         patch.object(ss, "_maybe_sync_sysgal_cuotas"), patch.object(ss, "_maybe_take_cartera_snapshot"), \
         patch.object(ss, "_run_semaforo_alerts_safely"), \
         patch.object(ss.asyncio, "sleep", AsyncMock()), \
         patch.object(ss.settings, "PJUD_SCRAPING_ENABLED", True):
        try:
            await ss._run_sync_cycle(timer)
        except Exception:
            pass
    # S7: only the independent job consumes the request; a cycle that marked it done
    # without exiting would leave the job nothing to act on.
    assert calls == []
