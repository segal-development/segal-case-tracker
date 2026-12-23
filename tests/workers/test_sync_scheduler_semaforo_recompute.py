"""S5: the daily semaforo recompute is its own nightly job (04:00 Chile), outside the PJUD cycle."""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock

import pytest

from app.config import settings
from app.workers import sync_scheduler as ss


def _jobs(monkeypatch):
    fake = MagicMock(running=False)
    monkeypatch.setattr(ss, "_scheduler", fake)
    ss.start_scheduler()
    return fake, {c.kwargs["id"]: c for c in fake.add_job.call_args_list}


@pytest.mark.parametrize("scraping", [True, False])
def test_job_is_registered_nightly_at_04_chile(monkeypatch, scraping) -> None:
    monkeypatch.setattr(settings, "PJUD_SCRAPING_ENABLED", scraping)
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


def test_job_is_not_registered_when_disabled(monkeypatch) -> None:
    monkeypatch.setattr(settings, "SEMAFORO_RECOMPUTE_DIARIO_ENABLED", False)
    _fake, jobs = _jobs(monkeypatch)
    assert "semaforo_recompute_diario" not in jobs and "sync_all_lawyers" in jobs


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
