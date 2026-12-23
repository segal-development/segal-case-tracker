"""
Sync Scheduler - Background worker for automatic PJUD synchronization.

Uses APScheduler to run sync jobs every N hours for all active lawyers.

Usage:
    # Run as standalone process
    python -m app.workers.sync_scheduler

    # Or import and start in FastAPI lifespan
    from app.workers.sync_scheduler import start_scheduler, stop_scheduler
"""

import asyncio
import logging
import os
import sys
import time as _time
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo
from typing import Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy.orm import Session
from sqlalchemy import and_, func

from app.core.database import SessionLocal
from app.core.security import decrypt_pjud_password
from app.models.lawyer import Lawyer
from app.models.sync_history import SyncHistory
from app.scrapper.pjud.exceptions import (
    CredentialExpiredError,
    InvalidCredentialsError,
    LoginPageError,
    PartialListingError,
    PJUDBlockedError,
    SessionNotAuthenticatedError,
    ShapeChallengeError,
)
from app.services.sync_service import (
    DETAIL_ROTATION_REASON_MARKER,
    SyncService,
    convert_api_cases_to_scraped,
    detect_and_sync_movements,
    _select_cases_for_detail_rotation,
)
from app.services.cycle_timing import _now as cycle_timing_now
from app.services.cycle_timing import (
    CycleTimer,
    current_timer,
    format_breakdown,
    format_duration as format_gap_seconds,
    format_gap,
    timed,
    use_timer,
)
from app.services.egress_guard import EGRESS_REASON_PREFIX, egress_allowed
from app.services.estado_diario_probe import run_estado_diario_probe
from app.services.session_store import get_session_store, SessionStore
from app.services.pjud_session import PJUDSession
from app.services.supervisor_alert_service import send_supervisor_credential_alert
from app.config import settings

# Configure logging
logger = logging.getLogger("sync_scheduler")

# Scheduler instance
_scheduler: Optional[AsyncIOScheduler] = None

# When THIS process started: a remote soft-reset request older than this is already
# satisfied by the fresh process (see app/services/estacion_reinicio.py).
_PROCESS_STARTED_AT: datetime = datetime.fromtimestamp(_time.time()).astimezone()

# (started_at, ended_at) of the previous cycle run by THIS process, so the next
# cycle can log the gap. None until the first cycle ends (it is per process: a
# worker restart starts over, and the start line says so).
_previous_cycle: Optional[tuple[datetime, datetime]] = None

_SYNC_JOB_ID = "sync_all_lawyers"

#: Key ``sync_lawyer_cases`` sets on its failure dict when PJUD rejected the
#: session it had JUST re-authenticated (the source IP is likely flagged).
AUTH_REJECTED_KEY = "auth_rejected_after_reauth"

# When the session-rejection breaker last tripped, the moment the cooldown ends.
# In memory on purpose: a process restart clears it.
_auth_block_until: Optional[datetime] = None

#: Upper bound on how long the breaker waits for its operator notification
#: (Telegram has a 10 s HTTP timeout; the DB write is fast). The notification
#: must never hold up the cycle stop.
_NOTIFY_TIMEOUT_SECONDS = 15.0


def _notify_ip_block(rejections: int, cooldown_minutes: int) -> None:
    """Tell the operator the breaker tripped (Telegram + persisted event).

    Runs in a worker thread with its own short-lived session. SAFE-FAIL: an
    alert that breaks the worker is worse than no alert.
    """
    try:
        from app.services.scraping_health import avisar_bloqueo_ip

        notify_db = SessionLocal()
        try:
            avisar_bloqueo_ip(
                notify_db, rechazos=rejections, minutos=cooldown_minutes
            )
        finally:
            notify_db.close()
    except Exception:
        logger.exception("IP-block notification failed (non-fatal)")


async def _notify_ip_block_best_effort(rejections: int, cooldown_minutes: int) -> None:
    """Run ``_notify_ip_block`` off the event loop, bounded in time."""
    try:
        await asyncio.wait_for(
            asyncio.to_thread(_notify_ip_block, rejections, cooldown_minutes),
            timeout=_NOTIFY_TIMEOUT_SECONDS,
        )
    except Exception:  # includes the timeout; the thread finishes on its own
        logger.warning("IP-block notification did not complete in time (non-fatal)")


#: Seconds to wait before re-checking the egress IP after a forbidden/unknown result.
EGRESS_RECHECK_SECONDS = 5 * 60


async def _wait_for_allowed_egress() -> None:
    """Return only when the egress IP is allowed; never contacts PJUD meanwhile.

    FAIL CLOSED: an unknown IP waits too. Sleeps EGRESS_RECHECK_SECONDS between
    checks, so it can never spin.
    """
    while True:
        allowed, ip, reason = await asyncio.to_thread(egress_allowed)
        if allowed:
            return
        logger.warning(
            "Egress guard: not syncing (%s, ip=%s); re-checking in %d s",
            reason, ip or "desconocida", EGRESS_RECHECK_SECONDS,
        )
        with timed("waits"):
            await asyncio.sleep(EGRESS_RECHECK_SECONDS)


def _wall_now() -> datetime:
    """Timezone-aware local wall clock (tests replace it)."""
    return datetime.now().astimezone()


def _next_fire_text(now: datetime) -> str:
    """When APScheduler will fire the sync job next, relative to *now*.

    ``overdue`` means the slot already passed while a cycle was still running:
    with ``max_instances=1`` and ``coalesce`` that fire is dropped or merged, so
    a cycle longer than the interval silently costs fires. Never raises.
    """
    try:
        job = _scheduler.get_job(_SYNC_JOB_ID) if _scheduler is not None else None
        next_run = getattr(job, "next_run_time", None) if job is not None else None
        if next_run is None:
            return "next fire unknown"
        delta = (next_run - now).total_seconds()
        when = next_run.strftime("%Y-%m-%d %H:%M")
        if delta >= 0:
            return f"next fire {when} (in {format_gap(delta)})"
        return f"next fire {when} (overdue by {format_gap(-delta)})"
    except Exception:  # noqa: BLE001 — observability must never break the cycle
        return "next fire unknown"


def _log_cycle_start(now: datetime) -> None:
    """One line per cycle: the gap since the previous one and the next fire."""
    try:
        if _previous_cycle is None:
            previous = "first cycle since worker start"
        else:
            prev_start, prev_end = _previous_cycle
            previous = (
                f"previous cycle started {format_gap((now - prev_start).total_seconds())} ago "
                f"and ended {format_gap((now - prev_end).total_seconds())} ago "
                f"(ran {format_gap((prev_end - prev_start).total_seconds())})"
            )
        logger.info(
            "Cycle start: %s; interval=%dh; %s",
            previous, SYNC_INTERVAL_HOURS, _next_fire_text(now),
        )
    except Exception:  # noqa: BLE001
        logger.exception("Cycle start line failed (non-fatal)")


def _log_lawyer_progress(lawyer_id: int, competencia: str) -> None:
    """Running breakdown after each lawyer, not only at the end of the cycle.

    ``_log_cycle_summary`` runs in a ``finally``, so it survives an exception
    -- but a kill unwinds nothing. On the scraping station the machine sleeps
    mid-cycle and the process is killed, which is why that summary has never
    been emitted once and the instrumentation has produced no data at all.
    This line is what remains when nothing unwinds.

    A no-op outside a cycle: observability must never break the cycle, and
    must never invent a timer that is not there.
    """
    timer = current_timer()
    if timer is None:
        return
    try:
        logger.info(
            "Cycle progress: after %s lawyer %d | elapsed=%s | %s",
            competencia,
            lawyer_id,
            format_gap_seconds(timer.elapsed()),
            format_breakdown(timer),
        )
    except Exception:  # noqa: BLE001 — observability must never break the cycle
        logger.exception("Cycle progress line failed (non-fatal)")


def _log_cycle_summary(timer: CycleTimer, now: datetime) -> None:
    """One line per cycle: where the time went, lawyer counters, next fire."""
    try:
        results = timer.results
        if results:
            lawyers = (
                f"total={results.get('total_lawyers', 0)} "
                f"synced={results.get('synced', 0)} "
                f"fresh={results.get('fresh', 0)} "
                f"skipped={results.get('skipped', 0)} "
                f"failed={results.get('failed', 0)}"
            )
        else:
            lawyers = "n/a (cycle ended before the lawyer loop)"
        logger.info(
            "Cycle summary: total=%s | %s | lawyers %s | %s",
            format_gap_seconds(timer.elapsed()),
            format_breakdown(timer),
            lawyers,
            _next_fire_text(now),
        )
    except Exception:  # noqa: BLE001
        logger.exception("Cycle summary line failed (non-fatal)")


# ============================================================================
# CONFIGURATION
# ============================================================================

# How often to run sync (in hours)
SYNC_INTERVAL_HOURS = settings.SYNC_INTERVAL_HOURS

# Calendar day (Chile) of the last successful Sysgal causas sync; process-local, so a
# worker restart may repeat one cheap incremental sync.
_last_sysgal_causas_day: Optional[date] = None


def _chile_now() -> datetime:
    return datetime.now(ZoneInfo("America/Santiago"))


def _maybe_sync_sysgal_causas(db: Session) -> None:
    """Run the incremental Sysgal causas sync + queue refresh at most once per Chile day.

    Gated by ``SYSGAL_CAUSAS_SYNC_ENABLED`` (only the VM can reach Sysgal). SAFE-FAIL: an
    exception is logged and never breaks the cycle; the day is marked done only on success.
    """
    global _last_sysgal_causas_day
    if not settings.SYSGAL_CAUSAS_SYNC_ENABLED:
        return
    today = _chile_now().date()
    if _last_sysgal_causas_day == today:
        return
    try:
        from app.services.sysgal_causas import sync_sysgal_causas
        from app.services.sysgal_client import SysgalClient
        from app.services.sysgal_incorporacion import encolar_incorporaciones

        client = SysgalClient(settings.SYSGAL_BASE_URL, settings.SYSGAL_API_KEY)
        if not client.is_configured:
            logger.warning("Sysgal causas sync enabled but SYSGAL_BASE_URL/SYSGAL_API_KEY are empty")
            return
        stats = sync_sysgal_causas(db, client)
        logger.info("Sysgal causas sync: %s", stats)
        queue_stats = encolar_incorporaciones(db)
        db.commit()
        logger.info("Sysgal incorporacion queue: %s", queue_stats)
        _last_sysgal_causas_day = today
    except Exception:
        db.rollback()
        logger.exception("Sysgal causas sync failed (non-fatal)")


# Chile day of the last successful Sysgal cuotas sync; process-local (a restart repeats one sync).
_last_sysgal_cuotas_day: Optional[date] = None
# Sysgal refreshes the cuotas copy ~07:00 Chile; read it after this hour.
SYSGAL_CUOTAS_SYNC_AFTER_HOUR = 8


