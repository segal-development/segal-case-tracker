"""S5: the daily semaforo recompute is its own nightly job (04:00 Chile), outside the PJUD cycle."""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock

from app.config import settings
from app.workers import sync_scheduler as ss


def _jobs(monkeypatch):
    fake = MagicMock(running=False)
    monkeypatch.setattr(ss, "_scheduler", fake)
    ss.start_scheduler()
    return fake, {c.kwargs["id"]: c for c in fake.add_job.call_args_list}


def test_off_by_default() -> None:
    from app.config import Settings

    assert Settings.model_fields["SEMAFORO_RECOMPUTE_DIARIO_ENABLED"].default is False


def test_job_is_registered_nightly_at_04_chile_on_the_vm_worker(monkeypatch) -> None:
    monkeypatch.setattr(settings, "SEMAFORO_RECOMPUTE_DIARIO_ENABLED", True)
    monkeypatch.setattr(settings, "PJUD_SCRAPING_ENABLED", False)
    fake, jobs = _jobs(monkeypatch)
    call = jobs["semaforo_recompute_diario"]
    assert call.args[0] is ss._semaforo_recompute_job
    trigger = call.kwargs["trigger"]
    assert str(trigger.timezone) == "America/Santiago"
    fields = {f.name: str(f) for f in trigger.fields}
    assert (fields["hour"], fields["minute"]) == ("4", "0")
    assert call.kwargs["max_instances"] == 1 and call.kwargs["coalesce"] is True
    assert call.kwargs["replace_existing"] is True
    # The main sync job stays the last add_job call.
    assert fake.add_job.call_args.kwargs["id"] == "sync_all_lawyers"


def test_pending_alerts_job_runs_during_the_day_only(monkeypatch) -> None:
    monkeypatch.setattr(settings, "SEMAFORO_RECOMPUTE_DIARIO_ENABLED", True)
    monkeypatch.setattr(settings, "PJUD_SCRAPING_ENABLED", False)
    _fake, jobs = _jobs(monkeypatch)
    call = jobs["semaforo_rojo_pendientes"]
    assert call.args[0] is ss._semaforo_pendientes_job
    trigger = call.kwargs["trigger"]
    assert str(trigger.timezone) == "America/Santiago"
    fields = {f.name: str(f) for f in trigger.fields}
    assert fields["hour"] == "7-22"
    assert call.kwargs["max_instances"] == 1 and call.kwargs["coalesce"] is True


def test_job_is_not_registered_when_disabled(monkeypatch) -> None:
    monkeypatch.setattr(settings, "SEMAFORO_RECOMPUTE_DIARIO_ENABLED", False)
    monkeypatch.setattr(settings, "PJUD_SCRAPING_ENABLED", False)
    _fake, jobs = _jobs(monkeypatch)
    assert "semaforo_recompute_diario" not in jobs and "sync_all_lawyers" in jobs
    assert "semaforo_rojo_pendientes" not in jobs


def test_the_station_registers_nothing_even_if_enabled(monkeypatch) -> None:
    # The station runs ``python -m app.workers.sync_scheduler`` far from Cloud SQL
    # (PJUD_SCRAPING_ENABLED=true): ~15 statements per case would hold locks for hours.
    monkeypatch.setattr(settings, "SEMAFORO_RECOMPUTE_DIARIO_ENABLED", True)
    monkeypatch.setattr(settings, "PJUD_SCRAPING_ENABLED", True)
    _fake, jobs = _jobs(monkeypatch)
    assert "semaforo_recompute_diario" not in jobs
    assert "semaforo_rojo_pendientes" not in jobs


def test_only_the_vm_worker_enables_it_in_compose() -> None:
    from pathlib import Path

    import yaml

    compose = yaml.safe_load(Path("docker-compose.qa.yml").read_text())
    for name, service in compose["services"].items():
        env = service.get("environment") or []
        enabled = "SEMAFORO_RECOMPUTE_DIARIO_ENABLED=true" in env
        assert enabled == (name == "worker"), name


async def test_pending_job_emits_with_the_chile_now(monkeypatch) -> None:
    db = MagicMock()
    monkeypatch.setattr(ss, "SessionLocal", lambda: db)
    now = MagicMock()
    monkeypatch.setattr(ss, "_chile_now", lambda: now)
    seen = []
    monkeypatch.setattr(
        "app.services.semaforo_recompute.emit_pending_alerts",
        lambda session, *, now: seen.append((session, now)) or 0,
    )
    await ss._semaforo_pendientes_job()
    assert seen == [(db, now)]
    db.close.assert_called_once()


async def test_job_runs_the_sweep_for_the_chile_day_with_its_own_session(monkeypatch) -> None:
    db = MagicMock()
    monkeypatch.setattr(ss, "SessionLocal", lambda: db)
    monkeypatch.setattr(ss, "_chile_now", lambda: MagicMock(date=lambda: date(2026, 12, 24)))
    seen = []
    monkeypatch.setattr(
        "app.services.semaforo_recompute.run_daily_recompute",
        lambda session, *, today: seen.append((session, today)) or {"total": 0, "changed": 0},
    )
    await ss._semaforo_recompute_job()
    assert seen == [(db, date(2026, 12, 24))]
    db.close.assert_called_once()


async def test_job_failure_is_logged_never_raised(monkeypatch, caplog) -> None:
    db = MagicMock()
    monkeypatch.setattr(ss, "SessionLocal", lambda: db)

    def _boom(session, *, today):
        raise RuntimeError("db down")

    monkeypatch.setattr("app.services.semaforo_recompute.run_daily_recompute", _boom)
    await ss._semaforo_recompute_job()
    db.rollback.assert_called_once()
    db.close.assert_called_once()
    assert "Semaforo recompute diario failed" in caplog.text
