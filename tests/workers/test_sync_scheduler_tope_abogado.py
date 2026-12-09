"""S6 (odd/tasks/estacion-resiliencia.md): one lawyer can never hang tracking."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from app.config import Settings, settings
from app.models.lawyer import Lawyer
from app.models.sync_history import SyncHistory
from app.services import telegram_notifier
from app.workers import sync_scheduler as ss

#: Guard so a missing time limit fails the test instead of hanging the suite.
_TEST_GUARD_SECONDS = 10


class _Scraper:
    """Fake PJUD scraper: the listing either hangs forever or returns nothing."""

    def __init__(self, hang: bool):
        self.hang = hang
        self.closed = 0

    async def get_my_cases(self, **_kwargs):
        if self.hang:
            await asyncio.Event().wait()  # never set: a PJUD page that never answers
        return []

    async def close(self):
        self.closed += 1


def _lawyers(db, n):
    ids = []
    for i in range(n):
        lawyer = Lawyer(rut=f"{i + 1}-9", name=f"L{i}", email=f"l{i}@x.cl")
        db.add(lawyer)
        db.flush()
        ids.append(lawyer.id)
    db.commit()
    return ids


async def _run_cycle(db, lawyer_ids, hanging_ids, monkeypatch):
    """Run one real cycle: hanging lawyers go through the real ``sync_lawyer_cases``."""
    monkeypatch.setattr(settings, "PJUD_SCRAPING_ENABLED", True)
    monkeypatch.setattr(settings, "SYNC_LAWYER_MAX_MINUTES", 0.002, raising=False)  # 0.12 s
    scrapers: dict[int, _Scraper] = {}
    synced: list[int] = []
    real_sync = ss.sync_lawyer_cases

    async def sync(lawyer_id, competencia, work_db):
        if lawyer_id in hanging_ids:
            return await real_sync(lawyer_id, competencia, work_db)
        synced.append(lawyer_id)
        return {"success": True, "cases_total": 0, "cases_new": 0}

    current: dict = {}

    async def session_for(lawyer_id):
        current["id"] = lawyer_id
        return MagicMock()

    def get_scraper(_competencia):
        scraper = _Scraper(hang=True)
        scrapers[current["id"]] = scraper
        return scraper

    store = MagicMock()
    store.get_session_by_lawyer = AsyncMock(side_effect=session_for)
    alerts: list[str] = []
    monkeypatch.setattr(telegram_notifier, "send_telegram", lambda text: alerts.append(text) or True)
    sync_cls = MagicMock()
    sync_cls.return_value.needs_sync.return_value = True
    for name, value in {
        "SessionLocal": MagicMock(side_effect=lambda: db),
        "_active_lawyer_ids_by_staleness": MagicMock(return_value=lawyer_ids),
        "SyncService": sync_cls,
        "sync_lawyer_cases": sync,
        "get_session_store": MagicMock(return_value=store),
        "_wait_for_allowed_egress": AsyncMock(),
        "_maybe_run_sysgal_incorporacion": AsyncMock(),
        "_maybe_reiniciar_estacion": AsyncMock(),
        "COMPETENCIAS": ["civil"],
        "_flush_unit_metrics": MagicMock(),
        "_flush_cycle_end_metrics": MagicMock(),
        "_maybe_take_cartera_snapshot": MagicMock(),
        "_run_semaforo_alerts_safely": MagicMock(),
        "_maybe_sync_sysgal_causas": MagicMock(),
        "_maybe_take_avance_snapshot": MagicMock(),
        "_maybe_sync_sysgal_cuotas": MagicMock(),
    }.items():
        monkeypatch.setattr(ss, name, value)
    monkeypatch.setattr("app.api.v1.pjud.get_scraper", get_scraper)
    monkeypatch.setattr("app.services.credential_audit.scan_credential_changes", MagicMock(return_value=0))
    monkeypatch.setattr("app.services.sysgal_sync.sync_sysgal_estados", MagicMock(return_value={}))
    monkeypatch.setattr(
        "app.services.scraping_health.revisar_y_avisar", MagicMock(return_value=MagicMock(requiere_aviso=False))
    )
    real_sleep = asyncio.sleep

    async def no_pause(seconds, *args, **kwargs):
        # The cycle's 2 s pause between units is skipped; zero-delay yields keep working.
        await real_sleep(0)

    timer = ss.CycleTimer()
    with patch.object(db, "close"), patch.object(ss.asyncio, "sleep", no_pause):
        await asyncio.wait_for(ss._run_sync_cycle(timer), timeout=_TEST_GUARD_SECONDS)
    assert timer.results is not None
    return timer.results, scrapers, synced, alerts


def test_default_limit_is_45_minutes():
    assert Settings.model_fields["SYNC_LAWYER_MAX_MINUTES"].default == 180


async def test_a_hanging_lawyer_is_cut_and_the_next_one_still_syncs(db, monkeypatch):
    a, b = _lawyers(db, 2)
    results, scrapers, synced, alerts = await _run_cycle(db, [a, b], {a}, monkeypatch)

    assert synced == [b]
    assert results["synced"] == 1 and results["failed"] == 1
    # The unit's browser was closed by the cancelled sync.
    assert scrapers[a].closed == 1
    rows = db.query(SyncHistory).filter(SyncHistory.lawyer_id == a).all()
    assert [r.status for r in rows] == ["failed"]
    assert "tiempo máximo excedido" in rows[0].error_message
    assert rows[0].completed_at is not None
    assert len(alerts) == 1
    assert str(a) in alerts[0]


async def test_at_most_one_alert_per_cycle(db, monkeypatch):
    a, b, c = _lawyers(db, 3)
    results, scrapers, synced, alerts = await _run_cycle(db, [a, b, c], {a, c}, monkeypatch)

    assert synced == [b]
    assert results["failed"] == 2
    assert scrapers[a].closed == 1 and scrapers[c].closed == 1
    for lawyer_id in (a, c):
        row = db.query(SyncHistory).filter(SyncHistory.lawyer_id == lawyer_id).one()
        assert row.status == "failed" and "tiempo máximo excedido" in row.error_message
    assert len(alerts) == 1


async def test_a_unit_within_the_limit_is_not_touched(db, monkeypatch):
    """PRESERVE: a sync that finishes in time returns its own result, no alert, no extra row."""
    monkeypatch.setattr(settings, "SYNC_LAWYER_MAX_MINUTES", 1, raising=False)
    alerts: list[str] = []
    monkeypatch.setattr(telegram_notifier, "send_telegram", lambda text: alerts.append(text) or True)
    expected = {"success": True, "cases_total": 3, "cases_new": 1}
    with patch.object(ss, "sync_lawyer_cases", AsyncMock(return_value=expected)):
        out = await ss._sync_lawyer_cases_with_limit(1, "civil", db)
    assert out == expected
    assert db.query(SyncHistory).count() == 0
    assert alerts == []


async def test_scraper_close_that_hangs_does_not_hang_the_cycle(db, monkeypatch):
    """The cancelled unit's close is bounded too: a browser that never closes cannot re-hang it."""
    monkeypatch.setattr(settings, "SYNC_LAWYER_MAX_MINUTES", 0.002, raising=False)
    monkeypatch.setattr(ss, "_SCRAPER_CLOSE_TIMEOUT_SECONDS", 0.1, raising=False)
    (a,) = _lawyers(db, 1)

    class _StuckClose(_Scraper):
        async def close(self):
            self.closed += 1
            await asyncio.Event().wait()

    scraper = _StuckClose(hang=True)
    store = MagicMock()
    store.get_session_by_lawyer = AsyncMock(return_value=MagicMock())
    with patch.object(ss, "get_session_store", return_value=store), \
         patch("app.api.v1.pjud.get_scraper", lambda _c: scraper):
        out = await asyncio.wait_for(
            ss._sync_lawyer_cases_with_limit(a, "civil", db), timeout=_TEST_GUARD_SECONDS
        )
    assert out["success"] is False and "tiempo máximo excedido" in out["error"]
    assert scraper.closed == 1