def _maybe_sync_sysgal_cuotas(db: Session) -> None:
    """Mirror Sysgal's cuotas (mora) once per Chile day, from 08:00 on.

    Gated by ``SYSGAL_CUOTAS_SYNC_ENABLED`` + base URL/key. SAFE-FAIL: a failure rolls back (the
    stored data stays as it was), is logged, and is retried next cycle; the day is marked done
    only on success.
    """
    global _last_sysgal_cuotas_day
    if not settings.SYSGAL_CUOTAS_SYNC_ENABLED:
        return
    now = _chile_now()
    today = now.date()
    if now.hour < SYSGAL_CUOTAS_SYNC_AFTER_HOUR or _last_sysgal_cuotas_day == today:
        return
    try:
        from app.services.sysgal_client import SysgalClient
        from app.services.sysgal_cuotas import sync_sysgal_cuotas

        client = SysgalClient(settings.SYSGAL_BASE_URL, settings.SYSGAL_API_KEY)
        if not client.is_configured:
            logger.warning("Sysgal cuotas sync enabled but SYSGAL_BASE_URL/SYSGAL_API_KEY are empty")
            return
        stats = sync_sysgal_cuotas(db, client)
        db.commit()
        logger.info("Sysgal cuotas sync: %s", stats)
        _last_sysgal_cuotas_day = today
    except Exception:
        db.rollback()
        logger.exception("Sysgal cuotas sync failed (non-fatal)")


# Chile day on which the previous month's avance-de-cartera snapshot was settled (taken, or
# already there / closed); process-local, a restart only repeats a cheap existence check.
_last_avance_snapshot_day: Optional[date] = None


def _flush_pjud_metrics(db: Session) -> None:
    """Flush the PJUD request counters (measurement only; never raises)."""
    try:
        from app.services import pjud_metrics

        pjud_metrics.flush(db)
    except Exception:  # noqa: BLE001
        logger.warning("PJUD metrics flush failed (non-fatal)")


def _maybe_take_avance_snapshot(db: Session) -> None:
    """On day 1 (Chile, after 01:00) to day 5 freeze the previous month's Sysgal cartera stats.

    Days 2-5 only catch up a missed day 1 (the service skips a month that is already there);
    later days are left to the admin POST. At most one attempt per Chile day.

    Same gate as the causas sync (only the VM can reach Sysgal). Idempotent: the service skips
    a month that already has a snapshot or whose liquidación is closed. SAFE-FAIL: a failure is
    logged and retried on the next run; it never breaks the cycle.
    """
    global _last_avance_snapshot_day
    if not settings.SYSGAL_CAUSAS_SYNC_ENABLED:
        return
    now = _chile_now()
    today = now.date()
    if not 1 <= today.day <= 5 or (today.day == 1 and now.hour < 1) or _last_avance_snapshot_day == today:
        return
    try:
        from app.services.avance_cartera import take_previous_month_if_missing
        from app.services.sysgal_client import SysgalClient

        client = SysgalClient(settings.SYSGAL_BASE_URL, settings.SYSGAL_API_KEY)
        if not client.is_configured:
            logger.warning("Avance cartera snapshot enabled but SYSGAL_BASE_URL/SYSGAL_API_KEY are empty")
            return
        result = take_previous_month_if_missing(db, client, today)
        logger.info("Avance cartera snapshot: %s", result)
        _last_avance_snapshot_day = today
    except Exception:
        db.rollback()
        logger.exception("Avance cartera snapshot failed (non-fatal)")

def _consulta_court(tribunal: Optional[int], court_name: Optional[str]) -> dict:
    """consulta_by_rol kwargs for the expected court: its pjud_tribunal ("0" = all) and name."""
    return {"tribunal": str(tribunal) if tribunal is not None else "0", "court_name": court_name}


class _FirmConsulta:
    """Lazy firm Clave Única session + ``consulta_by_rol`` for the Sysgal incorporation.

    Same acquisition as scripts/consulta_sync.py (firm credentials, no captcha, never a lawyer's
    Mis-causas session). Nothing is opened until the first ``fetch``; the session is not stored.
    """

    def __init__(self, credentials):
        self._credentials = credentials  # (rut, password)
        self._scraper = None
        self._session = None

    async def _login(self):
        from app.scrapper.pjud.civil import CivilScraper
        from app.scrapper.pjud.clave_unica import ClaveUnicaAuth, ClaveUnicaCredentials

        if self._scraper is None:
            self._scraper = CivilScraper(headless=_pjud_headless())
            self._scraper.reuse_context = True
        sc = self._scraper
        if not sc._browser:
            await sc.start()
        ctx = await sc._browser.new_context(viewport={"width": 1280, "height": 800})
        try:
            page = await ctx.new_page()
            rut, password = self._credentials
            self._session = await ClaveUnicaAuth().login(
                page, ClaveUnicaCredentials(rut=rut, password=password), 0
            )
        finally:
            await ctx.close()
        sc._page = None

    async def fetch(
        self, rol: str, corte: int, tribunal: Optional[int] = None, court_name: Optional[str] = None
    ):
        from app.scrapper.pjud.exceptions import ConsultaSessionExpired

        court = _consulta_court(tribunal, court_name)
        if self._session is None:
            await self._login()
        try:
            return await self._scraper.consulta_by_rol(self._session, rol, str(corte), **court)
        except ConsultaSessionExpired:
            await self._login()  # one re-login, as sync_via_consulta does
            return await self._scraper.consulta_by_rol(self._session, rol, str(corte), **court)

    async def aclose(self) -> None:
        if self._scraper is not None:
            try:
                await self._scraper.stop()
            except Exception:
                logger.warning("Sysgal incorporacion: browser close failed (non-fatal)")


class _LawyerSessionConsulta:
    """``consulta_by_rol`` inside the firm lawyer's OWN PJUD session (segunda clave or Clave Única).

    The session is obtained exactly as her sync cycle does: the stored one first, else
    ``_reauth`` (which persists it, audits it and alerts the supervisor on bad credentials), so
    the incorporation never opens a second parallel session for her. The session is left in the
    store on close; only the incorporation's own browser is stopped.
    """

    def __init__(self, lawyer, store: SessionStore, db: Session):
        self._lawyer = lawyer
        self._store = store
        self._db = db
        self._scraper = None
        self._session = None

    def _rejected(self, reason: Optional[str]) -> LoginPageError:
        return LoginPageError(f"firm session unavailable: {reason or 'unknown'}")

    async def _ensure_session(self) -> PJUDSession:
        if self._session is not None:
            return self._session
        session = await self._store.get_session_by_lawyer(int(self._lawyer.id))
        if session is None:
            session, reason = await _reauth_with_network_retry(self._lawyer, self._store)
            self._db.commit()  # persist credential_alert_sent_at changes, as sync_lawyer_cases
            if session is None:
                raise self._rejected(reason)
        self._session = session
        return session

    async def _ensure_scraper(self):
        if self._scraper is None:
            from app.scrapper.pjud.civil import CivilScraper

            self._scraper = CivilScraper(headless=_pjud_headless())
            self._scraper.reuse_context = True
        if not self._scraper._browser:
            await self._scraper.start()
        return self._scraper

    async def fetch(
        self, rol: str, corte: int, tribunal: Optional[int] = None, court_name: Optional[str] = None
    ):
        from app.scrapper.pjud.exceptions import ConsultaSessionExpired

        court = _consulta_court(tribunal, court_name)
        session = await self._ensure_session()
        scraper = await self._ensure_scraper()
        try:
            return await scraper.consulta_by_rol(session, rol, str(corte), **court)
        except ConsultaSessionExpired:
            fresh, reason = await _reauth(self._lawyer, self._store)  # one re-login
            self._db.commit()
            if fresh is None:
                raise self._rejected(reason) from None
            self._session = fresh
            return await scraper.consulta_by_rol(fresh, rol, str(corte), **court)

    async def aclose(self) -> None:
        if self._scraper is not None:
            try:
                await self._scraper.stop()
            except Exception:
                logger.warning("Sysgal incorporacion: browser close failed (non-fatal)")


def _open_firm_consulta(db: Session):
    """Explicit CU_RUT/CU_PASSWORD env override (as the scripts), else the firm lawyer's own session."""
    import os

    rut, password = os.environ.get("CU_RUT", ""), os.environ.get("CU_PASSWORD", "")
    if rut and password:
        return _FirmConsulta((rut, password))
    from app.api.deps import firm_lawyer_id

    firm = db.get(Lawyer, firm_lawyer_id(db))
    if firm is None:
        logger.warning("Sysgal incorporacion: no firm lawyer configured")
        return None
    return _LawyerSessionConsulta(firm, get_session_store(), db)


# The Windows station restarts/self-updates daily at 04:00 Chile, closing the Playwright browser
# mid-run and tripping the incorporation brake. Wall-clock Chile time, [start, end).
INCORPORACION_VENTANA_REINICIO_INICIO = time(3, 30)
INCORPORACION_VENTANA_REINICIO_FIN = time(4, 30)


def _pjud_en_pausa(db: Session, job: str) -> bool:
    """S1: True (and a log line) while the PJUD rejection pause is active. Checked before any browser."""
    try:
        from app.services import pjud_bloqueo

        if pjud_bloqueo.en_pausa(db):
            hasta = datetime.fromtimestamp(pjud_bloqueo.bloqueado_hasta(db), ZoneInfo("America/Santiago"))
            logger.info("%s skipped: pausa por rechazo del PJUD hasta %s", job, hasta.strftime("%H:%M"))
            return True
    except Exception:
        db.rollback()
        logger.exception("PJUD pause check failed (non-fatal)")
    return False


async def _atender_rechazo_pjud(db: Session, exc: Optional[BaseException] = None) -> None:
    """S1: after a PJUD job, start the global pause if the F5 rejection page was seen.

    Triggers on ``exc`` being a ``PJUDBlockedError`` or on the scraper's pending marker (the
    detail phase swallows the exception into its batch errors). One alert per block.
    SAFE-FAIL: never raises.
    """
    try:
        from app.services import egress_guard, pjud_bloqueo

        visto = pjud_bloqueo.consumir_rechazo()
        if not (visto or isinstance(exc, PJUDBlockedError)):
            return
        cached = getattr(egress_guard, "_cache", None)
        ip = cached[1][1] if cached else None
        pjud_bloqueo.registrar_bloqueo(db, ip=ip)
    except Exception:
        db.rollback()
        logger.exception("PJUD block registration failed (non-fatal)")


async def _maybe_run_sysgal_incorporacion(db: Session) -> None:
    """Consume the Sysgal incorporation queue between lawyer units (SAFE-FAIL, egress-guarded).

    OFF unless ``sysgal_incorporacion_por_dia`` > 0 in the DB; the run itself checks pace and the
    brake before any PJUD request, and opens the firm session lazily on the first one.
    """
    firm = None
    try:
        from app.services import app_settings

        if app_settings.get_ritmo(db)["por_dia"] <= 0:
            return  # OFF (default): no egress lookup, no PJUD, nothing
        if _pjud_en_pausa(db, "Sysgal incorporacion"):
            return
        if (
            INCORPORACION_VENTANA_REINICIO_INICIO
            <= _chile_now().time()
            < INCORPORACION_VENTANA_REINICIO_FIN
        ):
            logger.info("Sysgal incorporacion skipped: ventana de reinicio de la estación 03:30-04:30")
            return
        allowed, ip, reason = await asyncio.to_thread(egress_allowed)
        if not allowed:
            logger.warning("Sysgal incorporacion skipped: egress %s (ip=%s)", reason, ip or "desconocida")
            return
        from app.services.sysgal_incorporacion_pjud import run_incorporacion

        firm = _open_firm_consulta(db)
        if firm is None:
            return
        await run_incorporacion(db, firm.fetch)
    except Exception as exc:
        db.rollback()
        if isinstance(exc, PJUDBlockedError):
            await _atender_rechazo_pjud(db, exc)
        logger.exception("Sysgal incorporacion failed (non-fatal)")
    finally:
        if firm is not None:
            await firm.aclose()


# Only one public-search browser session at a time, ever (the station loop is sequential, but a
# second caller must never open another browser).
_publico_busy: bool = False


def _pjud_headless() -> bool:
    """Headless unless the station sets PJUD_HEADLESS=false (visible browser)."""
    return bool(settings.PJUD_HEADLESS)

# When the last tribunal-catalogue refresh failed (naive UTC). A failed refresh is retried at
# most once per hour, never on every station loop (each try is a PJUD visit).
_catalogo_fallo_at: Optional[datetime] = None
CATALOGO_REINTENTO = timedelta(hours=1)


def _catalogo_due(db: Session) -> bool:
    from app.services import pjud_busqueda_fecha as svc

    if not svc.catalogo_vencido(db):
        return False
    return _catalogo_fallo_at is None or datetime.utcnow() - _catalogo_fallo_at >= CATALOGO_REINTENTO


async def _run_publico_busqueda(db: Session) -> dict:
    """One FRESH logged-out browser session: catalogue if due, then the listing, then the confirmation.

    S28.5: the run keeps working until the hour's budget or the work is exhausted. The listing of the
    active search goes first (S28.1); in the same browser session, once no search has runnable
    listing work (listed, or paused by its brake), the confirmation queue (S28.2) runs inside the
    remaining budget, re-checking first that tracking is healthy (estacion-resiliencia S2). S32: while a
    search has work, that work goes there instead: manual PDF requests first, then the active search
    (every causa confirmed, then its PDFs), one search after another. S30.3: once no search has work, the
    S28 queue and then the automatic PDF queue serve what no search owns, in the same session.
    S34: the listing no longer runs alone. Each pause between its tribunals is spent on the active search
    (``TrabajoActivo.entre_tribunales``), and the same worker goes on once the listing is over or waits for
    the next hour (its own share, ``tope_listado``). Only the hour's total budget (``tope_hora``) ends the run.
    """
    from app.scrapper.pjud.civil import CivilScraper
    from app.scrapper.pjud.publico_fecha import PublicoFechaDriver
    from app.services import pjud_busqueda_fecha as svc

    global _catalogo_fallo_at
    scraper = CivilScraper(headless=_pjud_headless())
    stats: dict = {}
    try:
        page = await scraper.open_public_page()
        driver = PublicoFechaDriver(page)
        if _catalogo_due(db):
            try:
                stats["catalogo"] = await svc.refrescar_catalogo(db, driver)
                _catalogo_fallo_at = None
            except Exception:
                db.rollback()
                _catalogo_fallo_at = datetime.utcnow()
                logger.exception("Publico fecha: tribunal catalogue refresh failed (non-fatal)")
        busqueda = svc.siguiente_busqueda(db)
        trabajo = None
        if busqueda is not None:
            # S28.1: the listing opens no modal, so the daily modal cap does not apply to it.
            trabajo = svc.TrabajoActivo(db, driver)
            listado = await svc.procesar_busqueda(db, driver, busqueda, entre_tribunales=trabajo.entre_tribunales)
            stats.update(listado)
            stats["busqueda_id"] = busqueda.id
            if trabajo.usado:
                stats["busqueda_activa"] = trabajo.resumen
            if listado.get("tope_hora"):
                return stats
        if svc.busqueda_activa_con_presupuesto(db, svc._chile_today()):  # S34.2: never waits for a listing
            if svc.seguimiento_fallando(db):
                logger.info("Publico fecha: búsqueda activa omitida, el seguimiento está fallando")
                return stats
            stats["busqueda_activa"] = await svc.trabajar_busqueda_activa(db, driver, trabajo=trabajo)
        if svc.busqueda_activa(db) is not None:  # S32.1: the global queues wait for the searches
            return stats
        if svc.siguiente_busqueda(db) is None and svc.confirmacion_con_presupuesto(db, svc._chile_today()):
            if svc.seguimiento_fallando(db):
                logger.info("Publico fecha: confirmación omitida, el seguimiento está fallando")
                return stats
            stats["confirmacion"] = await svc.confirmar_pendientes(db, driver)
        if svc.siguiente_busqueda(db) is None and svc.pdf_automatico_con_presupuesto(db, svc._chile_today()):
            if svc.seguimiento_fallando(db):
                logger.info("Publico fecha: PDF automáticos omitidos, el seguimiento está fallando")
                return stats
            stats["pdf_automatico"] = await svc.descargar_pdfs_automaticos(db, driver)
        return stats
    finally:
        try:
            await scraper.stop()
        except Exception:
            logger.warning("Publico fecha: browser close failed (non-fatal)")


async def _procesar_busquedas_publicas(db: Session) -> None:
    """Station loop hook: work the on-request public date searches (S8-S12, S28).

    Master switch ``PUBLICO_FECHA_ENABLED``; also needs ``PJUD_SCRAPING_ENABLED``, an allowed
    egress and to be outside the 03:30-04:30 restart window. Runs only when there is something
    to do (stale catalogue, a search with listing work, or active-search / confirmation / automatic PDF
    work with budget left) and never while tracking is failing nor during the PJUD block pause. SAFE-FAIL.
    """
    global _publico_busy
    if not settings.PUBLICO_FECHA_ENABLED or not settings.PJUD_SCRAPING_ENABLED:
        return
    if _publico_busy:
        return
    now = _chile_now()
    if INCORPORACION_VENTANA_REINICIO_INICIO <= now.time() < INCORPORACION_VENTANA_REINICIO_FIN:
        logger.info("Publico fecha skipped: ventana de reinicio de la estación 03:30-04:30")
        return
    if _pjud_en_pausa(db, "Publico fecha"):
        return
    _publico_busy = True
    try:
        from app.services import pjud_busqueda_fecha as svc

        listado = svc.siguiente_busqueda(db) is not None
        confirmacion = not listado and (
            svc.busqueda_activa_con_presupuesto(db, now.date())
            or svc.confirmacion_con_presupuesto(db, now.date())
            or svc.pdf_automatico_con_presupuesto(db, now.date())
        )
        if not listado and not confirmacion and not _catalogo_due(db):
            return
        if svc.seguimiento_fallando(db):
            logger.info("Publico fecha skipped: el seguimiento está fallando (últimos 3 syncs failed)")
            return
        allowed, ip, reason = await asyncio.to_thread(egress_allowed)
        if not allowed:
            logger.warning("Publico fecha skipped: egress %s (ip=%s)", reason, ip or "desconocida")
            return
        stats = await _run_publico_busqueda(db)
        logger.info("Publico fecha: %s", stats)
    except Exception as exc:
        db.rollback()
        if isinstance(exc, PJUDBlockedError):
            await _atender_rechazo_pjud(db, exc)
        logger.exception("Publico fecha failed (non-fatal)")
    finally:
        _publico_busy = False


async def _publico_busquedas_job() -> None:
    """APScheduler entry point (every 5 min, station only): its own short-lived session.

    ``_procesar_busquedas_publicas`` keeps ``_publico_busy`` so two runs never overlap.
    """
    db = SessionLocal()
    try:
        await _procesar_busquedas_publicas(db)
    finally:
        db.close()


PUBLICO_BUSQUEDAS_INTERVALO_MIN = 5


async def _semaforo_recompute_job() -> None:
    """APScheduler entry point (nightly, S5): recompute every active case's semaforo.

    Engine only, never the PJUD: the stored colour is a function of the day, and a case
    that did not sync would keep yesterday's. Runs off the event loop with its own
    session. At most once per Chile day (``run_daily_recompute`` persists the day).
    SAFE-FAIL: a failure is logged and retried on the next fire.
    """
    from app.services import semaforo_recompute

    db = SessionLocal()
    try:
        today = _chile_now().date()
        await asyncio.to_thread(semaforo_recompute.run_daily_recompute, db, today=today)
    except Exception:
        db.rollback()
        logger.exception("Semaforo recompute diario failed (non-fatal)")
    finally:
        db.close()


async def _semaforo_pendientes_job() -> None:
    """APScheduler entry point (hourly 07:00-22:00 Chile, S5): send the semaforo_rojo
    alerts of the cases the nightly sweep turned rojo. Nothing goes out at night
    (``emit_pending_alerts`` also refuses before 07:00). Own session; SAFE-FAIL.
    """
    from app.services import semaforo_recompute

    db = SessionLocal()
    try:
        await asyncio.to_thread(semaforo_recompute.emit_pending_alerts, db, now=_chile_now())
    except Exception:
        db.rollback()
        logger.exception("Semaforo avisos diferidos failed (non-fatal)")
    finally:
        db.close()


#: Exit code of the worker after an applied remote restart. Non-zero, so the station's
#: launcher (scripts/station/run-worker.ps1) reports it and the scheduled task restarts it.
ESTACION_REINICIO_EXIT_CODE = 3

#: How often the remote-restart check runs, as its own job (estacion-resiliencia S7).
ESTACION_REINICIO_INTERVALO_MIN = 1


def _salir_para_reiniciar() -> None:
    """End the whole worker process with ``ESTACION_REINICIO_EXIT_CODE``.

    ``sys.exit`` would only raise SystemExit inside the APScheduler job (the executor
    swallows it), so the logs are flushed and the process ends with ``os._exit``.
    """
    logger.warning(
        "Estacion reinicio: saliendo del proceso (codigo %d) para que la tarea lo reinicie",
        ESTACION_REINICIO_EXIT_CODE,
    )
    for handler in list(logging.getLogger().handlers) + list(logger.handlers):
        try:
            handler.flush()
        except Exception:  # noqa: BLE001 — flushing is best effort before the exit
            pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001
            pass
    os._exit(ESTACION_REINICIO_EXIT_CODE)


async def _maybe_reiniciar_estacion(db: Session) -> None:
    """Apply a pending admin restart request (SAFE-FAIL; station process only).

    Runs from its own 1-minute job (``_estacion_reinicio_job``), never from the sync
    cycle, so a hung cycle cannot block it. ``aplicar_si_pendiente`` resets the
    in-memory state and COMMITS ``estacion_reinicio_hecho_at``; only when it reports
    ``reiniciado`` does the process exit, so the request is consumed exactly once.
    The VM worker (PJUD_SCRAPING_ENABLED=false) never acts on it.
    """
    if not settings.PJUD_SCRAPING_ENABLED:
        return
    try:
        from app.services import estacion_reinicio

        resultado = await estacion_reinicio.aplicar_si_pendiente(
            db, _PROCESS_STARTED_AT, _wall_now()
        )
    except Exception:
        logger.exception("Estacion reinicio hook failed (non-fatal)")
        return
    if resultado == "reiniciado":
        _salir_para_reiniciar()


async def _estacion_reinicio_job() -> None:
    """APScheduler entry point (every minute, station only): its own short-lived session."""
    db = SessionLocal()
    try:
        await _maybe_reiniciar_estacion(db)
    finally:
        db.close()


# Max age before considering data stale (in hours)
MAX_DATA_AGE_HOURS = settings.MAX_DATA_AGE_HOURS


def _active_lawyer_ids_by_staleness(db: Session) -> list[int]:
    """Active lawyer ids in the order the cycle should visit them.

    Oldest successful sync first; lawyers that never completed a sync go first
    of all; ties break by id. Only ``completed`` runs count — a string of
    failures does not make a lawyer "recent".

    Why: the cycle used to iterate ``query(Lawyer).all()`` with no ORDER BY, i.e.
    Postgres heap order. Each lawyer takes ~1h and the worker restarts about
    daily, so the same 6–7 lawyers at the head of the heap synced every day while
    the tail (Carla included) never got a turn for two weeks. Ordering by
    staleness makes the rotation fair no matter where a cycle gets cut.

    ``SYNC_LAWYER_IDS`` narrows the set (split load across machines / isolate one
    lawyer) but never the order: staleness still decides, not the setting's order.
    Unknown or inactive ids simply don't match. If the setting is non-empty but
    yields no valid id (a typo), nobody is visited — failing closed beats a
    silent fallback to the whole firm when the intent was to isolate one lawyer.
    """
    last_ok = (
        db.query(
            SyncHistory.lawyer_id.label("lawyer_id"),
            func.max(SyncHistory.completed_at).label("last_ok"),
        )
        .filter(SyncHistory.status == "completed")
        .group_by(SyncHistory.lawyer_id)
        .subquery()
    )
    query = (
        db.query(Lawyer.id, last_ok.c.last_ok)
        .outerjoin(last_ok, last_ok.c.lawyer_id == Lawyer.id)
        .filter(Lawyer.is_active.is_(True), Lawyer.role != "procurador")
    )
    if settings.SYNC_LAWYER_IDS.strip():
        wanted = settings.sync_lawyer_ids_list
        # Say it out loud: this setting is edited by hand in the .env of each
        # machine, and failing closed on a typo means the worker goes quiet.
        # Without a log line that silence looks exactly like a crashed cycle.
        if wanted:
            logger.info("SYNC_LAWYER_IDS restricts this cycle to lawyers %s", wanted)
        else:
            logger.warning(
                "SYNC_LAWYER_IDS=%r holds no usable lawyer id, so this cycle "
                "visits nobody. Clear it to sync every active lawyer.",
                settings.SYNC_LAWYER_IDS,
            )
        query = query.filter(Lawyer.id.in_(wanted))
    rows = query.all()
    # Sort in Python: NULLS FIRST is dialect-dependent (SQLite in tests).
    rows.sort(key=lambda r: (r.last_ok is not None, r.last_ok or datetime.min, r.id))
    return [r.id for r in rows]

# Competencias to sync — sourced from settings (default civil-only). The firm
# only handles juicio-ejecutivo DEFENSE (civil); laboral/penal would be wasted
# PJUD requests and extra Shape exposure. Reversible via SYNC_COMPETENCIAS env
# var without a code change. Kept a module-level list so the two
# `for competencia in COMPETENCIAS` loops below are unchanged.
COMPETENCIAS = settings.sync_competencias_list


# ============================================================================
# SYNC JOBS
# ============================================================================

def _audit_validation(
    lawyer: Lawyer,
    credential_type: str,
    ok: bool,
    detail: Optional[str] = None,
) -> None:
    """Record a credential validation outcome for the monitoring module.

    SAFE-FAIL: an audit failure must NEVER break re-auth, so every error is
    swallowed and logged (never the credential itself). Uses the ORM session
    already attached to ``lawyer`` (the caller loaded it from the DB and mutates
    ``credential_alert_sent_at`` on the same session).

    Called ONLY on definitive credential outcomes — auth success or a
    PJUD-*rejected* credential. It is deliberately NOT called on transient
    failures (Shape blocks, timeouts, network errors): those do not mean the
    credential changed, and recording them would pollute the audit with false
    "failing" events and mask a genuine rotation.
    """
    try:
        from sqlalchemy.orm import object_session
        from app.services.credential_audit import record_validation

        db = object_session(lawyer)
        if db is None:
            return
        record_validation(db, int(lawyer.id), credential_type, ok=ok, detail=detail)
    except Exception as exc:  # pragma: no cover - defensive; must not break reauth
        logger.warning(
            "Credential audit failed for lawyer %s (%s): %s",
            getattr(lawyer, "id", "?"),
            credential_type,
            exc,
        )


def _run_semaforo_alerts_safely(db: Session) -> None:
    """Raise and send the plazo semaforo alerts due now (see
    ``app.services.semaforo_alerts``). SAFE-FAIL: the semaforo is calendar-
    driven, so a failure here must never abort or delay the sync cycle; the
    next call (the next cycle, or the cron job) picks up whatever this one
    missed."""
    try:
        from app.services.semaforo_alerts import run_semaforo_alerts

        summary = run_semaforo_alerts(db)
        logger.info("Semaforo de plazos: %s", summary)
    except Exception:
        logger.exception("Semaforo de plazos failed (non-fatal)")


def _maybe_take_cartera_snapshot(db: Session) -> None:
    """Take the current period's cartera snapshot once, the first cycle that
    notices none exists yet — cheap single-row check, SAFE-FAIL like the
    credential/Sysgal scans above (a failure here must never abort the sync
    cycle). Automatic snapshots are recorded with ``tomado_por=None`` so they
    are distinguishable from an admin-triggered ``POST /cartera/snapshot``.
    """
    from app.services.cartera_snapshot import periodo_actual, tomar_snapshot
    from app.models.cartera_snapshot import CarteraSnapshotRun

    periodo = periodo_actual()
    try:
        exists = (
            db.query(CarteraSnapshotRun.id)
            .filter(CarteraSnapshotRun.periodo == periodo)
            .first()
            is not None
        )
        if exists:
            logger.debug("Cartera snapshot %s ya existe, se omite este ciclo", periodo)
            return

        summary = tomar_snapshot(db, periodo, tomado_por=None)
        logger.info(
            "Cartera snapshot %s tomado automáticamente (%d causas)",
            periodo,
            summary["causas"],
        )
    except Exception:
        logger.exception("Cartera snapshot automático falló para periodo %s (non-fatal)", periodo)


def _credential_failure_detail(exc: InvalidCredentialsError) -> str:
    """Vault detail for a definitive credential failure.

    ``CredentialExpiredError`` (PJUD demands a clave renewal) is recorded apart
    from a plainly rejected clave so the monitoring module can tell "renew"
    from "wrong".
    """
    return "credential_expired" if isinstance(exc, CredentialExpiredError) else "invalid_credentials"


# detect_and_sync_movements appends one of these when it stops the batch early
# (the proactive rotation reason carries its own marker: it is a planned stop,
# not a failure, but operators still need it in sync_history.error_message).
_BATCH_STOP_MARKERS = (
    "lote detenido",
    "batch stopped",
    DETAIL_ROTATION_REASON_MARKER,
    EGRESS_REASON_PREFIX,
)


def _batch_stop_reason(mov_errors: list[str]) -> Optional[str]:
    """Return the batch-stop entry from *mov_errors*, if the batch was aborted."""
    for err in reversed(mov_errors):
        if any(marker in err for marker in _BATCH_STOP_MARKERS):
            return err
    return None


async def _reauth(
    lawyer: Lawyer,
    store: SessionStore,
) -> tuple[Optional[PJUDSession], Optional[str]]:
    """Attempt autonomous re-authentication for a lawyer whose session has expired.

    SECURITY NOTE (ADR-6 / R1):
    This function decrypts stored PJUD credentials using Fernet symmetric
    encryption.  The stored values are REVERSIBLE ciphertext — NOT hashes.
    Reversibility is required because the worker must replay the plaintext
    password to PJUD during autonomous login.

    What is stored and where:
    - ``lawyers.encrypted_pjud_password``: Fernet ciphertext of the PJUD captcha
      password (captcha auth method).
    - ``lawyers.encrypted_clave_unica_password``: Fernet ciphertext of the Clave
      Única password (clave_unica auth method).

    Key handling requirements:
    - ``settings.ENCRYPTION_KEY`` MUST be sourced from a secret manager
      (never committed to the repository).
    - Key access MUST be restricted to the worker/API roles only.
    - The key MUST be rotated on exposure; rotate by re-encrypting all rows.
    - Plaintext passwords are NEVER written to any log, DB field, or cache
      other than the Fernet ciphertext columns above.

    Branch logic (ADR-7, post organic-reCAPTCHA segunda-clave automation):
    - ``clave_unica``: always re-authenticatable (no captcha).  Decrypts
      ``encrypted_clave_unica_password``, calls headless ``ClaveUnicaAuth.login``,
      persists the fresh session.
    - ``captcha`` (segunda clave): auto-loginable via an ORGANIC reCAPTCHA v3
      token — NOT 2Captcha (that integration was removed; policy: never
      2Captcha).  Decrypts ``encrypted_pjud_password``, runs a headless
      ``CivilScraper``, and calls ``login_with_segunda_clave``, which
      generates the reCAPTCHA v3 token in-page (same real browser that
      already passes F5 Shape gives it a human-looking score) and reuses
      ``login_with_token``.  Persists the fresh session on success.
    - Missing/unrecognised method or no creds: returns
      ``(None, "no_credentials")`` — skips gracefully.

    Supervisor credential-change alert:
    Both the ``clave_unica`` and ``captcha`` login calls raise
    ``InvalidCredentialsError`` when PJUD rejected the RUT/password (the
    lawyer likely changed their clave — retry is pointless).  On that
    specific exception, and ONLY that one (a ``ShapeChallengeError`` or any
    other transient error never triggers this), this function emails the
    configured supervisor exactly once per failure episode via
    ``send_supervisor_credential_alert`` and sets
    ``lawyer.credential_alert_sent_at``.  A later successful re-auth clears
    that field so a future credential change alerts again.  The caller is
    responsible for committing the ``lawyer`` row (see ``sync_lawyer_cases``).

    Args:
        lawyer: Lawyer ORM row with optional encrypted credential fields.
        store: Active ``SessionStore`` for persisting the refreshed session.

    Returns:
        ``(PJUDSession, None)`` on success, or ``(None, reason_str)`` on skip.
    """
    method = getattr(lawyer, "preferred_auth_method", None)

    if method == "clave_unica":
        enc_pass = getattr(lawyer, "encrypted_clave_unica_password", None)
        if not enc_pass:
            logger.warning("Lawyer %d: no encrypted clave_unica password stored", lawyer.id)
            return None, "no_credentials"

        try:
            password = decrypt_pjud_password(str(enc_pass))
        except Exception as exc:
            logger.error("Lawyer %d: failed to decrypt stored credential: %s", lawyer.id, exc)
            return None, "decrypt_failed"

        clave_rut = str(getattr(lawyer, "clave_unica_rut", None) or lawyer.rut)

        # Lazy imports keep Playwright out of the module-level namespace so the
        # worker process doesn't require a browser installed just to import this
        # module.
        from app.scrapper.pjud.clave_unica import ClaveUnicaAuth, ClaveUnicaCredentials
        from app.scrapper.pjud.browser import BrowserFactory

        try:
            async with BrowserFactory(headless=_pjud_headless()) as factory:
                page = await factory.new_page()
                credentials = ClaveUnicaCredentials(rut=clave_rut, password=password)
                auth = ClaveUnicaAuth()
                session = await auth.login(page, credentials, int(lawyer.id))
                await store.asave_session(session)
                # Login succeeded — clear any prior credential-alert de-dup
                # marker so a FUTURE credential change alerts again.
                if getattr(lawyer, "credential_alert_sent_at", None) is not None:
                    lawyer.credential_alert_sent_at = None
                logger.info("Re-auth (clave_unica) succeeded for lawyer %d", lawyer.id)
                _audit_validation(lawyer, "clave_unica", ok=True)
                return session, None
        except InvalidCredentialsError as exc:
            # The lawyer changed their Clave Única / segunda clave — retrying
            # will never succeed. Alert the supervisor exactly once per
            # failure episode (de-dup via credential_alert_sent_at); a Shape
            # block or transient error must NEVER reach this branch.
            logger.error(
                "Re-auth (clave_unica) failed for lawyer %d: invalid credentials (%s)",
                lawyer.id,
                exc,
            )
            if getattr(lawyer, "credential_alert_sent_at", None) is None:
                sent = await send_supervisor_credential_alert(lawyer, str(exc))
                if sent:
                    lawyer.credential_alert_sent_at = datetime.utcnow()
            _audit_validation(lawyer, "clave_unica", ok=False, detail=_credential_failure_detail(exc))
            return None, "invalid_credentials"
        except LoginPageError as exc:
            # PJUD bounced the login back to its login page with no recognised
            # credential message. Retry-able (no supervisor email, alert marker
            # untouched) but it IS a rejected login: record it so the vault
            # stops showing "Válida" for a lawyer who cannot log in.
            logger.error(
                "Re-auth (clave_unica) failed for lawyer %d: stuck on login page (%s)",
                lawyer.id,
                exc,
            )
            _audit_validation(lawyer, "clave_unica", ok=False, detail="login_page")
            return None, f"reauth_failed: {exc}"
        except Exception as exc:
            if isinstance(exc, ShapeChallengeError) and not getattr(
                exc, "_pjud_counted", False
            ):
                from app.services import pjud_metrics

                pjud_metrics.record_rejection(pjud_metrics.KIND_SHAPE, "login")
            logger.error("Re-auth (clave_unica) failed for lawyer %d: %s", lawyer.id, exc)
            return None, f"reauth_failed: {exc}"

    elif method == "captcha":
        # Segunda clave — auto-loginable via an ORGANIC reCAPTCHA v3 token
        # generated in-page (NOT 2Captcha; that integration was removed,
        # policy: never 2Captcha).
        enc_pjud_pass = getattr(lawyer, "encrypted_pjud_password", None)
        if not enc_pjud_pass:
            logger.warning("Lawyer %d: no encrypted pjud password stored", lawyer.id)
            return None, "no_credentials"

        try:
            password = decrypt_pjud_password(str(enc_pjud_pass))
        except Exception as exc:
            logger.error("Lawyer %d: failed to decrypt stored credential: %s", lawyer.id, exc)
            return None, "decrypt_failed"

        # Lazy import keeps Playwright out of the module-level namespace so
        # the worker process doesn't require a browser installed just to
        # import this module.
        from app.scrapper.pjud.civil import CivilScraper

        scraper = CivilScraper(headless=_pjud_headless())
        try:
            await scraper.start()
            session = await scraper.login_with_segunda_clave(lawyer.rut, password)
            # The scraper returns an UNBOUND session (lawyer_id=0): bind the
            # real id before persisting, same as clave_unica and the endpoints.
            # Without it every captcha lawyer overwrites the lawyer:0 key.
            session.lawyer_id = int(lawyer.id)
            await store.asave_session(session)
            # Login succeeded — clear any prior credential-alert de-dup
            # marker so a FUTURE credential change alerts again.
            if getattr(lawyer, "credential_alert_sent_at", None) is not None:
                lawyer.credential_alert_sent_at = None
            logger.info("Re-auth (captcha/organic reCAPTCHA) succeeded for lawyer %d", lawyer.id)
            _audit_validation(lawyer, "pjud", ok=True)
            return session, None
        except InvalidCredentialsError as exc:
            # The lawyer changed their segunda clave — retrying will never
            # succeed. Alert the supervisor exactly once per failure episode
            # (de-dup via credential_alert_sent_at); a Shape block or
            # transient error must NEVER reach this branch.
            logger.error(
                "Re-auth (captcha) failed for lawyer %d: invalid credentials (%s)",
                lawyer.id,
                exc,
            )
            if getattr(lawyer, "credential_alert_sent_at", None) is None:
                sent = await send_supervisor_credential_alert(lawyer, str(exc))
                if sent:
                    lawyer.credential_alert_sent_at = datetime.utcnow()
            _audit_validation(lawyer, "pjud", ok=False, detail=_credential_failure_detail(exc))
            return None, "invalid_credentials"
        except LoginPageError as exc:
            # Same as the clave_unica branch: a rejected login with no
            # recognised credential message — vault "failing", no email,
            # credential_alert_sent_at untouched.
            logger.error(
                "Re-auth (captcha) failed for lawyer %d: stuck on login page (%s)",
                lawyer.id,
                exc,
            )
            _audit_validation(lawyer, "pjud", ok=False, detail="login_page")
            return None, f"reauth_failed: {exc}"
        except Exception as exc:
            logger.error("Re-auth (captcha) failed for lawyer %d: %s", lawyer.id, exc)
            return None, f"reauth_failed: {exc}"
        finally:
            await scraper.stop()

    else:
        logger.warning(
            "Lawyer %d: preferred_auth_method=%r — no usable stored credentials",
            lawyer.id,
            method,
        )
        return None, "no_credentials"


#: Intentos de login ante un fallo de RED. 1 = sin reintento.
REAUTH_NETWORK_ATTEMPTS = 3
#: Espera entre intentos, en segundos. Los fallos de DNS medidos duraban
#: minutos con ventanas buenas en el medio, asi que la espera crece.
REAUTH_NETWORK_BACKOFF_SECONDS = (20, 45)

#: Marcas de un fallo de RED en la razon que devuelve ``_reauth``. Solo estas
#: reintentan: credenciales invalidas, ausentes, un descifrado fallido o una
#: pagina de login trabada NO se reintentan nunca -- gastan una sesion contra
#: el PJUD y, en el caso de las credenciales, pueden bloquear la cuenta.
_NETWORK_FAILURE_MARKERS = (
    "ERR_NAME_NOT_RESOLVED",
    "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_REFUSED",
    "ERR_CONNECTION_TIMED_OUT",
    "ERR_INTERNET_DISCONNECTED",
    "ERR_NETWORK_CHANGED",
    "ERR_ADDRESS_UNREACHABLE",
    "ERR_SOCKET_NOT_CONNECTED",
)


def _is_network_failure(reason: Optional[str]) -> bool:
    """True when the reason looks like the network, not the credentials.

    Conservative on purpose: anything unrecognised is NOT retried.
    """
    if not reason:
        return False
    return any(m in reason for m in _NETWORK_FAILURE_MARKERS)


async def _reauth_with_network_retry(lawyer, store, reauth=None):
    """``_reauth`` plus a bounded retry when the failure is the network.

    The station's Mac resolves the PJUD domain intermittently: measured
    2026-10-20, 115 ERR_NAME_NOT_RESOLVED in bursts of minutes with working
    windows between them, costing 11 of 13 lawyers their whole sync and
    closing the cycle in 17m38s instead of three hours. One 40-second hiccup
    must not discard three hours of work.

    Mirrors the listing-pagination recovery of #165, at the login.
    """
    attempt_reauth = reauth or _reauth
    session = None
    reason: Optional[str] = None
    for attempt in range(1, REAUTH_NETWORK_ATTEMPTS + 1):
        session, reason = await attempt_reauth(lawyer, store)
        if session is not None or not _is_network_failure(reason):
            return session, reason
        if attempt < REAUTH_NETWORK_ATTEMPTS:
            espera = REAUTH_NETWORK_BACKOFF_SECONDS[
                min(attempt - 1, len(REAUTH_NETWORK_BACKOFF_SECONDS) - 1)
            ]
            logger.warning(
                "Re-auth lawyer %s: network failure (%s). Retry %d/%d in %ss.",
                getattr(lawyer, "id", "?"), reason, attempt + 1,
                REAUTH_NETWORK_ATTEMPTS, espera,
            )
            await asyncio.sleep(espera)
    logger.error(
        "Re-auth lawyer %s: gave up after %d network failures (%s).",
        getattr(lawyer, "id", "?"), REAUTH_NETWORK_ATTEMPTS, reason,
    )
    return session, reason


async def sync_lawyer_cases(
    lawyer_id: int,
    competencia: str,
    db: Session,
) -> dict:
    """
    Sync cases for a single lawyer and competencia.

    When no active session exists, attempts autonomous re-authentication via
    stored credentials (_reauth), for both auth_method="clave_unica" and
    auth_method="captcha" (segunda clave, via an organic reCAPTCHA v3 token —
    NOT 2Captcha).  If re-auth is not possible (no stored creds) the lawyer is
    skipped with a descriptive reason rather than crashing the scheduler.

    Returns:
        Dict with sync results — one of:
        ``{"skipped": True, "reason": str}`` or
        ``{"success": True, "cases_total": int, "cases_new": int}`` or
        ``{"success": False, "error": str}``.
    """
    from app.api.v1.pjud import get_scraper

    logger.info(f"Syncing {competencia} for lawyer {lawyer_id}")

    # Fetch the lawyer row so _reauth can access stored credentials.
    lawyer = db.query(Lawyer).filter(Lawyer.id == lawyer_id).first()

    # Get active session from Redis store (async)
    store = get_session_store()
    pjud_session = await store.get_session_by_lawyer(lawyer_id)

    if pjud_session is None:
        if lawyer is None:
            logger.warning(f"No lawyer found for id {lawyer_id}, skipping")
            return {"skipped": True, "reason": "no_session"}

        with timed("login"):
            pjud_session, reason = await _reauth_with_network_retry(lawyer, store)
        # Persist any credential_alert_sent_at change _reauth made on the
        # lawyer row (set on a new invalid-credentials episode, cleared on a
        # successful re-auth) regardless of the outcome below.
        db.commit()
        if pjud_session is None:
            logger.warning(f"Skipping lawyer {lawyer_id}: {reason}")
            return {"skipped": True, "reason": reason}

    # Reauth callback shared by the listing phase (below) and the detail phase
    # (detect_and_sync_movements), so both recover from a session that PJUD
    # invalidated server-side without coupling the service to scheduler auth.
    async def _reauth_for_lawyer() -> Optional[PJUDSession]:
        if lawyer is None:
            logger.warning(
                "sync_lawyer_cases: cannot reauth — lawyer_id=%s not found in DB",
                lawyer_id,
            )
            return None
        with timed("login"):
            new_session, _reason = await _reauth(lawyer, store)
        return new_session

    # True once a fresh re-login was done because PJUD rejected the cached session.
    reauthed_after_rejection = False

    try:
        scraper = get_scraper(competencia)
        session = pjud_session  # PJUDSession object from Redis

        # Set when PJUD cut the listing short: the run is then recorded as
        # "partial" with a message naming the page, never as "completed".
        listing_incomplete_msg: Optional[str] = None

        # Scrape cases
        try:
            with timed("listing"):
                cases = await scraper.get_my_cases(
                    session=session,
                    year="",  # All years
                    max_pages=0,  # All pages
                )
        except PartialListingError as partial_exc:
            # A list page failed for good AFTER some were fetched. sync_cases only
            # upserts (never archives/deletes absent causas), so syncing the
            # partial list is safe and avoids throwing away what we already have.
            # The cut is surfaced in sync_history.error_message below so it stays
            # visible instead of being hidden behind a "completed" run.
            cases = partial_exc.cases
            total_txt = partial_exc.total_pages if partial_exc.total_pages else "?"
            listing_incomplete_msg = (
                f"Listado incompleto: se cortó en la página {partial_exc.failed_page} "
                f"de {total_txt}. Se guardaron {len(cases)} causas."
            )
            logger.warning(
                "sync_lawyer_cases: %s (lawyer_id=%s, %s)",
                listing_incomplete_msg, lawyer_id, competencia,
            )
        except ShapeChallengeError:
            # ShapeChallengeError subclasses SessionNotAuthenticatedError but is a
            # PJUD/Shape BLOCK on the egress IP, not a credential problem. A
            # re-login would hammer the flagged IP and deepen the block (same
            # contract as detect_and_sync_movements). Propagate untouched.
            raise
        except SessionNotAuthenticatedError as auth_exc:
            # The session exists in Redis but PJUD no longer honors it. Drop the
            # stale session, re-authenticate and retry the listing ONCE. A second
            # failure (or no fresh session) propagates: no loops.
            logger.warning(
                "sync_lawyer_cases: cached session rejected by PJUD for lawyer_id=%s "
                "during listing; re-authenticating once: %s",
                lawyer_id,
                auth_exc,
            )
            await store.adelete_session(session.session_id)
            fresh_session = await _reauth_for_lawyer()
            # _reauth may change lawyer.credential_alert_sent_at; persist it
            # regardless of the outcome, like the no-session path above.
            db.commit()
            if fresh_session is None:
                raise
            session = fresh_session
            reauthed_after_rejection = True
            with timed("listing"):
                cases = await scraper.get_my_cases(
                    session=session,
                    year="",  # All years
                    max_pages=0,  # All pages
                )

        # Convert to ScrapedCase objects
        scraped_cases = convert_api_cases_to_scraped([
            {
                "rol": c.rol,
                "tribunal": c.tribunal,
                "caratulado": c.caratulado,
                "fecha_ingreso": c.fecha_ingreso,
                "estado_cuaderno": c.estado_cuaderno,
                "cuaderno": c.cuaderno,
                "institucion": c.institucion,
            }
            for c in cases
        ])

        # Sync case list to database
        sync_service = SyncService(db)
        with timed("listing"):
            result = sync_service.sync_cases(
                lawyer_id=lawyer_id,
                scraped_cases=scraped_cases,
                competencia=competencia,
                triggered_by="scheduled",
                # A cut listing may lack rows of a ROL: the listing fingerprint
                # (a fingerprint of the SET of rows) must not record from it.
                listing_complete=listing_incomplete_msg is None,
            )

        # Probe of the OJV estado-diario feed. It runs BEFORE the rotation is
        # chosen so the feed exists when the batch is picked (delta-sync). The
        # rows feed the rotation only when DETAIL_FEED_PRIORITY_ENABLED is on;
        # otherwise the probe just logs. It runs after the listing upsert, so
        # it cannot change what was listed, and nothing it does may break the
        # cycle: a failure leaves the rotation exactly as it would be without
        # the feed. Note it navigates the live page away
        # from the Mis Causas panel; the detail phase re-loads the panel by
        # itself (``_ensure_panel_loaded``) before its first fetch.
        feed_rows: list = []
        if settings.ESTADO_DIARIO_PROBE_ENABLED:
            try:
                feed_rows = (
                    await run_estado_diario_probe(
                        scraper=scraper, lawyer_id=lawyer_id, competencia=competencia
                    )
                    or []
                )
            except Exception:  # noqa: BLE001 — a probe failure never breaks the cycle
                logger.exception("estado-diario probe failed (non-fatal)")
                feed_rows = []

        # Select the rotation batch AFTER the full case-list upsert so the DB
        # reflects the most recent state (new cases will have last_detail_checked_at=NULL
        # and therefore be at the front of the queue — highest priority).
        rotation_batch = _select_cases_for_detail_rotation(
            db=db,
            lawyer_id=lawyer_id,
            competencia=competencia,
            api_cases=cases,
            batch_size=settings.DETAIL_BATCH_SIZE,
            # Ignored by the selection unless DETAIL_FEED_PRIORITY_ENABLED is on.
            # A causa visited since the start of today (UTC, like every
            # ``last_detail_checked_at``) has already consumed its feed entry.
            priority_rols=[row.rol for row in feed_rows],
            priority_since=datetime.combine(datetime.utcnow().date(), time.min),
        )

        # S4-T3/S4-T5: movement detection — reuse the shared implementation.
        # selected_cases drives the rotation (replaces the old front-of-list [:5] cap).
        # DETAIL_FETCH_DELAY throttles requests so the worker does not hammer PJUD.
        # "detail" is exclusive of the nested login/documents/email/waits buckets.
        with timed("detail"):
            movements_new, alerts_created, mov_errors = await detect_and_sync_movements(
                db=db,
                scraper=scraper,
                pjud_session=session,
                lawyer_id=lawyer_id,
                api_cases=cases,
                selected_cases=rotation_batch,
                delay_between_fetches=settings.DETAIL_FETCH_DELAY,
                reauth_callback=_reauth_for_lawyer,
                # Only used by the closing log line to tell "cut by batch size"
                # from "ran out of cases"; it does not change what is fetched.
                batch_size_cap=settings.DETAIL_BATCH_SIZE,
            )

        if mov_errors:
            for err in mov_errors:
                logger.warning("sync_lawyer_cases movement error: %s", err)

        # Update the SyncHistory record created by sync_cases with movements_new
        # and, when the movement batch was aborted early (network/PJUD down,
        # Shape block, session), with the real stop reason — operators read
        # sync_history.error_message, not the worker log.
        stop_reason = _batch_stop_reason(mov_errors)
        if listing_incomplete_msg:
            # The listing cut goes FIRST so the 1024-char cap never drops it.
            stop_reason = (
                f"{listing_incomplete_msg} {stop_reason}"
                if stop_reason
                else listing_incomplete_msg
            )
        if movements_new > 0 or stop_reason:
            last_sync_history = (
                db.query(SyncHistory)
                .filter(
                    SyncHistory.lawyer_id == lawyer_id,
                    SyncHistory.competencia == competencia,
                )
                .order_by(SyncHistory.started_at.desc())
                .first()
            )
            if last_sync_history:
                if movements_new > 0:
                    last_sync_history.movements_new = movements_new  # type: ignore[assignment]
                    last_sync_history.alerts_created = alerts_created  # type: ignore[assignment]
                if stop_reason:
                    last_sync_history.status = "partial"  # type: ignore[assignment]
                    last_sync_history.error_message = stop_reason[:1024]  # type: ignore[assignment]
                db.commit()

        logger.info(
            "Synced %s for lawyer %d: %d cases, %d new, %d new movements",
            competencia,
            lawyer_id,
            result.cases_total,
            result.cases_new,
            movements_new,
        )
        _log_lawyer_progress(lawyer_id, competencia)

        return {
            "success": True,
            "cases_total": result.cases_total,
            "cases_new": result.cases_new,
            "movements_new": movements_new,
        }

    except Exception as e:
        logger.error(f"Failed to sync {competencia} for lawyer {lawyer_id}: {e}")
        await _atender_rechazo_pjud(db, e)

        # Record failed sync (S3-T8: explicitly set cases_found=0 so the column
        # is never NULL/unset on a failure path).
        sync_record = SyncHistory(
            lawyer_id=lawyer_id,
            competencia=competencia,
            started_at=datetime.utcnow(),
            triggered_by="scheduled",
        )
        sync_record.cases_found = 0  # type: ignore[assignment]  # explicit — never unset on failure
        sync_record.complete(status="failed", error=str(e))
        db.add(sync_record)
        db.commit()

        failure = {"success": False, "error": str(e)}
        if (
            reauthed_after_rejection
            and isinstance(e, SessionNotAuthenticatedError)
            and not isinstance(e, ShapeChallengeError)
        ):
            failure[AUTH_REJECTED_KEY] = True
            from app.services import pjud_metrics

            pjud_metrics.record_rejection(pjud_metrics.KIND_SESSION_BLOCKED, "login")
        return failure

    finally:
        if 'scraper' in locals():
            # Bounded: a browser that never closes must not re-hang a unit the
            # time limit (S6) just cancelled. Other close errors propagate as before.
            try:
                await asyncio.wait_for(
                    scraper.close(), timeout=_SCRAPER_CLOSE_TIMEOUT_SECONDS
                )
            except TimeoutError:
                logger.warning(
                    "Scraper close did not finish in %s s for lawyer %s %s (continues)",
                    _SCRAPER_CLOSE_TIMEOUT_SECONDS, lawyer_id, competencia,
                )


#: Upper bound on closing a unit's browser (see ``sync_lawyer_cases``'s finally).
_SCRAPER_CLOSE_TIMEOUT_SECONDS = 60.0

#: Key set on the failure dict of a unit cut by ``SYNC_LAWYER_MAX_MINUTES``.
SYNC_TIMEOUT_KEY = "timed_out"

#: Reason written to sync_history when a unit runs out of time (S6).
SYNC_TIMEOUT_REASON = "tiempo máximo excedido"


def _record_unit_timeout(
    db: Session, lawyer_id: int, competencia: str, unit_started_at: datetime, message: str
) -> None:
    """Leave the cut unit as ``failed`` in sync_history. SAFE-FAIL: never raises.

    The row the unit already committed (``sync_cases`` writes one before the detail
    phase) is marked failed, so the latest run of the lawyer tells the truth; with no
    such row a new one is written.
    """
    try:
        db.rollback()  # drop whatever the cancelled unit left half-done
        record = (
            db.query(SyncHistory)
            .filter(
                SyncHistory.lawyer_id == lawyer_id,
                SyncHistory.competencia == competencia,
                SyncHistory.started_at >= unit_started_at,
            )
            .order_by(SyncHistory.started_at.desc(), SyncHistory.id.desc())
            .first()
        )
        if record is None:
            record = SyncHistory(
                lawyer_id=lawyer_id,
                competencia=competencia,
                started_at=unit_started_at,
                triggered_by="scheduled",
            )
            record.cases_found = 0  # type: ignore[assignment]  # never unset on failure
            db.add(record)
        record.complete(status="failed", error=message[:1024])
        db.commit()
    except Exception:
        logger.exception("Could not record the timed-out sync of lawyer %s (non-fatal)", lawyer_id)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            logger.exception("Rollback after the timed-out sync record failed")


async def _sync_lawyer_cases_with_limit(
    lawyer_id: int, competencia: str, db: Session
) -> dict:
    """``sync_lawyer_cases`` with the hard per-unit limit ``SYNC_LAWYER_MAX_MINUTES`` (S6).

    On timeout the unit is cancelled (its own ``finally`` closes the browser), a
    ``failed`` sync_history row is written and a failure dict with
    ``SYNC_TIMEOUT_KEY`` is returned so the cycle goes on with the next lawyer.
    """
    minutes = settings.SYNC_LAWYER_MAX_MINUTES
    unit_started_at = datetime.utcnow()
    limit = asyncio.timeout(minutes * 60)
    try:
        async with limit:
            return await sync_lawyer_cases(lawyer_id, competencia, db)
    except TimeoutError:
        if not limit.expired():
            raise  # a TimeoutError of the unit itself, not the limit
    message = (
        f"{SYNC_TIMEOUT_REASON} ({minutes:g} min): el sync de {competencia} "
        f"del abogado {lawyer_id} se canceló"
    )
    logger.error("Lawyer %s %s: %s", lawyer_id, competencia, message)
    _record_unit_timeout(db, lawyer_id, competencia, unit_started_at, message)
    return {"success": False, "error": message, SYNC_TIMEOUT_KEY: True}


def _notify_lawyer_timeout(lawyer_id: int, competencia: str) -> None:
    """Telegram alert for a unit cut by the time limit. SAFE-FAIL."""
    try:
        from app.services import telegram_notifier

        telegram_notifier.send_telegram(
            f"El sync del abogado {lawyer_id} ({competencia}) superó el tiempo máximo de "
            f"{settings.SYNC_LAWYER_MAX_MINUTES:g} min: se canceló y el ciclo sigue con el "
            "siguiente abogado."
        )
    except Exception:
        logger.exception("Lawyer timeout notification failed (non-fatal)")


async def _notify_lawyer_timeout_best_effort(lawyer_id: int, competencia: str) -> None:
    """Run ``_notify_lawyer_timeout`` off the event loop, bounded in time."""
    try:
        await asyncio.wait_for(
            asyncio.to_thread(_notify_lawyer_timeout, lawyer_id, competencia),
            timeout=_NOTIFY_TIMEOUT_SECONDS,
        )
    except Exception:  # includes the timeout; the thread finishes on its own
        logger.warning("Lawyer timeout notification did not complete in time (non-fatal)")


def _fresh_skip_detail(
    sync_service: SyncService, lawyer_id: int, competencia: str
) -> str:
    """Reason text for a freshness skip, with the numbers that explain it.

    The lookup only feeds the log line; if it fails the skip still happens and
    the line just carries no numbers.
    """
    try:
        age = sync_service.last_sync_age_hours(lawyer_id, competencia)
        if age is None:
            return "fresh"
        remaining = max(MAX_DATA_AGE_HOURS - age, 0.0)
        return (
            f"fresh (last sync {age:.1f}h ago, max age {MAX_DATA_AGE_HOURS}h, "
            f"stale in {remaining:.1f}h)"
        )
    except Exception:  # noqa: BLE001 — observability must never alter the skip
        return "fresh (age unavailable)"


async def sync_all_lawyers():
    """
    Sync all active lawyers for all competencias.

    This is the main scheduled job that runs every N hours. It is a thin
    observability shell around ``_run_sync_cycle``: it logs the gap since the
    previous cycle on entry and where the time went on exit (also on a crash),
    and changes nothing about what the cycle does.
    """
    global _previous_cycle

    started = _wall_now()
    _log_cycle_start(started)
    timer = CycleTimer()
    try:
        with use_timer(timer):
            await _run_sync_cycle(timer)
    finally:
        ended = _wall_now()
        _previous_cycle = (started, ended)
        _log_cycle_summary(timer, ended)


#: Separate handle on the session factory so the metrics flush never consumes
#: sessions meant for the work units (and tests can swap it independently).
_metrics_session_factory = SessionLocal


def _flush_unit_metrics() -> None:
    """Flush on its own short-lived session: never commit/rollback a unit's work_db."""
    try:
        db = _metrics_session_factory()
    except Exception:  # noqa: BLE001
        logger.warning("PJUD metrics cycle-end flush failed (non-fatal)")
        return
    try:
        _flush_pjud_metrics(db)
    finally:
        db.close()


def _flush_cycle_end_metrics() -> None:
    _flush_unit_metrics()


async def _run_sync_cycle(timer: CycleTimer):
    """The body of one scheduled cycle (see ``sync_all_lawyers``)."""
    global _auth_block_until
    cycle_started_at = timer.started_at
    logger.info("=" * 60)
    logger.info("Starting scheduled sync for all lawyers")
    logger.info("=" * 60)
    
    # Short-lived session ONLY for the credential scan + active-lawyer lookup.
    # Never keep a session open across the whole multi-hour cycle: its Cloud SQL
    # connection would sit idle, get killed server-side, and the final close()
    # then raised OperationalError — crashing the job and stalling the scheduler.
    # Fetch what we need, close it, then run the long loop with fresh per-work-unit
    # sessions only (each gets a live, pre-pinged connection at checkout).
    setup_db = SessionLocal()
    try:
        # Detect PJUD credential rotations (ciphertext-fingerprint diff) once per
        # cycle so the monitoring vault stays current without a manual scan.
        # SAFE-FAIL: a scan error must never abort the sync run.
        try:
            from app.services.credential_audit import scan_credential_changes

            recorded = scan_credential_changes(setup_db)
            if recorded:
                logger.info("Credential scan: %d credential change(s) recorded", recorded)
        except Exception:
            logger.exception("Credential change scan failed (non-fatal)")

        # Refresh the Sysgal coverage cache (demandado RUT → estado comercial)
        # once per cycle so the "cobertura" tag on causas stays current.
        # SAFE-FAIL: a Sysgal outage must never abort the sync run.
        try:
            from app.services.sysgal_sync import sync_sysgal_estados

            sysgal_summary = sync_sysgal_estados(setup_db)
            logger.info("Sysgal cobertura sync: %s", sysgal_summary)
        except Exception:
            logger.exception("Sysgal cobertura sync failed (non-fatal)")

        # Daily Sysgal causas sync + incorporation queue (VM only; see the setting).
        _maybe_sync_sysgal_causas(setup_db)
        _maybe_take_avance_snapshot(setup_db)
        _maybe_sync_sysgal_cuotas(setup_db)

        # Salud del scraping: mirar sync_history y avisar si viene fallando.
        # Va al FINAL del ciclo, cuando las corridas de esta vuelta ya quedaron
        # registradas, para que la evaluacion incluya lo que acaba de pasar.
        # LIMITE CONOCIDO: esto detecta que el scraping falla, no que el proceso
        # murio — un proceso muerto no se avisa a si mismo. Para eso esta
        # GET /health/scraping, que expone el mismo estado a un chequeo externo.
        # SAFE-FAIL: una alerta que rompe el worker es peor que no tener alerta.
        try:
            from app.services.scraping_health import revisar_y_avisar

            salud = revisar_y_avisar(setup_db)
            if salud.requiere_aviso:
                logger.warning("Salud del scraping: %s — %s", salud.estado, salud.motivo)
        except Exception:
            logger.exception("Scraping health check failed (non-fatal)")

        # Cartera del mes: take the current period's snapshot the first cycle
        # that notices none exists yet (idempotent — cheap single-row check
        # inside _maybe_take_cartera_snapshot). SAFE-FAIL: must never abort
        # the sync cycle.
        try:
            _maybe_take_cartera_snapshot(setup_db)
        except Exception:
            logger.exception("Cartera snapshot check failed (non-fatal)")

        # Semaforo de plazos: a day-N level change is the calendar's doing, not
        # a sync event, so the scan runs at the START of every cycle, before the
        # multi-hour lawyer loop. Idempotent; safe-fail by construction. It
        # reuses this session on purpose (no extra SessionLocal() call). Plazos
        # discovered DURING the loop wait for the next cycle, or for the cron
        # job ``python -m app.jobs.send_semaforo_alerts`` if it is scheduled.
        _run_semaforo_alerts_safely(setup_db)

        # Only lawyer IDs are needed downstream — sync_lawyer_cases re-resolves the
        # Lawyer row from whatever session it is handed. Ordered by staleness so
        # a cycle interrupted by a worker restart resumes with whoever waited most.
        # The remote restart check is NOT here: it is its own 1-minute job
        # (_estacion_reinicio_job, estacion-resiliencia S7), so a hung cycle cannot block it.

        lawyer_ids = _active_lawyer_ids_by_staleness(setup_db)
        logger.info("Sync order (oldest successful sync first): %s", lawyer_ids)
    finally:
        # Release the setup connection BEFORE the long loop — never held idle.
        setup_db.close()
        # Everything before the lawyer loop (credential scan, Sysgal, health
        # check, cartera snapshot) is "maintenance" in the cycle summary.
        # Minus anything already charged to another bucket in that window, so
        # the buckets stay exclusive.
        timer.add(
            "maintenance",
            (cycle_timing_now() - cycle_started_at) - sum(timer.totals.values()),
        )

    # PJUD_SCRAPING_ENABLED lets a deployment switch the PJUD scraping loop off
    # when it is not wanted or does not work there (e.g. a worker that should
    # only run maintenance). It is an operational switch, not a claim about what
    # the environment can do: cloud VMs do authenticate against PJUD (verified
    # 2026-09-30: 12 successful logins vs 2 failures in 12h from a GCP IP, no
    # proxy). This guard must stay AFTER the maintenance block above (credential
    # scan, Sysgal refresh, health check, cartera snapshot) — those still have to
    # run on every deployment — and only skips the PJUD lawyer-sync loop below.
    if not settings.PJUD_SCRAPING_ENABLED:
        logger.info(
            "PJUD scraping is disabled in this deployment (PJUD_SCRAPING_ENABLED=false); "
            "skipping the lawyer sync loop. Sysgal refresh and the scraping health "
            "check above already ran."
        )
        return

    # Session-rejection cooldown. Like the guard above it sits AFTER the
    # maintenance block (credential scan, Sysgal refresh, health check, plazo
    # alerts: none of it needs PJUD, and lawyers must keep getting their alerts)
    # and only skips the PJUD lawyer-sync loop.
    if _auth_block_until is not None and _wall_now() < _auth_block_until:
        logger.info(
            "Skipping the PJUD lawyer sync loop: session-rejection cooldown "
            "active until %s",
            _auth_block_until.isoformat(timespec="seconds"),
        )
        return

    if not lawyer_ids:
        logger.info("No active lawyers found, nothing to sync")
        return

    logger.info(f"Found {len(lawyer_ids)} active lawyers")

    results = {
        "total_lawyers": len(lawyer_ids),
        "synced": 0,
        "skipped": 0,
        "fresh": 0,
        "failed": 0,
        "aborted": 0,
    }
    timer.results = results

    _auth_block_until = None  # the cooldown, if any, has elapsed
    reject_trip = settings.SYNC_AUTH_REJECT_TRIP
    consecutive_rejections: list[int] = []
    tripped = False
    # S6: at most one Telegram alert per cycle for units cut by the time limit.
    timeout_alerted = False

    for lawyer_id in lawyer_ids:
        if tripped:
            results["aborted"] += 1
            continue
        for competencia in COMPETENCIAS:
            # Egress guard: no DB session, no login, nothing recorded while the
            # egress IP is forbidden/unknown (see _wait_for_allowed_egress).
            await _wait_for_allowed_egress()
            # Fresh, short-lived session PER (lawyer, competencia) work unit.
            # If the Cloud SQL Auth Proxy drops the connection mid-batch, the
            # poisoned session is confined to this iteration and discarded;
            # the next iteration opens a clean connection instead of the
            # whole cycle failing on a shared, poisoned session.
            work_db = SessionLocal()
            # S1: while the PJUD rejection pause is active, no unit opens a browser.
            if _pjud_en_pausa(work_db, f"Lawyer {lawyer_id} {competencia}"):
                results["skipped"] += 1
                work_db.close()
                continue
            from app.services import pjud_metrics as _pm
            _pm_token = _pm.set_lawyer(lawyer_id)
            try:
                # Check if sync is needed
                sync_service = SyncService(work_db)
                if not sync_service.needs_sync(lawyer_id, competencia, MAX_DATA_AGE_HOURS):
                    # INFO on purpose: this guard decides whether a fire does any
                    # work at all, so it must be visible at the level we log at.
                    # Same "Skipping lawyer ..." style as the credential skips.
                    results["fresh"] += 1
                    consecutive_rejections.clear()
                    logger.info(
                        "Skipping lawyer %s %s: %s",
                        lawyer_id, competencia,
                        _fresh_skip_detail(sync_service, lawyer_id, competencia),
                    )
                    continue

                result = await _sync_lawyer_cases_with_limit(lawyer_id, competencia, work_db)

                if result.get(SYNC_TIMEOUT_KEY) and not timeout_alerted:
                    timeout_alerted = True
                    await _notify_lawyer_timeout_best_effort(lawyer_id, competencia)

                if result.get("skipped"):
                    results["skipped"] += 1
                    consecutive_rejections.clear()
                elif result.get("success"):
                    results["synced"] += 1
                    consecutive_rejections.clear()
                else:
                    results["failed"] += 1
                    if result.get(AUTH_REJECTED_KEY):
                        consecutive_rejections.append(lawyer_id)
            except Exception as iter_exc:
                # A single work-unit failure (e.g. a dropped connection that
                # poisoned work_db) must NOT abort the cycle — count it and
                # move on to the next lawyer/competencia with a fresh session.
                logger.error(
                    "Sync failed for lawyer %s %s: %s",
                    lawyer_id,
                    competencia,
                    iter_exc,
                )
                results["failed"] += 1
            finally:
                # PJUD footprint counters: flush at every lawyer-unit boundary.
                _flush_unit_metrics()
                _pm.reset_lawyer(_pm_token)
                # S1: the F5 rejection page may have been swallowed by the detail batch.
                await _atender_rechazo_pjud(work_db)
                # Sysgal incorporation: after the unit's batch ended, never inside it.
                await _maybe_run_sysgal_incorporacion(work_db)
                work_db.close()

            if len(consecutive_rejections) >= reject_trip:
                tripped = True
                _auth_block_until = _wall_now() + timedelta(
                    minutes=settings.SYNC_AUTH_BLOCK_COOLDOWN_MINUTES
                )
                logger.error(
                    "PJUD rejected %d consecutive fresh sessions (lawyer ids: %s); "
                    "the egress IP is likely flagged. Stopping the cycle; next cycle "
                    "after %s",
                    len(consecutive_rejections),
                    consecutive_rejections,
                    _auth_block_until.isoformat(timespec="seconds"),
                )
                await _notify_ip_block_best_effort(
                    len(consecutive_rejections),
                    settings.SYNC_AUTH_BLOCK_COOLDOWN_MINUTES,
                )
                break

            # Small delay between requests to avoid overwhelming PJUD
            with timed("waits"):
                await asyncio.sleep(2)

    _flush_cycle_end_metrics()
    logger.info("=" * 60)
    logger.info(f"Sync complete: {results}")
    logger.info("=" * 60)


async def sync_single_lawyer(lawyer_id: int):
    """
    Sync a single lawyer for all competencias.
    
    Can be triggered manually or by webhook.
    """
    logger.info(f"Starting manual sync for lawyer {lawyer_id}")
    
    db = SessionLocal()
    
    try:
        for competencia in COMPETENCIAS:
            await sync_lawyer_cases(lawyer_id, competencia, db)
            await asyncio.sleep(1)
    
    finally:
        db.close()


# ============================================================================
# SCHEDULER MANAGEMENT
# ============================================================================

def get_scheduler() -> AsyncIOScheduler:
    """Get or create the scheduler instance."""
    global _scheduler
    
    if _scheduler is None:
        _scheduler = AsyncIOScheduler()
    
    return _scheduler


def start_scheduler():
    """
    Start the background scheduler.
    
    Call this from FastAPI lifespan or as standalone process.
    """
    scheduler = get_scheduler()
    
    if scheduler.running:
        logger.warning("Scheduler is already running")
        return
    
    # S7 (estacion-resiliencia): the remote restart check is its own 1-minute job, never
    # inside the sync cycle, so a hung cycle can no longer block it.
    if settings.PJUD_SCRAPING_ENABLED:
        scheduler.add_job(
            _estacion_reinicio_job,
            trigger=IntervalTrigger(minutes=ESTACION_REINICIO_INTERVALO_MIN),
            id="estacion_reinicio",
            name="Remote station restart check",
            replace_existing=True,
            misfire_grace_time=ESTACION_REINICIO_INTERVALO_MIN * 60,
            coalesce=True,
            max_instances=1,
        )

    # S13 (registered first: the main sync job stays the last add_job call):
    # S13: pick up on-request public searches every 5 minutes, independently of the lawyer
    # units. Only the station (PJUD_SCRAPING_ENABLED) ever opens a PJUD browser.
    if settings.PJUD_SCRAPING_ENABLED:
        scheduler.add_job(
            _publico_busquedas_job,
            trigger=IntervalTrigger(minutes=PUBLICO_BUSQUEDAS_INTERVALO_MIN),
            id="publico_busquedas",
            name="Public on-request PJUD date searches",
            replace_existing=True,
            misfire_grace_time=PUBLICO_BUSQUEDAS_INTERVALO_MIN * 60,
            coalesce=True,
            max_instances=1,
        )

    # S5: nightly engine-only semaforo recompute (no PJUD) and its deferred alerts. ONLY on
    # the VM worker, next to Cloud SQL: the flag is OFF by default and turned on only in
    # docker-compose.qa.yml, and the station (PJUD_SCRAPING_ENABLED, it runs this same
    # module far from the database) never registers it. Registered before the main sync
    # job, which stays the last add_job call.
    if settings.SEMAFORO_RECOMPUTE_DIARIO_ENABLED and not settings.PJUD_SCRAPING_ENABLED:
        chile = ZoneInfo("America/Santiago")
        scheduler.add_job(
            _semaforo_recompute_job,
            trigger=CronTrigger(
                hour=settings.SEMAFORO_RECOMPUTE_DIARIO_HOUR, minute=0, timezone=chile,
            ),
            id="semaforo_recompute_diario",
            name="Nightly semaforo recompute (engine only)",
            replace_existing=True,
            # A late fire (worker restarted at 04:00) still runs the same night/morning.
            misfire_grace_time=6 * 3600,
            coalesce=True,
            max_instances=1,
        )
        scheduler.add_job(
            _semaforo_pendientes_job,
            trigger=CronTrigger(hour="7-22", minute=5, timezone=chile),
            id="semaforo_rojo_pendientes",
            name="Deferred semaforo_rojo alerts of the nightly sweep",
            replace_existing=True,
            misfire_grace_time=3600,
            coalesce=True,
            max_instances=1,
        )

    # Add the main sync job
    scheduler.add_job(
        sync_all_lawyers,
        trigger=IntervalTrigger(hours=SYNC_INTERVAL_HOURS),
        id="sync_all_lawyers",
        name="Sync all lawyers every N hours",
        replace_existing=True,
        next_run_time=datetime.now() + timedelta(minutes=5),  # First run in 5 min
        # A cycle can run long (huge-caseload lawyers) and the event loop is busy
        # driving the browser. APScheduler's default misfire_grace_time is 1s, which
        # SILENTLY SKIPS any fire that is even slightly late — that left the station
        # idle for hours. Allow a fire to be up to a full interval late and still
        # run; coalesce backed-up fires into one; never run two cycles at once (two
        # browsers = Shape ban risk).
        misfire_grace_time=int(SYNC_INTERVAL_HOURS * 3600),
        coalesce=True,
        max_instances=1,
    )
    
    # Alternative: Use cron for specific times (e.g., 6am, 12pm, 6pm, 12am)
    # scheduler.add_job(
    #     sync_all_lawyers,
    #     trigger=CronTrigger(hour="0,6,12,18"),
    #     id="sync_all_lawyers_cron",
    #     name="Sync at specific hours",
    #     replace_existing=True,
    # )
    
    scheduler.start()
    logger.info(f"Scheduler started. Sync interval: {SYNC_INTERVAL_HOURS} hours")


def stop_scheduler():
    """Stop the background scheduler."""
    global _scheduler
    
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
        logger.info("Scheduler stopped")


def is_scheduler_running() -> bool:
    """Check if scheduler is running."""
    return _scheduler is not None and _scheduler.running


# ============================================================================
# STANDALONE ENTRY POINT
# ============================================================================

async def main():
    """Run scheduler as standalone process."""
    logger.info("Starting sync scheduler as standalone process")
    
    start_scheduler()
    
    try:
        # Keep running until interrupted
        while True:
            await asyncio.sleep(60)
    except KeyboardInterrupt:
        logger.info("Received shutdown signal")
    finally:
        stop_scheduler()


if __name__ == "__main__":
    # Configurar logging es tarea del punto de entrada, no del modulo: hacerlo
    # al importar le instala handlers al root a cualquiera que importe esto,
    # incluido el arnes de tests, y rompe la captura de logs de otros tests.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    asyncio.run(main())
